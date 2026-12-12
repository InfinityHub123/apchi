"""Apply: validate the merge request's head, record the verdict on it, and merge it.

Argo CD takes it from there (ADR-0012). The verdict is the commit's status in the Git provider,
so it outlives Apchi; the full list of failures is kept here too, for the API to show.
"""

import asyncio
import logging
from dataclasses import dataclass, field
from typing import Literal

from app.adapters.kubernetes import KubernetesAdapter
from app.api.errors import Conflict
from app.auth.actor import acting_as, actor
from app.auth.identity import Identity
from app.config import Settings
from app.git import MergeRequest
from app.pipeline.validation import ValidationFailed, validate
from app.pipeline.watch import Watcher
from app.repo import Repo
from app.sections import Failure

logger = logging.getLogger(__name__)


@dataclass
class Outcome:
    """The last Apply's result, for the commit it validated."""

    head: str
    state: Literal["pending", "success", "failure"]
    failures: list[Failure] = field(default_factory=list)
    warnings: list[Failure] = field(default_factory=list)


class Applier:
    def __init__(
        self, repo: Repo, kubernetes: KubernetesAdapter, watcher: Watcher, settings: Settings
    ) -> None:
        self._repo = repo
        self._kubernetes = kubernetes
        self._watcher = watcher
        self._settings = settings
        self._task: asyncio.Task[None] | None = None
        self.last: Outcome | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> MergeRequest:
        if self.running:
            raise Conflict("An Apply is already running.")
        if (halted := await self._watcher.halted()) is not None:
            raise Conflict(
                f"Delivery is halted, so nothing is applied until an Admin clears it: {halted}"
            )
        request = await self._repo.merge_request()
        if request is None:
            raise Conflict("There is nothing to apply: the Candidate has no changes.")
        self.last = Outcome(head=request.head, state="pending")
        self._task = asyncio.create_task(self._run(request, actor()))
        return request

    async def _run(self, request: MergeRequest, who: Identity) -> None:
        acting_as(who)
        git = self._repo.git
        await git.set_status(request.head, "pending", "Validating")
        try:
            candidate = await self._repo.load(request.head)
            warnings = await validate(
                candidate.files,
                self._kubernetes,
                self._settings,
                f"apchi-validate-{request.head[:12]}",
            )
        except ValidationFailed as failed:
            self.last = Outcome(head=request.head, state="failure", failures=failed.failures)
            await git.set_status(request.head, "failure", str(failed))
            logger.warning("validation failed", extra={"head": request.head, "reason": str(failed)})
            return
        except Exception:
            # Reported as a failure of this Apply rather than lost in a background task.
            self.last = Outcome(
                head=request.head,
                state="failure",
                failures=[Failure(reason="Validation could not run; see Apchi's log.")],
            )
            await git.set_status(request.head, "failure", "Validation could not run")
            logger.exception("validation could not run", extra={"head": request.head})
            return
        self.last = Outcome(head=request.head, state="pending", warnings=warnings)
        await git.set_status(request.head, "success", "Validated")
        await self._repo.merge(request, f"Apply {request.head[:12]}, by {actor().subject}")
        self.last = Outcome(head=request.head, state="success", warnings=warnings)
        logger.info("merged", extra={"head": request.head})

    async def shutdown(self) -> None:
        if self._task is not None:
            self._task.cancel()
