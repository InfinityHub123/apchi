"""The Client Certificates Section: the operations the pipeline and the API share.

No Rollout. A certificate is read when a connection is opened, and the directory it lands in
is already mounted -- so uploading one costs no queries (§7.2, ADR-0005). What it costs
instead is that the file is not there instantly: the kubelet has to project the Secret, which
is why the Catalog DDL that references a certificate is retried rather than issued once.
"""

import logging

from app.adapters.trino import Trino
from app.api.errors import NotFound, UnprocessablePayload
from app.config import Settings
from app.sections import SectionName
from app.sections.admin import AdminValues
from app.sections.base import (
    CoordinatorDirectory,
    Delivery,
    Resources,
    ValidationFailure,
)
from app.sections.client_certificates import SECTION
from app.sections.client_certificates.bundle import Bundle
from app.sections.client_certificates.generator import MOUNT_DIR, render, rendered_size
from app.sections.client_certificates.model import ClientCertificate, describe

logger = logging.getLogger(__name__)


def list_certificates(
    stored: Resources, expiring_within_days: int, status: str | None = None
) -> list[ClientCertificate]:
    """Every staged certificate, newest expiry last, optionally filtered by status.

    The filter is the point of the status at all: an Operator wants to find what is expiring
    before a Catalog stops connecting, not to read expiry dates one at a time.
    """
    described = [
        describe(name, stored[name]["certificate"], expiring_within_days) for name in sorted(stored)
    ]
    return [c for c in described if status is None or c.status == status]


def get_certificate(stored: Resources, name: str, expiring_within_days: int) -> ClientCertificate:
    if name not in stored:
        raise NotFound(f"No client certificate named {name!r} in the Configuration Candidate.")
    return describe(name, stored[name]["certificate"], expiring_within_days)


def store_certificate(
    stored: Resources, name: str, bundle: Bundle, settings: Settings
) -> ClientCertificate:
    """Upload, or replace under the same name.

    Replacing is how renewal works, and it has to keep the name: the Catalogs referencing it
    reference the name, so a renewal that had to be uploaded under a new one would mean
    editing every Catalog that uses it.
    """
    candidate = dict(stored)
    candidate[name] = {
        "certificate": bundle.certificate_pem,
        "private_key": bundle.private_key_pem,
    }
    if (size := rendered_size(candidate)) > settings.client_certificate_max_bytes:
        raise UnprocessablePayload(
            f"Storing {name!r} would take the client certificate Secret to {size} bytes, "
            f"past the {settings.client_certificate_max_bytes} a Kubernetes Secret may "
            "hold. Remove a certificate "
            "that is no longer used, or split this Cluster's certificates across Clusters.",
            details=[{"property": "archive", "problem": "the Secret would be too large"}],
        )
    stored[name] = candidate[name]
    return describe(name, bundle.certificate_pem, settings.certificate_expiring_within_days)


def delete_certificate(stored: Resources, name: str) -> None:
    if name not in stored:
        raise NotFound(f"No client certificate named {name!r} in the Configuration Candidate.")
    del stored[name]


class ClientCertificatesSection:
    """The Client Certificates Section as the pipeline sees it."""

    name: SectionName = SECTION

    def coordinator_files(self, settings: Settings) -> tuple[Delivery, ...]:
        """One directory, mounted by the Admin, holding two files per certificate.

        A directory rather than a list of files because how many there are is the
        Candidate's business: Apchi cannot declare in advance what an Operator will upload.
        """
        return (
            CoordinatorDirectory(
                secret=settings.client_certificate_secret_name,
                path=MOUNT_DIR,
                # Private keys. A connector presents these outward, so Trino must read them,
                # and libpq refuses a key file any wider than 0640 (§13.2).
                credentials=True,
            ),
        )

    def render_files(
        self, desired: Resources, settings: Settings, admin: AdminValues
    ) -> dict[str, str]:
        return render(desired)

    def problems(self, desired: Resources) -> list[ValidationFailure]:
        return []

    def needs_probe(self, desired: Resources) -> bool:
        """No. Trino does not read these at startup -- a certificate is read when a
        connection is opened -- so a probe would prove nothing a parse has not."""
        return False

    async def check_against_probe(
        self, probe: Trino, desired: Resources
    ) -> list[ValidationFailure]:
        return []
