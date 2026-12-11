"""The Admin surface: values only an Admin sets, saved to the same Candidate as everything else
and applied with it."""

import logging

from fastapi import APIRouter, status
from pydantic import BaseModel, ConfigDict, Field

from app.api.deps import AdminMutationAllowed, StoreDep
from app.api.errors import NotFound, UnprocessablePayload
from app.sections.admin import MAX_PRESERVED_MAPPINGS
from app.sections.certificate_mapping.model import CertificateMappingWrite
from app.sections.certificate_mapping.section import validate_patterns
from app.sections.raw_files import (
    MAX_FILES,
    RawFile,
    RawFileWrite,
    name_problem,
    path_of,
    too_large,
)
from app.sections.server_configuration import ServerConfiguration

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
    """What the chart or Apchi sets is refused by the model. Everything else Trino judges, on
    the validation probe at Apply."""
    candidate = await store.load()
    candidate.admin.server_configuration = configuration
    await store.save(candidate)
    return configuration


@router.get("/files", response_model=list[RawFile], summary="Raw files an Admin has written")
async def list_raw_files(store: StoreDep) -> list[RawFile]:
    """Which files exist and how big they are, never their content."""
    files = (await store.load()).admin.raw_files
    return [
        RawFile(name=name, path=path_of(name), bytes=len(content.encode()))
        for name, content in sorted(files.items())
    ]


@router.put(
    "/files/{name}",
    response_model=RawFile,
    summary="Write a raw file into /etc/trino/raw",
    dependencies=[AdminMutationAllowed],
)
async def write_raw_file(name: str, write: RawFileWrite, store: StoreDep) -> RawFile:
    """Delivered as written to /etc/trino/raw/{name}; the probe judges it at Apply. The
    content is a secret, kept in Vault."""
    if (problem := name_problem(name)) is not None:
        raise UnprocessablePayload(problem, details=[{"property": "name", "problem": problem}])
    if "{{" in write.content:
        # Helm renders the Secret holding it as a template, so this would be read as one.
        raise UnprocessablePayload(
            "A raw file cannot contain '{{'.",
            details=[{"property": "content", "problem": "contains '{{'"}],
        )
    candidate = await store.load()
    files = candidate.admin.raw_files
    if name not in files and len(files) >= MAX_FILES:
        raise UnprocessablePayload(
            f"There are already {len(files)} raw files, which is the limit.",
            details=[{"property": "name", "problem": f"at the limit of {MAX_FILES} raw files"}],
        )
    updated = {**files, name: write.content}
    if (problem := too_large(updated)) is not None:
        raise UnprocessablePayload(
            problem, details=[{"property": "content", "problem": "the raw files are too large"}]
        )
    candidate.admin.raw_files = updated
    await store.save(candidate)
    logger.warning(
        "admin wrote a raw file",
        extra={"raw_file": name, "raw_file_bytes": len(write.content.encode())},
    )
    return RawFile(name=name, path=path_of(name), bytes=len(write.content.encode()))


@router.delete(
    "/files/{name}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a raw file",
    dependencies=[AdminMutationAllowed],
)
async def delete_raw_file(name: str, store: StoreDep) -> None:
    candidate = await store.load()
    if name not in candidate.admin.raw_files:
        raise NotFound(f"No raw file named {name!r}.")
    candidate.admin.raw_files = {
        key: content for key, content in candidate.admin.raw_files.items() if key != name
    }
    await store.save(candidate)
    logger.warning("admin removed a raw file", extra={"raw_file": name})
