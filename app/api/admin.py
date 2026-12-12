"""An Admin's: Trino's server configuration, Raw Files, enforcing the grants, and clearing a
halted delivery."""

from typing import Annotated

from fastapi import APIRouter, Path, status
from pydantic import BaseModel

from app import properties
from app.api.deps import AdminMutationAllowed, RepoDep, SettingsDep, WatcherDep
from app.api.edit import commit
from app.api.errors import NotFound, UnprocessablePayload
from app.sections import permissions, raw_files, server
from app.sections.permissions import Permissions
from app.sections.raw_files import RawFile, RawFileWrite

router = APIRouter(prefix="/admin", tags=["admin"])

RawName = Annotated[str, Path(pattern=raw_files.NAME.pattern)]


class Properties(BaseModel):
    properties: dict[str, str]


@router.get("/server/{name}", response_model=Properties, summary="One of Trino's own files")
async def get_server(name: server.File, repo: RepoDep) -> Properties:
    content = (await repo.load()).files.get(server.path_of(name), "")
    return Properties(properties=properties.parse(content))


@router.put(
    "/server/{name}",
    response_model=Properties,
    summary="Replace one of Trino's own files",
    dependencies=[AdminMutationAllowed],
)
async def put_server(
    name: server.File, body: Properties, repo: RepoDep, settings: SettingsDep
) -> Properties:
    """Empty removes the file. Trino reads these only at startup, so a change restarts it."""
    if found := server.problems(name, body.properties):
        raise UnprocessablePayload(
            f"{server.path_of(name)} cannot be written.", [{"problem": p} for p in found]
        )
    content = properties.render(body.properties) if body.properties else None
    await commit(repo, await repo.load(), {server.path_of(name): content}, settings)
    return body


@router.get("/files", response_model=list[RawFile], summary="Every Raw File, without content")
async def list_files(repo: RepoDep) -> list[RawFile]:
    return raw_files.listed((await repo.load()).files)


@router.put(
    "/files/{name}",
    response_model=RawFile,
    summary="Write a Raw File",
    dependencies=[AdminMutationAllowed],
)
async def put_file(
    name: RawName, write: RawFileWrite, repo: RepoDep, settings: SettingsDep
) -> RawFile:
    path = f"{raw_files.DIRECTORY}{name}"
    await commit(repo, await repo.load(), {path: write.content}, settings)
    return raw_files.listed({path: write.content})[0]


@router.delete(
    "/files/{name}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a Raw File",
    dependencies=[AdminMutationAllowed],
)
async def delete_file(name: RawName, repo: RepoDep, settings: SettingsDep) -> None:
    candidate = await repo.load()
    path = f"{raw_files.DIRECTORY}{name}"
    if path not in candidate.files:
        raise NotFound(f"No Raw File named {name!r}.")
    await commit(repo, candidate, {path: None}, settings)


@router.put(
    "/permissions/enforced",
    response_model=Permissions,
    summary="Enforce the grants, or stop enforcing them",
    dependencies=[AdminMutationAllowed],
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
    dependencies=[AdminMutationAllowed],
)
async def clear_halt(watcher: WatcherDep) -> None:
    """After a revert failed to sync too, once the platform has fixed the cause."""
    await watcher.clear()
