"""Validation: the merge request's files on a throwaway coordinator, before anything merges.

The probe runs the cluster's own image, with every file where delivery puts it and every secret
resolved from Vault. A file Trino refuses stops it starting, and its log says why. Then every
catalog is created on it and asked to connect, so a wrong password or host fails here.
"""

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import PurePosixPath
from typing import Any, Final

from app import properties
from app.adapters.kubernetes import CREDENTIAL_FILE_MODE, TRINO_GROUP, KubernetesAdapter
from app.adapters.trino import Trino
from app.config import (
    CA_BUNDLE_PATH,
    TRUSTSTORE_DIR,
    TRUSTSTORE_PATH,
    MountedFile,
    Settings,
)
from app.sections import Failure, catalogs, certificate_mapping, permissions, resource_groups

logger = logging.getLogger(__name__)

LABELS: Final = {"app.kubernetes.io/managed-by": "apchi", "apchi/role": "validation"}
SELECTOR: Final = "apchi/role=validation"
TRINO: Final = "/etc/trino"

#: The probe's own wiring, over whatever the Admin's properties say.
_CONFIG: Final = {
    "coordinator": "true",
    "node-scheduler.include-coordinator": "true",
    "http-server.http.port": "8080",
    "discovery.uri": "http://localhost:8080",
    "catalog.management": "dynamic",
}
#: The official chart's coordinator container, whose image the probe runs.
_CONTAINER: Final = "trino-coordinator"
_NODE: Final = {"node.environment": "apchi_probe", "node.data-dir": "/data/trino"}
#: How much of a failed probe's log to read. A bootstrap failure prints its cause, then every
#: property Trino knows: on 483 the cause sat 3,000 lines from the end.
_LOG_LINES: Final = 10_000
#: Trino's numbered configuration errors: "1) Configuration property 'x' was not used."
_NUMBERED = re.compile(r"^\d+\) ")
#: What delivery reads from the repository. Anything else there, a README, is not Trino's.
TRINOS: Final = (
    "catalogs/",
    "server/",
    "access-control/",
    "resource-groups/",
    "certificate-mapping/",
    "certificates/",
    "raw/",
)
_REFERENCED = re.compile(rf"{TRINO}/(?:certificates|raw)/[A-Za-z0-9._-]+")


class ValidationFailed(Exception):
    def __init__(self, failures: Sequence[Failure]) -> None:
        self.failures = list(failures)
        super().__init__("; ".join(map(str, self.failures)))


def where(path: str) -> str:
    """Where delivery puts a file on the nodes: `/etc/trino/<path>`, with `server/` dropped."""
    return f"{TRINO}/{path.removeprefix('server/')}"


def layout(files: dict[str, str]) -> dict[str, str]:
    """Every file the probe holds, by where Trino reads it, and the properties telling Trino to
    read them: a file Trino was not told to read is a file it never rejects."""
    config = {
        **properties.parse(files.get("server/config.properties", "")),
        **properties.parse(files.get("server/worker.properties", "")),
        **properties.parse(files.get("server/coordinator.properties", "")),
        **_CONFIG,
    }
    node = {**properties.parse(files.get("server/node.properties", "")), **_NODE}
    placed: dict[str, str] = {}
    for path, content in files.items():
        if path.startswith(catalogs.DIRECTORY) or path in (
            "server/config.properties",
            "server/coordinator.properties",
            "server/worker.properties",
            "server/node.properties",
        ):
            continue
        placed[where(path)] = content
    if permissions.PATH in files:
        placed[f"{TRINO}/access-control.properties"] = properties.render(
            {
                "access-control.name": "file",
                "security.config-file": where(permissions.PATH),
                "security.refresh-period": "1s",
            }
        )
    if resource_groups.PATH in files:
        placed[f"{TRINO}/resource-groups.properties"] = properties.render(
            {
                "resource-groups.configuration-manager": "file",
                "resource-groups.config-file": where(resource_groups.PATH),
            }
        )
    if certificate_mapping.PATH in files:
        # The probe has no TLS; every authenticator parses the file the same way.
        config["http-server.authentication.insecure.user-mapping.file"] = where(
            certificate_mapping.PATH
        )
    if "server/event-listener.properties" in files:
        config["event-listener.config-files"] = where("server/event-listener.properties")
    placed[f"{TRINO}/config.properties"] = properties.render(config)
    placed[f"{TRINO}/node.properties"] = properties.render(node)
    return placed


