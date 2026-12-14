"""`python -m app.validate <folder>...`: each client folder's configuration on a throwaway
Trino, run by the merge request's pipeline from a checkout of the repository (ADR-0012). The
configuration is the client's values files layered as Argo CD layers them, so the probe runs
what the clusters will.

It prints what is wrong and exits 1, so the pipeline fails and the merge request does not merge.
The probe runs in the job's own namespace, which must reach the clients' databases.
"""

import asyncio
import json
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
#: A name in a values file's path: `{folder}`, or a key of the parameters file.
_NAME: Final = re.compile(r"\{([^{}]+)\}")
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


def _flat(found: object, prefix: str = "") -> dict[str, str]:
    """Nested keys joined with dots, as Argo CD's Git files generator names them."""
    if isinstance(found, dict):
        return {
            k: v for key, item in found.items() for k, v in _flat(item, f"{prefix}{key}.").items()
        }
    return {prefix.removesuffix("."): str(found)}


def _layers(folder: str, settings: ValidationSettings) -> list[Path]:
    names = {"folder": folder}
    if settings.parameters_file:
        found = json.loads(Path(folder, settings.parameters_file).read_text())
        names |= _flat(found)

    def name(match: re.Match[str]) -> str:
        if match.group(1) not in names:
            raise LookupError(f"{match.group(1)} is not a key of {settings.parameters_file}")
        return names[match.group(1)]

    return [Path(_NAME.sub(name, path)) for path in settings.values_files.split()]


async def _one(folder: str, settings: ValidationSettings, kubernetes: RealKubernetes) -> bool:
    try:
        layers = _layers(folder, settings)
        doc = values.merged(values.load(layer.read_text()) for layer in layers)
    except (OSError, LookupError, json.JSONDecodeError) as unreadable:
        print(f"{folder}: {unreadable}")
        return False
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
