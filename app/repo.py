"""The configuration in Git, its secrets in Vault (ADR-0012).

The configuration is a client's folder, and in it the one values file Apchi edits
(`app.values`). `main` is what runs. The Candidate is a branch of its own: every edit is a
commit on it, named after the person who made it. With no branch, the Candidate is `main`
itself, and the next edit starts one. Apply opens its merge request, whose pipeline validates
it, and has the Git provider merge it once that passes; a request whose pipeline failed is
closed at the next Apply and a new one opened, which runs the pipeline again.

Each change set gets a new branch rather than reusing one name: a Git provider deletes a merged
branch and closes its requests in the background, which would otherwise close the next one.

One repository may hold every client's folder. Each client has its own Candidate, its branches
named after its folder, and its own history: the commits on `main` that changed its values file.
"""

import logging
import re
import uuid
from dataclasses import dataclass, field
from typing import Final, Literal

from app import values
from app.api.errors import Conflict, UnprocessablePayload
from app.auth.actor import actor
from app.git import Commit, GitProvider, MergeRequest
from app.git import Conflict as GitConflict
from app.secrets import Known, open_files, refusal, seal
from app.vault import Vault

logger = logging.getLogger(__name__)

#: How a revert's commit message starts, which is how a revert is recognised.
REVERT_PREFIX: Final = "Revert "

_SIGNS = {"created": "+", "updated": "~", "removed": "-"}

#: How many commits back along `main` the client's last change is looked for. Other clients'
#: merges are on the same line, so it is far more than one client's changes in a while.
_REACH: Final = 100
#: How many hex digits name a change set's branch after the prefix.
_ID: Final = 8


@dataclass(frozen=True)
class Change:
    path: str
    action: Literal["created", "updated", "removed"]

    def __str__(self) -> str:
        return f"{_SIGNS[self.action]}{self.path}"


def changes_between(before: dict[str, str], after: dict[str, str]) -> list[Change]:
    return [
        Change(
            path, "created" if path not in before else "removed" if path not in after else "updated"
        )
        for path in sorted(before.keys() | after.keys())
        if before.get(path) != after.get(path)
    ]


@dataclass
class Candidate:
    """The files as an edit reads them, secrets included, and where they were read from."""

    files: dict[str, str]
    ref: str
    #: The open request's branch it was read from, or None when it was read from `main`.
    branch: str | None = None
    #: The files as Git holds them, secrets as placeholders.
    stored: dict[str, str] = field(default_factory=dict)
    known: Known = field(default_factory=dict)
    #: The values file as read, and its blob, which a save must still find.
    text: str = ""
    blob: str | None = None


