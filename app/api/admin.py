"""The Admin surface: values only an Admin sets, saved to the same Candidate as everything else
and applied with it."""

import logging
from pathlib import PurePosixPath

from fastapi import APIRouter, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import AdminMutationAllowed, SettingsDep, StoreDep
from app.api.errors import NotFound, UnprocessablePayload
from app.config import Settings
from app.sections.admin import MAX_PRESERVED_MAPPINGS
from app.sections.base import CoordinatorDirectory, CoordinatorFile
from app.sections.certificate_mapping.model import CertificateMappingWrite
from app.sections.certificate_mapping.section import validate_patterns
from app.sections.raw_files import (
    CONFIG_DIR,
    MAX_FILES,
    RawFile,
    RawFileWrite,
    normalised,
    too_large,
    within_config_dir,
)
from app.sections.registry import REGISTERED
from app.sections.server_configuration import (
    DEFAULT_LISTENER_PATH,
    LISTENER_DIR,
    RENDERED_PATHS,
    ServerConfiguration,
    render_coordinator,
    render_worker,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/admin", tags=["admin"])


class PreservedMappings(BaseModel):
    """The patterns a Cluster ran before Apchi, kept alive while its clients migrate."""

    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "patterns": [
                        {"pattern": "CN=([^,]+), OU=legacy.*", "user": "$1", "case": "lower"}
                    ]
                }
            ]
        }
    )

    patterns: list[CertificateMappingWrite] = Field(
        default_factory=list,
        max_length=MAX_PRESERVED_MAPPINGS,
        description=(
            "Evaluated in the order given, beneath the Operator's pattern, so a subject "
            "matching both resolves to the convention being migrated to."
        ),
    )


@router.get(
    "/certificate-mapping/preserved",
    response_model=PreservedMappings,
    summary="Mapping patterns preserved through a migration",
)
async def get_preserved_mappings(store: StoreDep) -> PreservedMappings:
    return PreservedMappings(patterns=(await store.load()).admin.preserved_certificate_mappings)


@router.put(
    "/certificate-mapping/preserved",
    response_model=PreservedMappings,
    summary="Replace the preserved mapping patterns",
    dependencies=[AdminMutationAllowed],
)
async def set_preserved_mappings(
    preserved: PreservedMappings, store: StoreDep
) -> PreservedMappings:
    validate_patterns(preserved.patterns)
    candidate = await store.load()
    candidate.admin.preserved_certificate_mappings = preserved.patterns
    await store.save(candidate)
    return preserved


class PermissionEnforcement(BaseModel):
    """Whether a Trino Identity may reach only what it has been granted."""

    model_config = ConfigDict(extra="forbid", json_schema_extra={"examples": [{"enforced": True}]})

    enforced: bool = Field(
        description=(
            "False leaves the generated rules ending in a catch-all that allows everything "
            "to everyone, which is what a Cluster did before Apchi was installed."
        )
    )


@router.get(
    "/permissions/enforcement",
    response_model=PermissionEnforcement,
    summary="Whether grants are enforced",
)
async def get_enforcement(store: StoreDep) -> PermissionEnforcement:
    return PermissionEnforcement(enforced=(await store.load()).admin.enforce_permissions)


@router.put(
    "/permissions/enforcement",
    response_model=PermissionEnforcement,
    summary="Decide whether grants are enforced",
    dependencies=[AdminMutationAllowed],
)
async def set_enforcement(
    enforcement: PermissionEnforcement, store: StoreDep
) -> PermissionEnforcement:
    """On a Cluster already serving users, turning this on denies every identity without a
    grant everything it had, so it is an Admin's decision."""
    candidate = await store.load()
    candidate.admin.enforce_permissions = enforcement.enforced
    await store.save(candidate)
    return enforcement


class RenderedFiles(BaseModel):
    """The files rendered for each role from the Candidate."""

    model_config = ConfigDict(extra="forbid")

    coordinator: dict[str, str]
    worker: dict[str, str]


@router.get(
    "/server-configuration",
    response_model=ServerConfiguration,
    summary="The Admin's properties for Trino's own files",
)
async def get_server_configuration(store: StoreDep) -> ServerConfiguration:
    return (await store.load()).admin.server_configuration


@router.put(
    "/server-configuration",
    response_model=ServerConfiguration,
    summary="Replace the Admin's properties for Trino's own files",
    dependencies=[AdminMutationAllowed],
)
async def set_server_configuration(
    configuration: ServerConfiguration, store: StoreDep
) -> ServerConfiguration:
    """Wiring and sizing are the chart's and are refused by the model. Everything else Trino
    judges, on the validation probe at Apply."""
    candidate = await store.load()
    candidate.admin.server_configuration = configuration
    await store.save(candidate)
    return configuration