def missing(files: dict[str, str]) -> list[Failure]:
    """Certificates and Raw Files a file names that the configuration does not have."""
    present = {where(path) for path in files}
    return [
        Failure(file=path, reason=f"names {reference}, which is not in the configuration")
        for path, content in sorted(files.items())
        for reference in sorted(set(_REFERENCED.findall(content)) - present)
    ]


def _mounted(name: str, source: MountedFile, filename: str) -> dict[str, Any]:
    items = [{"key": source.key, "path": filename}]
    if source.secret is not None:
        return {"name": name, "secret": {"secretName": source.secret, "items": items}}
    return {"name": name, "configMap": {"name": source.config_map, "items": items}}


def manifest(
    name: str, spec: dict[str, Any], files: dict[str, str], settings: Settings
) -> dict[str, Any]:
    """A coordinator and nothing else, with the cluster's image and pull secrets.

    Every file is a key of one Secret, mounted by subPath: the pod is new every time, so a
    mount that never updates never needs to. The image's example catalogs are hidden, so a
    catalog named `memory` does not already exist.
    """
    image = next(c["image"] for c in spec["containers"] if c["name"] == _CONTAINER)
    mounts: list[dict[str, Any]] = [{"name": "no-catalogs", "mountPath": f"{TRINO}/catalog"}]
    mounts += [
        {"name": "files", "mountPath": path, "subPath": f"f{i}", "readOnly": True}
        for i, path in enumerate(sorted(files))
    ]
    volumes: list[dict[str, Any]] = [
        {"name": "no-catalogs", "emptyDir": {}},
        {"name": "files", "secret": {"secretName": name, "defaultMode": CREDENTIAL_FILE_MODE}},
    ]
    container: dict[str, Any] = {
        "name": "trino",
        "image": image,
        # What the "restricted" Pod Security level demands of every container.
        "securityContext": {
            "allowPrivilegeEscalation": False,
            "capabilities": {"drop": ["ALL"]},
            "runAsNonRoot": True,
            "seccompProfile": {"type": "RuntimeDefault"},
            **({} if settings.restricted_pod_security else {"runAsUser": TRINO_GROUP}),
        },
        "ports": [{"containerPort": 8080}],
        "volumeMounts": mounts,
        "env": [],
    }
    if settings.validation_resources:
        container["resources"] = settings.validation_resources
    if settings.restricted_pod_security:
        # The platform assigns the uid, and the image's data directory is uid 1000's.
        mounts.append({"name": "data", "mountPath": "/data/trino"})
        volumes.append({"name": "data", "emptyDir": {}})
    if (bundle := settings.validation_ca_bundle) is not None:
        filename = PurePosixPath(CA_BUNDLE_PATH).name
        volumes.append(_mounted("ca-bundle", bundle, filename))
        mounts.append({"name": "ca-bundle", "mountPath": CA_BUNDLE_PATH, "subPath": filename})
    if (store := settings.validation_java_truststore) is not None:
        volumes.append(_mounted("truststore", store, PurePosixPath(TRUSTSTORE_PATH).name))
        mounts.append({"name": "truststore", "mountPath": TRUSTSTORE_DIR})
        options = f"-Djavax.net.ssl.trustStore={TRUSTSTORE_PATH}"
        if store.password_secret is not None:
            container["env"].append(
                {
                    "name": "TRUSTSTORE_PASSWORD",
                    "valueFrom": {
                        "secretKeyRef": {"name": store.password_secret, "key": store.password_key}
                    },
                }
            )
            options += " -Djavax.net.ssl.trustStorePassword=$(TRUSTSTORE_PASSWORD)"
        container["env"].append({"name": "JDK_JAVA_OPTIONS", "value": options})
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "labels": {**LABELS, "apchi/probe": name}},
        "spec": {
            "restartPolicy": "Never",
            # Stops itself if Apchi dies mid-validation and never cleans up.
            "activeDeadlineSeconds": int(settings.validation_timeout_seconds) + 60,
            **(
                {}
                if settings.restricted_pod_security
                else {"securityContext": {"fsGroup": TRINO_GROUP}}
            ),
            **(
                {"imagePullSecrets": spec["imagePullSecrets"]}
                if spec.get("imagePullSecrets")
                else {}
            ),
            "containers": [container],
            "volumes": volumes,
        },
    }


