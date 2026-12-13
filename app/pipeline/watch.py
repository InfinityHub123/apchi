"""Watching delivery's status, and reverting `main`'s head when a cluster failed to sync it.

Delivery's hook Jobs write each cluster's status to `apchi-delivery-<cluster>` in the Trino
namespace, so Apchi needs no route to Argo CD. Apchi's own decisions live in `apchi-control`:
the changes it abandoned, which a sync still waiting for the lock must not roll out, and
whether delivery is halted. Both are read afresh on every pass, so a restarted Apchi picks up
where it was.

A failed revert is never reverted: two failures in a row mean the problem is not the
configuration. Apchi halts instead, and refuses Applies until an Admin clears the halt.
"""

import asyncio
import logging
from typing import Final

import httpx
from pydantic import BaseModel

from app.adapters.kubernetes import KubernetesAdapter
from app.auth.actor import SYSTEM, acting_as
from app.config import Settings
from app.logging import redact
from app.repo import REVERT_PREFIX, Repo

logger = logging.getLogger(__name__)

CONTROL: Final = "apchi-control"
#: How many abandoned changes to remember: far more than can be waiting at once.
_REMEMBERED: Final = 20


class ClusterStatus(BaseModel):
    """What delivery last reported for one cluster."""

    cluster: str
    #: The change id of the values file the cluster last took.
    change: str | None = None
    phase: str | None = None
    step: str | None = None
    summary: str | None = None
    updated: str | None = None
    #: Why the sync failed, and the last lines of the failing pods' logs.
    message: str | None = None
    logs: str | None = None


class Watcher:
    def __init__(self, repo: Repo, kubernetes: KubernetesAdapter, settings: Settings) -> None:
        self._repo = repo
        self._kubernetes = kubernetes
        self._settings = settings
        self._task: asyncio.Task[None] | None = None

    async def statuses(self) -> list[ClusterStatus]:
        found = []
        for cluster in self._settings.clusters:
            data = await self._kubernetes.config_map(f"apchi-delivery-{cluster}") or {}
            # Logs are Trino's and the Jobs' own words, which can quote a credential. An empty
            # value is none: a folder the automation wrote has no change id yet.
            data = {key: redact(value) for key, value in data.items() if value}
            found.append(ClusterStatus.model_validate({**data, "cluster": cluster}))
        return found

    async def _control(self) -> dict[str, str]:
        return await self._kubernetes.config_map(CONTROL) or {}

    async def halted(self) -> str | None:
        return (await self._control()).get("halted") or None

    async def _halt(self, reason: str) -> None:
        logger.error("delivery halted: %s", reason)
        await self._kubernetes.set_config_map(CONTROL, {**await self._control(), "halted": reason})

    async def clear(self) -> None:
        control = await self._control()
        control.pop("halted", None)
        await self._kubernetes.set_config_map(CONTROL, control)
        logger.warning("delivery halt cleared")

    async def once(self) -> None:
        """Revert the client's last change on `main` if a cluster failed to sync it."""
        if await self.halted():
            return
        change = await self._repo.change_at(self._repo.main)
        failed = [s for s in await self.statuses() if s.phase == "failed" and s.change == change]
        if change is None or not failed:
            return
        why = "; ".join(f"{s.cluster}: {s.message or 'the sync failed'}" for s in failed)
        # In a repository other clients share, `main`'s head is often theirs.
        head = await self._repo.last_change()
        if head is None:
            await self._halt(f"could not find the commit that made {change}: {why}")
            return
        if head.message.startswith(REVERT_PREFIX):
            await self._halt(f"the revert {head.sha[:12]} failed to sync too: {why}")
            return
        control = await self._control()
        abandoned = [*control.get("abandoned", "").split(), change][-_REMEMBERED:]
        await self._kubernetes.set_config_map(
            CONTROL, {**control, "abandoned": " ".join(abandoned)}
        )
        acting_as(SYSTEM)
        try:
            await self._repo.revert(head, why)
        except httpx.HTTPStatusError as error:
            await self._halt(f"could not revert {head.sha[:12]} ({why}): {error}")

    async def _loop(self) -> None:
        while True:
            try:
                await self.once()
            except Exception:
                # The next pass tries again; one failed read must not end the watch.
                logger.exception("could not check delivery")
            await asyncio.sleep(self._settings.watch_seconds)

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def shutdown(self) -> None:
        if self._task is not None:
            self._task.cancel()
