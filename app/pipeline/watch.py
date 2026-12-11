"""Watching each cluster's Argo CD sync, and reverting `main`'s head when one fails (ADR-0012).

Stateless: every pass reads `main` and the Applications afresh, so an Apchi that restarts picks
up where it was. A failed revert is never reverted: two failures in a row mean the problem is
not the configuration, so Apchi stops and says so.
"""

import asyncio
import logging
from dataclasses import dataclass
from typing import Any

from app.adapters.kubernetes import KubernetesAdapter
from app.auth.actor import SYSTEM, acting_as
from app.config import Settings
from app.git import Commit
from app.store import REVERT_PREFIX, Store

logger = logging.getLogger(__name__)

_FAILED = ("Failed", "Error")


@dataclass(frozen=True)
class Sync:
    """One cluster's last sync, as its Application reports it."""

    cluster: str
    revisions: tuple[str, ...]
    phase: str | None
    message: str

    @property
    def failed(self) -> bool:
        return self.phase in _FAILED


def sync_of(cluster: str, application: dict[str, Any] | None) -> Sync:
    state = (application or {}).get("status", {}).get("operationState") or {}
    result = state.get("syncResult") or {}
    revisions = tuple(
        result.get("revisions") or ([result["revision"]] if "revision" in result else [])
    )
    return Sync(cluster, revisions, state.get("phase"), state.get("message", ""))


class Watcher:
    def __init__(self, store: Store, kubernetes: KubernetesAdapter, settings: Settings) -> None:
        self._store = store
        self._kubernetes = kubernetes
        self._settings = settings
        self._task: asyncio.Task[None] | None = None
        self._stopped_at: str | None = None

    async def syncs(self) -> list[Sync]:
        return [
            sync_of(
                cluster.name,
                await self._kubernetes.application(self._settings.argocd_namespace, cluster.name),
            )
            for cluster in self._settings.clusters
        ]

    async def once(self) -> None:
        """Revert `main`'s head if any cluster failed to sync it."""
        (head,) = await self._store.git.history(self._store.main, 1)
        failed = [sync for sync in await self.syncs() if sync.failed and head.sha in sync.revisions]
        if not failed:
            return
        why = "; ".join(f"{sync.cluster}: {sync.message}" for sync in failed)
        if head.message.startswith(REVERT_PREFIX):
            if self._stopped_at != head.sha:
                self._stopped_at = head.sha
                logger.error(
                    "the revert %s failed to sync too, so Apchi stops: %s", head.sha[:12], why
                )
            return
        await self._revert(head, why)

    async def _revert(self, head: Commit, why: str) -> None:
        acting_as(SYSTEM)
        await self._store.revert(head, why)

    async def _loop(self) -> None:
        while True:
            try:
                await self.once()
            except Exception:
                logger.exception("could not check the clusters' syncs")
            await asyncio.sleep(self._settings.watch_seconds)

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def shutdown(self) -> None:
        if self._task is not None:
            self._task.cancel()
