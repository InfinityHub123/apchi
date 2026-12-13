"""The Candidate as a whole: what it would change, discarding it, applying it, history, and
delivery."""

from typing import Literal

from fastapi import APIRouter, Query, status
from pydantic import BaseModel

from app.api.deps import ApplierDep, OperatorMutationAllowed, RepoDep, WatcherDep
from app.pipeline.watch import ClusterStatus
from app.sections import Failure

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
    failures: list[Failure] = []
    warnings: list[Failure] = []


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
    dependencies=[OperatorMutationAllowed],
)
async def reset(repo: RepoDep) -> None:
    """Closes the merge request and deletes its branch. Nothing that runs is touched."""
    await repo.reset()


@router.post(
    "/apply",
    response_model=ApplyStatus,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Validate the Candidate and merge it",
    dependencies=[OperatorMutationAllowed],
)
async def apply(applier: ApplierDep) -> ApplyStatus:
    """Validates in the background; poll `GET /apply`. On success the merge request merges
    into the main branch, and Argo CD delivers it."""
    request = await applier.start()
    return ApplyStatus(merge_request=request.url, head=request.head, state="pending")


@router.get("/apply", response_model=ApplyStatus, summary="The Candidate's validation")
async def apply_status(repo: RepoDep, applier: ApplierDep) -> ApplyStatus:
    """The verdict on the merge request's head, read from the Git provider."""
    request = await repo.merge_request()
    last = applier.last
    if request is None:
        # Merged, or about to be: what this Apchi last did is the answer.
        if last is None:
            return ApplyStatus(merge_request=None, head=None, state="none")
        return ApplyStatus(
            merge_request=None,
            head=last.head,
            state=last.state,
            failures=last.failures,
            warnings=last.warnings,
        )
    verdict = await repo.git.status(request.head)
    last = last if last and last.head == request.head else None
    # Validated but not yet merged is still pending.
    state = "pending" if last and last.state == "pending" else verdict.state if verdict else "none"
    return ApplyStatus(
        merge_request=request.url,
        head=request.head,
        state=state,
        description=verdict.description if verdict else "",
        failures=last.failures if last else [],
        warnings=last.warnings if last else [],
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
