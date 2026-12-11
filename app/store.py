"""The configuration, kept in Git with its secrets in Vault (ADR-0012).

`main` is the configuration that runs. The Candidate is one working branch with one open merge
request: every edit is a commit on it, named after the person who made it, and Apply merges
it. With no working branch, the Candidate is `main` itself and has no changes.

Each Section is one YAML file under `apchi/`, and the Admin values are `apchi/admin.yaml`.
"""

import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, Final

import yaml
from pydantic import BaseModel, Field, PrivateAttr

from app.api.errors import Conflict
from app.auth.actor import actor
from app.changes import Change, Files, changes_between, summary
from app.delivery import VALUES_PATH
from app.git import Commit, GitProvider, MergeRequest
from app.git import Conflict as GitConflict
from app.secrets import is_reference, resolve, secrets_in, stash
from app.sections import SectionName
from app.sections.admin import AdminValues
from app.sections.registry import SECTIONS
from app.vault import Vault

logger = logging.getLogger(__name__)

DIRECTORY: Final = "apchi"
ADMIN: Final = "admin"
MERGE_REQUEST_TITLE: Final = "Apchi: configuration changes"
#: How a revert's commit message starts, which is how a revert is recognised.
REVERT_PREFIX: Final = "Revert "


def path_of(name: str) -> str:
    return f"{DIRECTORY}/{name}.yaml"


#: Every file the configuration is made of, in a stable order.
NAMES: Final[tuple[str, ...]] = (*SECTIONS, ADMIN)


@dataclass
class _Origin:
    """Where a loaded Candidate came from, so saving it writes only what changed and refuses
    to overwrite a change somebody else made in between."""

    ref: str
    blobs: dict[str, str | None] = field(default_factory=dict)
    files: Files = field(default_factory=dict)
    secrets: dict[str, tuple[dict[str, Any], str]] = field(default_factory=dict)


class Candidate(BaseModel):
    """The configuration Operators and Admins edit."""

    sections: dict[SectionName, dict[str, Any]] = Field(default_factory=dict)
    admin: AdminValues = Field(default_factory=AdminValues)
    _origin: _Origin | None = PrivateAttr(default=None)

    def resources(self, section: SectionName) -> dict[str, Any]:
        return self.sections.setdefault(section, {})

    def files(self) -> Files:
        dumped = self.model_dump(mode="json")
        files: Files = {name: dumped["sections"].get(name) or {} for name in SECTIONS}
        files[ADMIN] = dumped["admin"]
        return files


class Store:
    def __init__(
        self,
        git: GitProvider,
        vault: Vault,
        main: str = "main",
        branch: str = "apchi-candidate",
        deliver: Callable[[Files], tuple[str, str]] | None = None,
    ) -> None:
        self.git = git
        self.vault = vault
        self.main = main
        self.branch = branch
        #: Renders what Argo CD delivers, as a path and its content, from the configuration as
        #: Git holds it. Committed with every change, so a revision always carries its own.
        self.deliver = deliver

    async def _read(self, ref: str) -> tuple[Files, dict[str, str | None]]:
        files: Files = {}
        blobs: dict[str, str | None] = {}
        for name in NAMES:
            found = await self.git.read(ref, path_of(name))
            files[name] = (yaml.safe_load(found[0]) or {}) if found else {}
            blobs[name] = found[1] if found else None
        # A repository with no Admin values yet holds the defaults, not a change to them.
        files[ADMIN] = files[ADMIN] or AdminValues().model_dump(mode="json")
        return files, blobs

    async def load(self, ref: str | None = None) -> Candidate:
        """The Candidate, or with `ref` the configuration at that branch or commit."""
        if ref is None:
            ref = self.branch if await self.git.head(self.branch) else self.main
        stored, blobs = await self._read(ref)
        files = await resolve(stored, self.vault.read)
        references = secrets_in(stored)
        values = secrets_in(files)
        candidate = Candidate.model_validate(
            {"sections": {name: files[name] for name in SECTIONS}, "admin": files[ADMIN]}
        )
        candidate._origin = _Origin(
            ref=ref,
            blobs=blobs,
            files=stored,
            secrets={
                path: (reference, values[path])
                for path, reference in references.items()
                if is_reference(reference)
            },
        )
        return candidate

    async def save(self, candidate: Candidate) -> list[Change]:
        """Commit what changed to the working branch, and open its merge request.

        The commit is named after the caller and says what changed, which makes Git's history
        the audit trail.
        """
        origin = candidate._origin or _Origin(ref=self.main)
        after = await stash(candidate.files(), origin.secrets, self.vault.write)
        changed = {name for name in NAMES if after[name] != origin.files.get(name, {})}
        if not changed:
            return []
        changes = changes_between(origin.files, after)
        message = summary(changes) or "configuration"
        starting = origin.ref != self.branch
        files: dict[str, tuple[str | None, str | None]] = {
            path_of(name): (_dump(after[name]), origin.blobs.get(name)) for name in sorted(changed)
        }
        if self.deliver is not None:
            path, content = self.deliver(after)
            found = await self.git.read(origin.ref, path)
            files[path] = (content, found[1] if found else None)
        try:
            await self.git.commit(
                self.branch,
                files,
                message,
                actor().subject,
                start=origin.ref if starting else None,
            )
        except GitConflict as conflict:
            raise Conflict(
                "Somebody else changed this part of the configuration since it was read. "
                "Read it again and repeat the change."
            ) from conflict
        if await self.git.merge_request(self.branch) is None:
            await self.git.open_merge_request(self.branch, self.main, MERGE_REQUEST_TITLE)
        logger.info("committed %s", message, extra={"author": actor().subject})
        return changes

    async def merge_request(self) -> MergeRequest | None:
        return await self.git.merge_request(self.branch)

    async def reset(self) -> None:
        """Discard every change: close the merge request and delete the working branch."""
        if (request := await self.merge_request()) is not None:
            await self.git.close(request)
        await self.git.delete_branch(self.branch)
        logger.info("discarded the candidate", extra={"author": actor().subject})

    async def revert(self, commit: Commit, why: str) -> str:
        """Put `main` back to what it was before `commit`, as a commit of its own that Argo CD
        delivers like any other. The configuration and its delivery go back together."""
        parent = commit.parents[0]
        paths = [*(path_of(name) for name in NAMES), VALUES_PATH]
        files: dict[str, tuple[str | None, str | None]] = {}
        for path in paths:
            before = await self.git.read(parent, path)
            now = await self.git.read(self.main, path)
            if (before and before[0]) != (now and now[0]):
                files[path] = (before[0] if before else None, now[1] if now else None)
        message = f"{REVERT_PREFIX}{commit.sha[:12]}: {why}"
        sha = await self.git.commit(self.main, files, message, actor().subject)
        logger.warning("reverted %s", commit.sha[:12], extra={"reason": why})
        return sha

    async def review(self) -> list[Change]:
        """What merging the Candidate would change on `main`."""
        if not await self.git.head(self.branch):
            return []
        before, _ = await self._read(self.main)
        after, _ = await self._read(self.branch)
        return changes_between(before, after)


def _dump(content: dict[str, Any]) -> str:
    return yaml.safe_dump(content, sort_keys=True, allow_unicode=True, default_flow_style=False)