@router.get(
    "/server-configuration/files",
    response_model=RenderedFiles,
    summary="The files Apchi renders for Trino",
)
async def get_rendered_files(store: StoreDep, settings: SettingsDep) -> RenderedFiles:
    configuration = (await store.load()).admin.server_configuration
    return RenderedFiles(
        coordinator=render_coordinator(configuration, settings),
        worker=render_worker(configuration, settings),
    )


@router.get("/files", response_model=list[RawFile], summary="Raw files an Admin has written")
async def list_raw_files(store: StoreDep) -> list[RawFile]:
    """Which paths exist and how big they are, never their content: any of it may be a
    credential."""
    files = (await store.load()).admin.raw_files
    return [
        RawFile(path=path, bytes=len(content.encode())) for path, content in sorted(files.items())
    ]


def _owner_of(path: str, settings: Settings) -> str | None:
    """What Apchi already renders at this path, if anything. A Raw File there would replace it."""
    candidate = PurePosixPath(path)
    if str(candidate) in RENDERED_PATHS:
        return "the Server Configuration"
    if candidate.is_relative_to(LISTENER_DIR) or str(candidate) == DEFAULT_LISTENER_PATH:
        return "the Server Configuration (event-listener.properties)"
    for section in REGISTERED:
        for spec in section.coordinator_files(settings):
            declared = PurePosixPath(spec.path)
            if isinstance(spec, CoordinatorFile) and candidate == declared:
                return section.name
            if isinstance(spec, CoordinatorDirectory) and candidate.is_relative_to(declared):
                return section.name
    return None


def _usable(path: str, settings: Settings, existing: int) -> str:
    """The normalised path, or a refusal saying why it cannot be used."""
    candidate = normalised(path if path.startswith("/") else f"/{path}")
    if not within_config_dir(candidate):
        raise UnprocessablePayload(
            f"{candidate!r} is not under {CONFIG_DIR}.",
            details=[{"property": "path", "problem": f"must be under {CONFIG_DIR}"}],
        )
    if (owner := _owner_of(candidate, settings)) is not None:
        where = (
            "PUT /api/v1/admin/server-configuration"
            if owner.startswith("the Server Configuration")
            else f"the {owner} Section"
        )
        raise UnprocessablePayload(
            f"Apchi renders {candidate!r} itself, for {owner}, so a raw file there would "
            f"replace it. Set what you need through {where} instead.",
            details=[{"property": "path", "problem": f"rendered by Apchi, for {owner}"}],
        )
    if existing >= MAX_FILES:
        raise UnprocessablePayload(
            f"There are already {existing} raw files, which is the limit.",
            details=[{"property": "path", "problem": f"at the limit of {MAX_FILES} raw files"}],
        )
    return candidate


@router.put(
    "/files/{path:path}",
    response_model=RawFile,
    summary="Write a raw Trino configuration file",
    dependencies=[AdminMutationAllowed],
)
async def write_raw_file(
    path: str, write: RawFileWrite, store: StoreDep, settings: SettingsDep
) -> RawFile:
    """Delivered as written: Apchi does not parse the content, and the probe judges it at
    Apply. The whole of it is a secret, kept in Vault."""
    candidate = await store.load()
    files = candidate.admin.raw_files
    wanted = _usable(
        path, settings, existing=len([p for p in files if p != normalised(f"/{path.lstrip('/')}")])
    )
    updated = {**files, wanted: write.content}
    if (problem := too_large(updated)) is not None:
        raise UnprocessablePayload(
            problem, details=[{"property": "content", "problem": "the raw files are too large"}]
        )
    candidate.admin.raw_files = updated
    await store.save(candidate)
    logger.warning(
        "admin wrote a raw file",
        extra={"raw_file": wanted, "raw_file_bytes": len(write.content.encode())},
    )
    return RawFile(path=wanted, bytes=len(write.content.encode()))


@router.delete(
    "/files/{path:path}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a raw file",
    dependencies=[AdminMutationAllowed],
)
async def delete_raw_file(path: str, store: StoreDep) -> None:
    candidate = await store.load()
    wanted = normalised(path if path.startswith("/") else f"/{path}")
    if wanted not in candidate.admin.raw_files:
        raise NotFound(f"No raw file at {wanted!r}.")
    candidate.admin.raw_files = {p: c for p, c in candidate.admin.raw_files.items() if p != wanted}
    await store.save(candidate)
    logger.warning("admin removed a raw file", extra={"raw_file": wanted})
