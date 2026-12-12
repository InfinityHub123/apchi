"""Resource groups and the certificate mapping: one file each, in Trino's own format, read and
replaced whole. Trino reads both only at startup, so a change restarts it."""

import json

from fastapi import APIRouter, status

from app.api.deps import OperatorMutationAllowed, RepoDep, SettingsDep
from app.api.edit import commit
from app.api.errors import NotFound
from app.sections import certificate_mapping, resource_groups
from app.sections.certificate_mapping import CertificateMapping
from app.sections.resource_groups import ResourceGroups

router = APIRouter()


async def _read(repo: RepoDep, path: str) -> dict[str, object]:
    content = (await repo.load()).files.get(path)
    if content is None:
        raise NotFound(f"{path} is not configured.")
    found: dict[str, object] = json.loads(content)
    return found


async def _remove(repo: RepoDep, settings: SettingsDep, path: str) -> None:
    candidate = await repo.load()
    if path not in candidate.files:
        raise NotFound(f"{path} is not configured.")
    await commit(repo, candidate, {path: None}, settings)


@router.get(
    "/resource-groups",
    response_model=ResourceGroups,
    response_model_by_alias=True,
    response_model_exclude_none=True,
    tags=["resource groups"],
    summary="The resource groups",
)
async def get_resource_groups(repo: RepoDep) -> ResourceGroups:
    return ResourceGroups.model_validate(await _read(repo, resource_groups.PATH))


@router.put(
    "/resource-groups",
    response_model=ResourceGroups,
    response_model_by_alias=True,
    response_model_exclude_none=True,
    tags=["resource groups"],
    summary="Replace the resource groups",
    dependencies=[OperatorMutationAllowed],
)
async def put_resource_groups(
    groups: ResourceGroups, repo: RepoDep, settings: SettingsDep
) -> ResourceGroups:
    await commit(repo, await repo.load(), {resource_groups.PATH: groups.render()}, settings)
    return groups


@router.delete(
    "/resource-groups",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["resource groups"],
    summary="Stop using resource groups",
    dependencies=[OperatorMutationAllowed],
)
async def delete_resource_groups(repo: RepoDep, settings: SettingsDep) -> None:
    await _remove(repo, settings, resource_groups.PATH)


@router.get(
    "/certificate-mapping",
    response_model=CertificateMapping,
    response_model_exclude_none=True,
    tags=["certificate mapping"],
    summary="How certificate subjects become Trino users",
)
async def get_certificate_mapping(repo: RepoDep) -> CertificateMapping:
    return CertificateMapping.model_validate(await _read(repo, certificate_mapping.PATH))


@router.put(
    "/certificate-mapping",
    response_model=CertificateMapping,
    response_model_exclude_none=True,
    tags=["certificate mapping"],
    summary="Replace the certificate mapping",
    dependencies=[OperatorMutationAllowed],
)
async def put_certificate_mapping(
    mapping: CertificateMapping, repo: RepoDep, settings: SettingsDep
) -> CertificateMapping:
    await commit(repo, await repo.load(), {certificate_mapping.PATH: mapping.render()}, settings)
    return mapping


@router.delete(
    "/certificate-mapping",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["certificate mapping"],
    summary="Remove the certificate mapping",
    dependencies=[OperatorMutationAllowed],
)
async def delete_certificate_mapping(repo: RepoDep, settings: SettingsDep) -> None:
    await _remove(repo, settings, certificate_mapping.PATH)
