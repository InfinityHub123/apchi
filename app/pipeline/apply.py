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
from app.pipeline.validation import ValidationFailed, validate_candidate
from app.sections.base import ValidationFailure
from app.store import Store

logger = logging.getLogger(__name__)


@dataclass
class Outcome:
    """The last Apply's result, for the commit it validated."""

    head: str
    state: Literal["pending", "success", "failure"]
    failures: list[ValidationFailure] = field(default_factory=list)
    warnings: list[ValidationFailure] = field(default_factory=list)


class Applier:
    def __init__(self, store: Store, kubernetes: KubernetesAdapter, settings: Settings) -> None:
        self._store = store
        self._kubernetes = kubernetes
        self._settings = settings
        self._task: asyncio.Task[None] | None = None
        self.last: Outcome | None = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> MergeRequest:
        if self.running:
            raise Conflict("An Apply is already running.")
        request = await self._store.merge_request()
        if request is None:
            raise Conflict("There is nothing to apply: the Candidate has no changes.")
        self.last = Outcome(head=request.head, state="pending")
        self._task = asyncio.create_task(self._run(request, actor()))
        return request

    async def _run(self, request: MergeRequest, who: Identity) -> None:
        acting_as(who)
        git = self._store.git
        await git.set_status(request.head, "pending", "Validating")
        try:
            candidate = await self._store.load(request.head)
            warnings = await validate_candidate(
                candidate.sections,
                candidate.admin,
                self._kubernetes,
                self._settings,
                request.head[:12],
            )
        except ValidationFailed as failed:
            self.last = Outcome(head=request.head, state="failure", failures=failed.failures)
            await git.set_status(request.head, "failure", str(failed))
            logger.warning("validation failed", extra={"head": request.head, "reason": str(failed)})
            return
        except Exception:
            self.last = Outcome(
                head=request.head,
                state="failure",
                failures=[ValidationFailure(reason="Validation could not run; see Apchi's log.")],
            )
            await git.set_status(request.head, "failure", "Validation could not run")
            logger.exception("validation could not run", extra={"head": request.head})
            return
        await git.set_status(request.head, "success", "Validated")
        await git.merge(request, f"Apply {request.head[:12]}, by {actor().subject}")
        self.last = Outcome(head=request.head, state="success", warnings=warnings)
        logger.info("merged", extra={"head": request.head})

    async def shutdown(self) -> None:
        if self._task is not None:
            self._task.cancel()
