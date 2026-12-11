"""The Candidate as a whole: what it would change, discarding it, applying it, and history."""

from typing import Literal

from fastapi import APIRouter, Query, Request, status
from pydantic import BaseModel

from app.api.deps import ApplierDep, OperatorMutationAllowed, StoreDep
from app.git import Commit
from app.sections.base import ValidationFailure

router = APIRouter(tags=["candidate"])


class Change(BaseModel):
    file: str
    resource: str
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
    failures: list[ValidationFailure] = []
    warnings: list[ValidationFailure] = []


class ClusterSync(BaseModel):
    """One cluster's last sync, as its Argo CD Application reports it."""

    cluster: str
    revisions: list[str]
    phase: str | None
    message: str


class HistoryEntry(BaseModel):
    sha: str
    message: str
    author: str
    date: str


@router.get("/review", response_model=Review, summary="What applying would change")
async def review(store: StoreDep) -> Review:
    request = await store.merge_request()
    return Review(
        merge_request=request.url if request else None,
        changes=[
            Change(file=c.file, resource=c.resource, action=c.action) for c in await store.review()
        ],
    )


@router.post(
    "/candidate/reset",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Discard every change",
    dependencies=[OperatorMutationAllowed],
)
async def reset(store: StoreDep) -> None:
    """Closes the merge request and deletes its branch. Nothing that runs is touched."""
    await store.reset()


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
async def apply_status(store: StoreDep, applier: ApplierDep) -> ApplyStatus:
    """The verdict on the merge request's head, read from the Git provider."""
    request = await store.merge_request()
    if request is None:
        # Merged, or about to be: what this Apchi last did is the answer.
        last = applier.last
        if last is None:
            return ApplyStatus(merge_request=None, head=None, state="none")
        return ApplyStatus(
            merge_request=None,
            head=last.head,
            state=last.state,
            failures=last.failures,
            warnings=last.warnings,
        )
    verdict = await store.git.status(request.head)
    last = applier.last if applier.last and applier.last.head == request.head else None
    return ApplyStatus(
        merge_request=request.url,
        head=request.head,
        state=verdict.state if verdict else "none",
        description=verdict.description if verdict else "",
        failures=last.failures if last else [],
        warnings=last.warnings if last else [],
    )


@router.get("/history", response_model=list[HistoryEntry], summary="What was applied, newest first")
async def history(
    store: StoreDep, limit: int = Query(default=50, ge=1, le=200)
) -> list[HistoryEntry]:
    commits: list[Commit] = await store.git.history(store.main, limit)
    return [
        HistoryEntry(sha=c.sha, message=c.message, author=c.author, date=c.date) for c in commits
    ]


@router.get("/delivery", response_model=list[ClusterSync], summary="Each cluster's last sync")
async def delivery(request: Request) -> list[ClusterSync]:
    """What Argo CD last did on each cluster: the revision it synced and how it went. A failed
    sync of the main branch's head is reverted by Apchi."""
    syncs = await request.app.state.watcher.syncs()
    return [
        ClusterSync(
            cluster=sync.cluster,
            revisions=list(sync.revisions),
            phase=sync.phase,
            message=sync.message,
        )
        for sync in syncs
    ]