def _why(logs: str) -> str:
    """The lines of a failed probe's log that say what went wrong, each once."""
    lines = [
        line.strip()
        for line in logs.splitlines()
        if (
            "ERROR" in line
            or "Caused by" in line
            or "Configuration is invalid" in line
            or _NUMBERED.match(line.strip())
        )
        and not line.strip().startswith("http")
    ]
    return " / ".join(list(dict.fromkeys(lines))[-3:])


def _blame(logs: str, files: dict[str, str]) -> str | None:
    """The file Trino names in its refusal, when it names exactly one."""
    named = [path for path in files if where(path) in logs]
    return named[0] if len(named) == 1 else None


@asynccontextmanager
async def probe(
    kubernetes: KubernetesAdapter, settings: Settings, name: str, files: dict[str, str]
) -> AsyncIterator[Trino]:
    """A serving probe, deleted however the block exits."""
    spec = await kubernetes.pod_spec(f"{settings.clusters[0]}-coordinator")
    placed = layout(files)
    keyed = {f"f{i}": placed[path] for i, path in enumerate(sorted(placed))}
    await kubernetes.create_secret(name, keyed, {**LABELS, "apchi/probe": name})
    await kubernetes.create_pod(manifest(name, spec, placed, settings))
    try:
        deadline = time.monotonic() + settings.validation_timeout_seconds
        while True:
            state = await kubernetes.pod_state(name)
            if state.problem is not None:
                logs = await kubernetes.pod_logs(name, _LOG_LINES)
                reason = (
                    f"The validation coordinator could not start: {state.problem}. {_why(logs)}"
                )
                raise ValidationFailed([Failure(file=_blame(logs, files), reason=reason.strip())])
            if state.host is not None:
                trino = Trino(f"http://{state.host}:{state.port}")
                if await trino.is_starting() is False:
                    yield trino
                    return
            if time.monotonic() >= deadline:
                raise ValidationFailed(
                    [
                        Failure(
                            reason=f"The validation coordinator was not serving within "
                            f"{settings.validation_timeout_seconds:.0f}s ({state.phase})."
                        )
                    ]
                )
            await asyncio.sleep(2)
    finally:
        await kubernetes.delete(f"apchi/probe={name}")


async def validate(
    files: dict[str, str], kubernetes: KubernetesAdapter, settings: Settings, name: str
) -> list[Failure]:
    """Raises ValidationFailed if the files should not be applied. Returns the catalogs the
    probe could not reach, unless settings make those failures: the probe's network may not
    be the cluster's."""
    files = {path: content for path, content in files.items() if path.startswith(TRINOS)}
    if failures := missing(files):
        raise ValidationFailed(failures)
    if not files:
        return []
    found = catalogs.read(files)
    warnings: list[Failure] = []
    async with probe(kubernetes, settings, name, files) as trino:
        from trino.exceptions import TrinoQueryError

        for catalog in found.values():
            try:
                await trino.create_catalog(catalog.name, catalog.connector, catalog.properties)
            except (TrinoQueryError, ValueError) as error:
                reason = getattr(error, "message", str(error))
                failures.append(Failure(file=catalogs.path_of(catalog.name), reason=reason))
        if not failures:
            for catalog in found.values():
                try:
                    await trino.reach(catalog.name)
                except TrinoQueryError as error:
                    warnings.append(
                        Failure(
                            file=catalogs.path_of(catalog.name),
                            reason=f"The probe could not reach it: {error.message}",
                        )
                    )
    if settings.catalog_connectivity_blocks_apply:
        failures += warnings
        warnings = []
    if failures:
        raise ValidationFailed(failures)
    logger.info("validation passed", extra={"files": len(files), "warnings": len(warnings)})
    return warnings
