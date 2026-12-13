"""An Admin's: enforcing the grants, and clearing a halted delivery. Trino's server
configuration and Raw Files are edited in Git: Apchi only reads them."""

from fastapi import APIRouter, status

from app.api.deps import RepoDep, SettingsDep, WatcherDep
from app.api.edit import commit
from app.sections import permissions
from app.sections.permissions import Permissions

router = APIRouter(prefix="/admin", tags=["admin"])


@router.put(
    "/permissions/enforced",
    response_model=Permissions,
    summary="Enforce the grants, or stop enforcing them",
)
async def put_enforced(enforced: bool, repo: RepoDep, settings: SettingsDep) -> Permissions:
    """Enforcing denies every identity what no grant gives it, on a cluster already serving
    them."""
    candidate = await repo.load()
    found = permissions.read(candidate.files.get(permissions.PATH))
    found = found.model_copy(update={"enforced": enforced})
    rendered = permissions.render(found, settings.trino_user)
    await commit(repo, candidate, {permissions.PATH: rendered}, settings)
    return found


@router.delete(
    "/halt",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Clear a halted delivery",
)
async def clear_halt(watcher: WatcherDep) -> None:
    """After a revert failed to sync too, once the platform has fixed the cause."""
    await watcher.clear()
