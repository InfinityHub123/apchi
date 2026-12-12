"""Catalogs: one `catalogs/<name>.properties` each. Applied by SQL, so a change never restarts
Trino."""

from fastapi import APIRouter, status

from app.api.deps import OperatorMutationAllowed, RepoDep, SettingsDep
from app.api.edit import commit
from app.api.errors import NotFound, UnprocessablePayload
from app.sections.catalogs import (
    Catalog,
    CatalogName,
    CatalogWrite,
    path_of,
    problems,
    read,
    render,
)

router = APIRouter(prefix="/catalogs", tags=["catalogs"])


@router.get("", response_model=list[Catalog], summary="Every catalog")
async def list_catalogs(repo: RepoDep) -> list[Catalog]:
    return list(read((await repo.load()).files).values())


@router.get("/{name}", response_model=Catalog, summary="One catalog")
async def get_catalog(name: CatalogName, repo: RepoDep) -> Catalog:
    found = read((await repo.load()).files)
    if name not in found:
        raise NotFound(f"No catalog named {name!r}.")
    return found[name]


@router.put(
    "/{name}",
    response_model=Catalog,
    summary="Create or replace a catalog",
    dependencies=[OperatorMutationAllowed],
)
async def put_catalog(
    name: CatalogName, write: CatalogWrite, repo: RepoDep, settings: SettingsDep
) -> Catalog:
    if found := problems(write):
        raise UnprocessablePayload(
            "The catalog cannot be written.", [{"problem": p} for p in found]
        )
    await commit(repo, await repo.load(), {path_of(name): render(write)}, settings)
    return Catalog(name=name, **write.model_dump())


@router.delete(
    "/{name}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a catalog",
    dependencies=[OperatorMutationAllowed],
)
async def delete_catalog(name: CatalogName, repo: RepoDep, settings: SettingsDep) -> None:
    candidate = await repo.load()
    if path_of(name) not in candidate.files:
        raise NotFound(f"No catalog named {name!r}.")
    await commit(repo, candidate, {path_of(name): None}, settings)