class Repo:
    def __init__(
        self,
        git: GitProvider,
        vault: Vault,
        main: str = "main",
        prefix: str = "apchi-candidate",
        folder: str = "",
        values_file: str = "values.yaml",
    ) -> None:
        self.git = git
        self.vault = vault
        self.main = main
        folder = folder.strip("/")
        self.folder = folder
        #: How this client's branches start; another client's never match it.
        self.prefix = "-".join(filter(None, [prefix, folder.replace("/", "-")]))
        #: This client's values file in the repository.
        self.path = f"{folder}/{values_file}".lstrip("/")
        #: The values file's blob at each commit; a commit never changes, so neither does it.
        self._blobs: dict[str, str | None] = {}

    async def _stored(self, ref: str) -> tuple[dict[str, str], str, str | None]:
        """The files at `ref` as Git holds them, with the values file's text and blob."""
        found = await self.git.read(ref, self.path)
        text, blob = found if found else ("", None)
        return values.to_files(values.load(text)), text, blob

    async def load(self, ref: str | None = None) -> Candidate:
        """The Candidate, or with `ref` the configuration at that branch or commit."""
        branch = None
        if ref is None:
            branch = await self.branch()
            ref = branch or self.main
        stored, text, blob = await self._stored(ref)
        files, known = await open_files(stored, self.vault)
        return Candidate(files, ref, branch, stored, known, text, blob)

    async def save(self, candidate: Candidate, files: dict[str, str | None]) -> list[Change]:
        """Commit `files` -- new content, or None to remove one -- to the Candidate's branch.
        The commit is named after the caller and says what changed, which makes Git's history
        the audit trail."""
        after = dict(candidate.stored)
        for path, content in sorted(files.items()):
            if content is None:
                after.pop(path, None)
                continue
            if problem := refusal(path, content):
                raise UnprocessablePayload(problem)
            after[path] = await seal(path, content, candidate.known, self.vault)
        changes = changes_between(candidate.stored, after)
        if not changes:
            return []
        doc = values.load(candidate.text)
        values.apply(doc, after)
        values.stamp(doc, uuid.uuid4().hex)
        message = " ".join(map(str, changes))
        branch = candidate.branch or f"{self.prefix}-{uuid.uuid4().hex[:_ID]}"
        try:
            await self.git.commit(
                branch,
                {self.path: (values.dump(doc), candidate.blob)},
                message,
                actor().subject,
                start=None if candidate.branch else candidate.ref,
            )
        except GitConflict as conflict:
            raise Conflict(
                "Somebody else changed the configuration since it was read. Read it again and "
                "repeat the change."
            ) from conflict
        # A first edit that finds another branch already started gives way, so no edit made
        # there is lost. Two at the very same moment both give way, and are repeated.
        if candidate.branch is None and set(await self._branches()) != {branch}:
            await self._discard(branch)
            raise Conflict(
                "Somebody else started a change at the same time. Read the configuration "
                "again and repeat the change."
            )
        logger.info("committed %s", message, extra={"author": actor().subject})
        return changes

    async def last_change(self) -> Commit | None:
        """The commit on `main` that last changed this client's values file: a merge, a
        revert, or an admin's commit. None when it is further back than `_REACH`."""
        for commit in await self.git.mainline(self.main, _REACH, self.path):
            before = await self._blob(commit.parents[0]) if commit.parents else None
            if await self._blob(commit.sha) != before:
                return commit
        return None

    async def history(self, limit: int) -> list[Commit]:
        """The commits that changed this client's values file, newest first."""
        return await self.git.history(self.main, limit, self.path)

    async def _blob(self, sha: str) -> str | None:
        if sha not in self._blobs:
            if len(self._blobs) >= 4 * _REACH:
                self._blobs.clear()
            found = await self.git.read(sha, self.path)
            self._blobs[sha] = found[1] if found else None
        return self._blobs[sha]

    async def change_at(self, ref: str) -> str | None:
        """The change id the values file at `ref` carries."""
        found = await self.git.read(ref, self.path)
        return values.change_of(found[0]) if found else None

    def _ours(self, branch: str) -> bool:
        return re.fullmatch(rf"{re.escape(self.prefix)}-[0-9a-f]{{{_ID}}}", branch) is not None

    async def _branches(self) -> list[str]:
        # A merged branch is deleted in the background, a moment after the merge: until then it
        # is no Candidate, or an edit made there would be deleted with it.
        return [
            name
            for name in await self.git.branches(f"{self.prefix}-")
            if self._ours(name) and await self.git.ahead(self.main, name)
        ]

    async def branch(self) -> str | None:
        """The Candidate's branch. Two exist only while a first edit gives way; the lower name
        stands in for that moment."""
        found = await self._branches()
        return min(found) if found else None

    async def merge_request(self) -> MergeRequest | None:
        """The Candidate's open merge request, once Apply has opened one."""
        branch = await self.branch()
        found = [
            request
            for request in await self.git.merge_requests()
            if request.branch == branch and request.target == self.main
        ]
        return found[0] if found else None

    async def submit(self) -> MergeRequest | None:
        """The Candidate's merge request, opened for Apply, which starts its pipeline. One whose
        pipeline failed is closed and a new one opened, so the pipeline runs again. None when
        there is nothing to apply."""
        if (branch := await self.branch()) is None:
            return None
        request = await self.merge_request()
        if request is not None:
            checks = await self.git.checks(request)
            if checks is None or checks.state != "failure":
                return request
            await self.git.close(request)
        return await self.git.open_merge_request(branch, self.main, f"Apchi: {self.folder}")

    async def _discard(self, branch: str) -> None:
        for request in await self.git.merge_requests():
            if request.branch == branch:
                await self.git.close(request)
        await self.git.delete_branch(branch)

    async def reset(self) -> None:
        """Discard every change: delete the branch, and close its merge request if it has one."""
        if (branch := await self.branch()) is not None:
            await self._discard(branch)
            logger.info("discarded the candidate", extra={"author": actor().subject})

    async def review(self) -> list[Change]:
        """What merging the Candidate would change on `main`."""
        if (branch := await self.branch()) is None:
            return []
        before, _, _ = await self._stored(self.main)
        after, _, _ = await self._stored(branch)
        return changes_between(before, after)

    async def revert(self, commit: Commit, why: str) -> str:
        """Put `main` back to what it was before `commit`, as a commit of its own that Argo CD
        delivers like any other.

        Every secret the earlier files name is read first: Vault keeps a limited number of
        versions, and a revert to one it has pruned would be a commit Argo CD cannot render.
        """
        before = await self.git.read(commit.parents[0], self.path)
        now = await self.git.read(self.main, self.path)
        doc = values.load(before[0] if before else "")
        await open_files(values.to_files(doc), self.vault)
        # A change of its own, or a cluster's status for the revert would read as the parent's.
        values.stamp(doc, uuid.uuid4().hex)
        writes: dict[str, tuple[str | None, str | None]] = {
            self.path: (values.dump(doc), now[1] if now else None)
        }
        message = f"{REVERT_PREFIX}{commit.sha[:12]}: {why}"
        sha = await self.git.commit(self.main, writes, message, actor().subject)
        logger.warning("reverted %s", commit.sha[:12], extra={"reason": why})
        return sha
