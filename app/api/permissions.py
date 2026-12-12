"""Permissions: grants, kept in Trino's `access-control/rules.json`. Trino re-reads the file, so
a change needs no restart."""

from fastapi import APIRouter

from app.api.deps import OperatorMutationAllowed, RepoDep, SettingsDep
from app.api.edit import commit
from app.sections.permissions import PATH, Grant, Permissions, read, render

router = APIRouter(prefix="/permissions", tags=["permissions"])


@router.get("", response_model=Permissions, summary="The grants, and whether they are enforced")
async def get_permissions(repo: RepoDep) -> Permissions:
    return read((await repo.load()).files.get(PATH))


@router.put(
    "/grants",
    response_model=Permissions,
    summary="Replace the grants",
    dependencies=[OperatorMutationAllowed],
)
async def put_grants(grants: list[Grant], repo: RepoDep, settings: SettingsDep) -> Permissions:
    candidate = await repo.load()
    permissions = read(candidate.files.get(PATH)).model_copy(update={"grants": grants})
    await commit(repo, candidate, {PATH: render(permissions, settings.trino_user)}, settings)
    return permissions
