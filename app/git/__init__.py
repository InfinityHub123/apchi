"""The Git provider Apchi keeps the configuration in (ADR-0012).

GitLab is the target and Forgejo is what the tests run. Both are reached through the one
interface below, so nothing outside this package knows which is in use.
"""

from dataclasses import dataclass
from typing import Literal, Protocol

#: A commit status. GitLab and Forgejo name a failure differently; the providers translate.
State = Literal["pending", "success", "failure"]


@dataclass(frozen=True)
class MergeRequest:
    number: int
    branch: str
    target: str
    head: str
    url: str


@dataclass(frozen=True)
class Commit:
    sha: str
    message: str
    author: str
    date: str
    parents: tuple[str, ...]


@dataclass(frozen=True)
class Status:
    state: State
    description: str


class Conflict(Exception):
    """A file changed on the branch after it was read, so the write was refused."""


class GitProvider(Protocol):
    async def read(self, ref: str, path: str) -> tuple[str, str] | None:
        """A file's content and blob id at `ref`, or None when it is not there."""
        ...

    async def head(self, branch: str) -> str | None:
        """The commit a branch points at, or None when there is no such branch."""
        ...

    async def commit(
        self,
        branch: str,
        files: dict[str, tuple[str | None, str | None]],
        message: str,
        author: str,
        start: str | None = None,
    ) -> str:
        """Commit `files` to `branch`, creating it from `start` when it does not exist yet.

        Each file maps to its new content and the blob id it was read at. None content deletes
        the file, and a None blob id creates it. A blob id that no longer matches raises
        `Conflict`.
        """
        ...

    async def delete_branch(self, branch: str) -> None: ...

    async def open_merge_request(self, branch: str, target: str, title: str) -> MergeRequest: ...

    async def merge_requests(self) -> list[MergeRequest]:
        """Every open merge request."""
        ...

    async def merge(self, request: MergeRequest, message: str) -> None:
        """Merge, and return once the target branch holds the merge. The source branch stays
        until it is deleted."""
        ...

    async def close(self, request: MergeRequest) -> None:
        """Close without merging. The branch stays until it is deleted."""
        ...

    async def set_status(self, sha: str, state: State, description: str) -> None: ...

    async def status(self, sha: str) -> Status | None:
        """Apchi's status on a commit, or None when it has posted none."""
        ...

    async def history(self, branch: str, limit: int, path: str | None = None) -> list[Commit]:
        """Newest first; with `path`, only the commits that changed that file."""
        ...

    async def mainline(self, branch: str, limit: int) -> list[Commit]:
        """Newest first, following only each commit's first parent: the commits made on
        `branch` itself, a merge counting as one."""
        ...

    async def aclose(self) -> None: ...


#: How long a provider is given to finish what it does in the background around a merge.
SETTLE_SECONDS = 60.0

#: The context every status Apchi posts is filed under.
STATUS_CONTEXT = "apchi/validation"
