"""Reading the Candidate for an edit, and committing what the edit changed."""

from app.config import Settings
from app.repo import Candidate, Change, Repo
from app.sections import permissions


async def commit(
    repo: Repo, candidate: Candidate, files: dict[str, str | None], settings: Settings
) -> list[Change]:
    """Commit `files`, with the access-control rules beside them when there are none yet:
    those rules are what let only delivery manage catalogs, so a configuration never lacks
    them."""
    if permissions.PATH not in candidate.files and permissions.PATH not in files:
        files = {
            **files,
            permissions.PATH: permissions.render(permissions.Permissions(), settings.trino_user),
        }
    return await repo.save(candidate, files)
