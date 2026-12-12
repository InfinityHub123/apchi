"""Client certificates: upload a ZIP with a certificate and its key. Uploading under a name
that exists replaces it, which is how a renewal keeps every catalog that names it."""

from typing import Annotated

from fastapi import APIRouter, File, Query, UploadFile, status

from app.api.deps import OperatorMutationAllowed, RepoDep, SettingsDep
from app.api.edit import commit
from app.api.errors import Conflict, NotFound, UnprocessablePayload
from app.sections import client_certificates as certificates
from app.sections.client_certificates import (
    BundleProblem,
    CertificateName,
    ClientCertificate,
    Status,
)

router = APIRouter(prefix="/client-certificates", tags=["client certificates"])


@router.get("", response_model=list[ClientCertificate], summary="Every client certificate")
async def list_certificates(
    repo: RepoDep,
    settings: SettingsDep,
    state: Annotated[Status | None, Query(alias="status")] = None,
) -> list[ClientCertificate]:
    """`?status=expiring` finds what to renew before a catalog stops connecting."""
    files = (await repo.load()).files
    described = [
        certificates.describe(
            name,
            files[certificates.certificate_path(name)],
            settings.certificate_expiring_within_days,
        )
        for name in certificates.names(files)
    ]
    return [c for c in described if state is None or c.status == state]


@router.put(
    "/{name}",
    response_model=ClientCertificate,
    summary="Upload a certificate and its key as a ZIP",
    dependencies=[OperatorMutationAllowed],
)
async def put_certificate(
    name: CertificateName,
    archive: Annotated[
        UploadFile, File(description="A ZIP holding a certificate and its private key.")
    ],
    repo: RepoDep,
    settings: SettingsDep,
) -> ClientCertificate:
    try:
        certificate, key = certificates.read(await archive.read())
    except BundleProblem as problem:
        raise UnprocessablePayload(str(problem)) from problem
    candidate = await repo.load()
    files = {certificates.certificate_path(name): certificate, certificates.key_path(name): key}
    if (size := certificates.size({**candidate.files, **files})) > certificates.MAX_BYTES:
        raise UnprocessablePayload(
            f"The certificates would take {size} bytes, past the {certificates.MAX_BYTES} one "
            "Kubernetes Secret holds. Remove one that is no longer used."
        )
    await commit(repo, candidate, dict(files), settings)
    return certificates.describe(name, certificate, settings.certificate_expiring_within_days)


@router.delete(
    "/{name}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Remove a client certificate",
    dependencies=[OperatorMutationAllowed],
)
async def delete_certificate(name: CertificateName, repo: RepoDep, settings: SettingsDep) -> None:
    candidate = await repo.load()
    path = certificates.certificate_path(name)
    if path not in candidate.files:
        raise NotFound(f"No client certificate named {name!r}.")
    mount = f"{certificates.MOUNT}/{name}."
    if users := [p for p, content in candidate.files.items() if mount in content]:
        raise Conflict(f"{name!r} is still named by {', '.join(sorted(users))}.")
    await commit(repo, candidate, {path: None, certificates.key_path(name): None}, settings)
