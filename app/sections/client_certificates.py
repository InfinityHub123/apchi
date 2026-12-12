"""Client certificates: what Trino presents when it connects out, to a database behind mTLS.

Each is `certificates/<name>.pem` and `certificates/<name>.key`, the key kept in Vault. A
catalog names them by their path in the pods, `/etc/trino/certificates/<name>.pem`. Drivers
such as PostgreSQL's read them on each new connection, so a renewal needs no restart there.

Operators upload a ZIP and never convert formats: Apchi finds the certificate and the key by
what they parse as, proves they are a pair, and stores both as PEM.
"""

import io
import re
import zipfile
from datetime import UTC, datetime
from typing import Annotated, Final, Literal

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric.types import PrivateKeyTypes, PublicKeyTypes
from pydantic import BaseModel, Field, StringConstraints

DIRECTORY: Final = "certificates/"
#: Where delivery mounts them on every node.
MOUNT: Final = "/etc/trino/certificates"
#: What one Kubernetes Secret may hold, and every certificate is in one.
MAX_BYTES: Final = 1024 * 1024
_MAX_MEMBER_BYTES: Final = 1024 * 1024
_MAX_MEMBERS: Final = 64

CertificateName = Annotated[
    str, StringConstraints(min_length=1, max_length=63, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
]
Status = Literal["valid", "expiring", "expired"]


class ClientCertificate(BaseModel):
    """A certificate as it is listed. Never the key."""

    name: CertificateName
    certificate_path: str = Field(description="What a catalog property names it by.")
    key_path: str
    subject: str
    issuer: str
    not_after: datetime
    status: Status = Field(description="valid, expiring within the configured window, or expired.")
    fingerprint: str = Field(description="SHA-256 of the certificate.")


class BundleProblem(Exception):
    """The archive is not a certificate and its key, and here is why."""


def certificate_path(name: str) -> str:
    return f"{DIRECTORY}{name}.pem"


def key_path(name: str) -> str:
    return f"{DIRECTORY}{name}.key"


def names(files: dict[str, str]) -> list[str]:
    return sorted(
        match.group(1)
        for path in files
        if (match := re.fullmatch(rf"{DIRECTORY}([^/]+)\.pem", path))
    )


def describe(name: str, pem: str, expiring_within_days: int) -> ClientCertificate:
    certificate = x509.load_pem_x509_certificate(pem.encode())
    expires = certificate.not_valid_after_utc
    left = expires - datetime.now(UTC)
    status: Status = (
        "expired"
        if left.total_seconds() <= 0
        else "expiring"
        if left.days <= expiring_within_days
        else "valid"
    )
    return ClientCertificate(
        name=name,
        certificate_path=f"{MOUNT}/{name}.pem",
        key_path=f"{MOUNT}/{name}.key",
        subject=certificate.subject.rfc4514_string(),
        issuer=certificate.issuer.rfc4514_string(),
        not_after=expires,
        status=status,
        fingerprint=certificate.fingerprint(hashes.SHA256()).hex(),
    )


def size(files: dict[str, str]) -> int:
    return sum(
        len(content.encode()) for path, content in files.items() if path.startswith(DIRECTORY)
    )


def _members(archive: bytes) -> list[bytes]:
    try:
        zipped = zipfile.ZipFile(io.BytesIO(archive))
    except zipfile.BadZipFile as exc:
        raise BundleProblem(f"That is not a ZIP archive Apchi can read: {exc}") from exc

    entries = [
        info
        for info in zipped.infolist()
        if not info.is_dir()
        and not info.filename.split("/")[-1].startswith(".")
        and not info.filename.startswith("__MACOSX/")
    ]
    if not entries:
        raise BundleProblem("The ZIP archive is empty.")
    if len(entries) > _MAX_MEMBERS:
        raise BundleProblem(
            f"The ZIP archive holds {len(entries)} files. A certificate bundle holds a "
            "certificate and a key."
        )
    contents = []
    for info in entries:
        if info.file_size > _MAX_MEMBER_BYTES:
            raise BundleProblem(
                f"{info.filename!r} is {info.file_size} bytes, which is far larger than any "
                "certificate or key."
            )
        contents.append(zipped.read(info))
    return contents


def _as_certificate(data: bytes) -> x509.Certificate | None:
    for load in (x509.load_pem_x509_certificate, x509.load_der_x509_certificate):
        try:
            return load(data)
        except ValueError:
            continue
    return None


def _as_private_key(data: bytes) -> PrivateKeyTypes | None:
    """None when this member is not a key. An encrypted key is a key, with a passphrase Apchi
    was not given, so it is refused as that."""
    for load in (serialization.load_pem_private_key, serialization.load_der_private_key):
        try:
            return load(data, password=None)
        except TypeError as exc:
            raise BundleProblem(
                "The private key is encrypted. Apchi holds no passphrase for it; upload it "
                "without one."
            ) from exc
        except ValueError:
            continue
    return None


def _public_bytes(public: PublicKeyTypes) -> bytes:
    """A public key in one comparable form, whatever kind of key it is."""
    return public.public_bytes(
        serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo
    )


def read(archive: bytes) -> tuple[str, str]:
    """The certificate and its key, as PEM, from an uploaded ZIP.

    The leaf is the certificate whose public key matches the private key: a bundle often
    carries the issuing CA as well.
    """
    certificates: list[x509.Certificate] = []
    keys: list[PrivateKeyTypes] = []
    for data in _members(archive):
        if (certificate := _as_certificate(data)) is not None:
            certificates.append(certificate)
        elif (key := _as_private_key(data)) is not None:
            keys.append(key)

    if not certificates:
        raise BundleProblem("The ZIP archive holds no certificate Apchi can read.")
    if not keys:
        raise BundleProblem("The ZIP archive holds no private key Apchi can read.")
    if len(keys) > 1:
        raise BundleProblem(
            f"The ZIP archive holds {len(keys)} private keys. Apchi cannot tell which one "
            "belongs to the certificate; upload one certificate and its key."
        )

    key = keys[0]
    wanted = _public_bytes(key.public_key())
    for certificate in certificates:
        if _public_bytes(certificate.public_key()) == wanted:
            return (
                certificate.public_bytes(serialization.Encoding.PEM).decode(),
                key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                ).decode(),
            )

    raise BundleProblem(
        "The certificate and the private key in that archive are not a pair. A certificate "
        "presented with the wrong key is a connection that fails at handshake."
    )
