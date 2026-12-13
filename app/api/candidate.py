"""The Candidate as a whole: what it would change, discarding it, applying it, history, and
delivery."""

import asyncio
import logging
import time
from typing import Literal

from fastapi import APIRouter, Query, status
from pydantic import BaseModel

from app.api.deps import RepoDep, SettingsDep, WatcherDep
from app.api.errors import Conflict
from app.auth.actor import actor
from app.pipeline.watch import ClusterStatus

logger = logging.getLogger(__name__)

router = APIRouter(tags=["candidate"])


class Change(BaseModel):
    path: str
    action: Literal["created", "updated", "removed"]


class Review(BaseModel):
    """What merging the Candidate would change, and where to review it in the Git provider."""

    merge_request: str | None
    changes: list[Change]


class ApplyStatus(BaseModel):
    merge_request: str | None
    head: str | None
    state: Literal["none", "pending", "success", "failure"]
    description: str = ""
    #: The pipeline's page, whose job log says what failed.
    pipeline: str | None = None


class HistoryEntry(BaseModel):
    sha: str
    message: str
    author: str
    date: str


class Delivery(BaseModel):
    #: The commit on `main` that last changed this client's configuration.
    main: str
    #: The change id at `main`, which each cluster's `change` is compared with.
    change: str | None
    merged_at: str
    halted: str | None = None
    clusters: list[ClusterStatus]


@router.get("/review", response_model=Review, summary="What applying would change")
async def review(repo: RepoDep) -> Review:
    request = await repo.merge_request()
    return Review(
        merge_request=request.url if request else None,
        changes=[Change(path=c.path, action=c.action) for c in await repo.review()],
    )


@router.post(
    "/candidate/reset",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Discard every change",
)
async def reset(repo: RepoDep) -> None:
    """Closes the merge request and deletes its branch. Nothing that runs is touched."""
    await repo.reset()


@router.post(
    "/apply",
    response_model=ApplyStatus,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Open the Candidate's merge request, and merge it once its pipeline passes",
)
async def apply(repo: RepoDep, watcher: WatcherDep, settings: SettingsDep) -> ApplyStatus:
    """Opening the merge request starts its pipeline, which validates it; the Git provider
    merges it when that passes, and Argo CD delivers it. After a failed pipeline, Apply opens a
    new merge request, so the pipeline runs again. Poll `GET /apply`."""
    if (halted := await watcher.halted()) is not None:
        raise Conflict(
            f"Delivery is halted, so nothing is applied until an Admin clears it: {halted}"
        )
    request = await repo.submit()
    if request is None:
        raise Conflict("There is nothing to apply: the Candidate has no changes.")
    # The gate is the pipeline, not a branch rule: with none on the head yet, GitLab's
    # auto-merge would merge at once.
    deadline = time.monotonic() + settings.pipeline_start_seconds
    while (checks := await repo.git.checks(request)) is None and time.monotonic() < deadline:
        await asyncio.sleep(1)
    if checks is None:
        raise Conflict("Its pipeline has not started yet. Apply again in a moment.")
    if checks.state == "failure":
        raise Conflict(f"Its pipeline failed, so it cannot merge: {checks.url}")
    await repo.git.auto_merge(request, f"Apply {request.head[:12]}, by {actor().subject}")
    logger.info("applying", extra={"head": request.head})
    return await apply_status(repo)


@router.get("/apply", response_model=ApplyStatus, summary="The Candidate's pipeline")
async def apply_status(repo: RepoDep) -> ApplyStatus:
    """The pipeline of the Candidate's merge request, which validates it. `none` when there is
    no merge request -- not applied yet, merged, or no changes -- or no pipeline yet."""
    request = await repo.merge_request()
    if request is None:
        return ApplyStatus(merge_request=None, head=None, state="none")
    checks = await repo.git.checks(request)
    return ApplyStatus(
        merge_request=request.url,
        head=request.head,
        state=checks.state if checks else "none",
        description=checks.description if checks else "",
        pipeline=checks.url if checks else None,
    )


@router.get(
    "/history",
    response_model=list[HistoryEntry],
    summary="The changes to this configuration, newest first",
)
async def history(
    repo: RepoDep, limit: int = Query(default=50, ge=1, le=200)
) -> list[HistoryEntry]:
    return [
        HistoryEntry(sha=c.sha, message=c.message, author=c.author, date=c.date)
        for c in await repo.history(limit)
    ]


@router.get("/delivery", response_model=Delivery, summary="Where each cluster's delivery is")
async def delivery(repo: RepoDep, watcher: WatcherDep) -> Delivery:
    """What delivery last reported for each cluster, against the change `main` holds. A cluster
    whose change is still not `main`'s long after `merged_at` was never picked up by Argo CD,
    whose own UI has the reason."""
    head = await repo.last_change() or (await repo.git.history(repo.main, 1))[0]
    return Delivery(
        main=head.sha,
        change=await repo.change_at(repo.main),
        merged_at=head.date,
        halted=await watcher.halted(),
        clusters=await watcher.statuses(),
    )
