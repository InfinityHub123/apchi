"""What Apchi trusts when it makes an outbound TLS connection.

**A configured CA is added to the public trust store, not substituted for it.** A CA *path*
handed to the Trino client's `requests` session trusts exactly that one CA -- measured at 1,
against 147 for a default context with the same CA loaded into it. So the bundle is built here
once, and every client is handed the result: the Git provider, Vault, the OIDC provider and the
validation probe all trust the same thing.

Read once, at startup: a rotated CA takes effect when the pod restarts. The bundle is written
to a temporary file, so Apchi needs a writable temporary directory.
"""

import atexit
import ssl
from contextlib import suppress
from functools import cache
from pathlib import Path
from tempfile import mkstemp

import certifi


def _remove(path: str) -> None:
    with suppress(FileNotFoundError):
        Path(path).unlink()


@cache
def bundled_ca(ca_file: str | None) -> str | None:
    """The public trust store and `ca_file` in one file, or None to keep each client's
    default."""
    if ca_file is None:
        return None
    if not Path(ca_file).exists():
        raise RuntimeError(
            f"Apchi cannot start: {ca_file} does not exist. It comes from ca_file -- under "
            "Helm, caBundle naming a key its Secret or ConfigMap does not hold."
        )
    handle, path = mkstemp(prefix="apchi-ca-", suffix=".pem")
    atexit.register(_remove, path)
    with open(handle, "wb") as bundle:
        bundle.write(Path(certifi.where()).read_bytes())
        bundle.write(b"\n")
        bundle.write(Path(ca_file).read_bytes())
    Path(path).chmod(0o644)
    return path


def verification(ca_file: str | None) -> ssl.SSLContext | bool:
    """What httpx verifies a destination with, or True for its own default trust store."""
    bundle = bundled_ca(ca_file)
    if bundle is None:
        return True
    return ssl.create_default_context(cafile=bundle)
