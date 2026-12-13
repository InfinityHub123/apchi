"""`python -m app.validate <folder>...`: each client folder's configuration on a throwaway
Trino, run by the merge request's pipeline from a checkout of the repository (ADR-0012).

It prints what is wrong and exits 1, so the pipeline fails and the merge request does not merge.
The probe runs in the job's own namespace, which must reach the clients' databases.
"""

import asyncio
import re
import sys
import uuid
from pathlib import Path
from typing import Final

import httpx

from app import values
from app.adapters.kubernetes import RealKubernetes
from app.config import ValidationSettings
from app.pipeline.validation import ValidationFailed, validate
from app.trust import verification

#: Every Vault Plugin placeholder: the secret's full path in Vault, and its version.
_PLACEHOLDER: Final = re.compile(r"<path:([^#>]+)#value#(\d+)>")
#: Where a pod finds its own namespace.
_NAMESPACE: Final = Path("/var/run/secrets/kubernetes.io/serviceaccount/namespace")


async def _resolved(files: dict[str, str], settings: ValidationSettings) -> dict[str, str]:
    """The files with every placeholder replaced by its value, as the Vault Plugin would."""
    found = {m for content in files.values() for m in _PLACEHOLDER.findall(content)}
    if not found:
        return files
    if not settings.vault_addr:
        raise RuntimeError("VAULT_ADDR is required to resolve the secrets")
    secrets: dict[str, str] = {}
    async with httpx.AsyncClient(
        base_url=settings.vault_addr.rstrip("/"), verify=verification(settings.ca_file), timeout=30
    ) as vault:
        vault.headers["X-Vault-Token"] = await _token(vault, settings)
        for path, version in found:
            response = await vault.get(f"/v1/{path}", params={"version": version})
            response.raise_for_status()
            secrets[f"<path:{path}#value#{version}>"] = str(
                response.json()["data"]["data"]["value"]
            )
    return {
        name: _PLACEHOLDER.sub(lambda m: secrets[m.group(0)], content)
        for name, content in files.items()
    }


async def _token(vault: httpx.AsyncClient, settings: ValidationSettings) -> str:
    if settings.vault_token:
        return settings.vault_token
    if not (settings.vault_id_token and settings.vault_role):
        raise RuntimeError(
            "Vault needs VAULT_TOKEN, or VAULT_ID_TOKEN and APCHI_VALIDATION_VAULT_ROLE"
        )
    response = await vault.post(
        f"/v1/auth/{settings.vault_jwt_path}/login",
        json={"role": settings.vault_role, "jwt": settings.vault_id_token},
    )
    response.raise_for_status()
    return str(response.json()["auth"]["client_token"])


async def _one(folder: str, settings: ValidationSettings, kubernetes: RealKubernetes) -> bool:
    doc = values.load(Path(folder, values.PATH).read_text())
    image = values.image(doc)
    if image is None:
        print(f"{folder}: trino.image.tag (or digest) must be pinned to validate what will run")
        return False
    files = await _resolved(values.to_files(doc), settings)
    name = f"apchi-probe-{uuid.uuid4().hex[:12]}"
    try:
        warnings = await validate(
            files, image, values.pull_secrets(doc), kubernetes, settings, name
        )
    except ValidationFailed as failed:
        for failure in failed.failures:
            print(f"{folder}: {failure}")
        return False
    for warning in warnings:
        print(f"{folder}: warning: {warning}")
    print(f"{folder}: valid on {image}")
    return True


async def main(folders: list[str]) -> int:
    settings = ValidationSettings()
    namespace = settings.namespace or (
        _NAMESPACE.read_text().strip() if _NAMESPACE.exists() else "default"
    )
    kubernetes = RealKubernetes(namespace)
    results = [await _one(folder, settings, kubernetes) for folder in folders]
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main(sys.argv[1:])))
