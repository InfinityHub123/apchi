"""The configuration as values for the official Trino chart, which Argo CD delivers (ADR-0012).

Rendered from what Git holds, so no secret value passes through here: a secret is either a
Vault Plugin placeholder inside a Secret, or `${ENV:...}` naming a variable such a Secret
supplies. Every name that differs by cluster is filled in by Helm from the release, so one file
serves every cluster's Application.

Each cluster's sync:
1. takes a lock all clusters share, so they change one at a time;
2. applies the chart, whose checksums restart the pods when a file they read at start changed --
   the coordinator first leaving the Gateway's routing and waiting for its queries, the workers
   through the chart's graceful shutdown;
3. after the sync, applies catalogs by SQL, verifies the cluster, and releases the lock.
"""

import hashlib
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, Final

import yaml

from app.config import Settings
from app.secrets import is_reference, replace, secrets_in
from app.sections.admin import AdminValues
from app.sections.catalogs.generator import render_secret
from app.sections.certificate_mapping.generator import FILE_KEY as MAPPING_FILE
from app.sections.certificate_mapping.generator import MOUNT_PATH as MAPPING_PATH
from app.sections.client_certificates.generator import MOUNT_DIR as CERTIFICATES_DIR
from app.sections.client_certificates.generator import render as render_certificates
from app.sections.permissions.generator import RULES_KEY
from app.sections.raw_files import RAW_DIR
from app.sections.registry import REGISTERED
from app.sections.resource_groups.generator import RULES_PATH as GROUPS_PATH

#: Where Apchi's values file sits in the repository.
VALUES_PATH: Final = "delivery/values.yaml"

_SCRIPTS = Path(__file__).parent
_RELEASE = "{{ .Release.Name }}"
_ENV_SECRET = f"{_RELEASE}-apchi-env"
_CATALOGS_SECRET = f"{_RELEASE}-apchi-catalogs"
_CERTIFICATES_SECRET = f"{_RELEASE}-apchi-certificates"
_RAW_SECRET = f"{_RELEASE}-apchi-raw-files"
_ROLLOUT = f"{_RELEASE}-apchi-rollout"
_CATALOGS_MOUNT = "/etc/apchi/catalogs"
_GATEWAY_MOUNT = "/etc/apchi-gateway"


def _script(name: str, settings: Settings) -> str:
    text = (_SCRIPTS / f"{name}.sh").read_text()
    for placeholder, value in {
        "@TRINO_USER@": settings.trino_user,
        "@GATEWAY_URL@": settings.gateway_url or "",
        "@ROUTING_GROUP@": settings.gateway_routing_group,
        "@VERIFICATION_CATALOG@": settings.verification_catalog,
    }.items():
        text = text.replace(placeholder, value)
    return text


def _env_name(path: str, version: int) -> str:
    """A variable per secret and version, so a rotated value changes the file that names it,
    and the chart's checksum restarts the pods onto it."""
    return f"APCHI_SECRET_{hashlib.sha256(path.encode()).hexdigest()[:12].upper()}_V{version}"


def _tokens(
    stored: dict[str, Any], placeholder: Callable[[str, int], str]
) -> tuple[dict[str, Any], dict[str, str]]:
    """`stored` with each secret reference swapped for what stands in for it when rendered,
    and the variables the env Secret must carry."""
    tokens: dict[str, str] = {}
    env: dict[str, str] = {}
    for path, reference in secrets_in(stored).items():
        if not is_reference(reference):
            continue
        filled = placeholder(reference["vault"], reference["version"])
        # The Admin's properties land in ConfigMaps the chart renders, so they name a variable.
        if path.startswith("admin/server_configuration/"):
            name = _env_name(path, reference["version"])
            env[name] = filled
            tokens[path] = f"${{ENV:{name}}}"
        else:
            tokens[path] = filled
    return replace(stored, tokens), env


def _secret(name: str, data: dict[str, str], wave: int = 0) -> dict[str, Any]:
    return {
        "apiVersion": "v1",
        "kind": "Secret",
        "metadata": {"name": name, "annotations": {"argocd.argoproj.io/sync-wave": str(wave)}},
        "type": "Opaque",
        "stringData": data,
    }


def _job(
    name: str, phase: str, wave: int, settings: Settings, secrets: dict[str, str] | None = None
) -> dict[str, Any]:
    """A Job running one of the scripts here, with each Secret in `secrets` mounted at its path."""
    secrets = secrets or {}
    volumes = [{"name": f"s{i}", "secret": {"secretName": name}} for i, name in enumerate(secrets)]
    mounts = [{"name": f"s{i}", "mountPath": path} for i, path in enumerate(secrets.values())]
    return {
        "apiVersion": "batch/v1",
        "kind": "Job",
        "metadata": {
            "name": f"{_RELEASE}-apchi-{name}",
            "annotations": {
                "argocd.argoproj.io/hook": phase,
                "argocd.argoproj.io/sync-wave": str(wave),
                "argocd.argoproj.io/hook-delete-policy": "BeforeHookCreation",
            },
        },
        "spec": {
            "backoffLimit": 0,
            "template": {
                "spec": {
                    "restartPolicy": "Never",
                    "serviceAccountName": _ROLLOUT,
                    "securityContext": {"runAsNonRoot": True, "runAsUser": 1000},
                    "containers": [
                        {
                            "name": name,
                            "image": settings.job_image,
                            "command": ["bash", "-c", _script(name, settings)],
                            "volumeMounts": mounts,
                            "securityContext": {
                                "allowPrivilegeEscalation": False,
                                "capabilities": {"drop": ["ALL"]},
                                "seccompProfile": {"type": "RuntimeDefault"},
                            },
                        }
                    ],
                    "volumes": volumes,
                }
            },
        },
    }


def _rbac() -> list[dict[str, Any]]:
    """What the Jobs may do: their lock and record ConfigMaps, and read the Deployments."""
    wave = {"argocd.argoproj.io/sync-wave": "-2"}
    return [
        {
            "apiVersion": "v1",
            "kind": "ServiceAccount",
            "metadata": {"name": _ROLLOUT, "annotations": wave},
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "Role",
            "metadata": {"name": _ROLLOUT, "annotations": wave},
            "rules": [
                {
                    "apiGroups": [""],
                    "resources": ["configmaps"],
                    "verbs": ["get", "create", "patch", "delete"],
                },
                {"apiGroups": ["apps"], "resources": ["deployments"], "verbs": ["get"]},
            ],
        },
        {
            "apiVersion": "rbac.authorization.k8s.io/v1",
            "kind": "RoleBinding",
            "metadata": {"name": _ROLLOUT, "annotations": wave},
            "roleRef": {"apiGroup": "rbac.authorization.k8s.io", "kind": "Role", "name": _ROLLOUT},
            "subjects": [{"kind": "ServiceAccount", "name": _ROLLOUT}],
        },
    ]


def _lines(values: dict[str, str]) -> list[str]:
    return [f"{key}={value}" for key, value in sorted(values.items())]


def render(
    stored: dict[str, dict[str, Any]], settings: Settings, placeholder: Callable[[str, int], str]
) -> dict[str, Any]:
    """The chart values for the configuration `stored` describes, as Git holds it."""
    filled, env = _tokens(stored, placeholder)
    admin = AdminValues.model_validate(filled["admin"])
    sections = {section.name: filled.get(section.name) or {} for section in REGISTERED}
    rendered = {
        section.name: section.render_files(sections[section.name], settings, admin)
        for section in REGISTERED
    }
    configuration = admin.server_configuration

    config = {**configuration.config_properties, "catalog.management": "dynamic"}
    coordinator = {**configuration.coordinator_config_properties, "catalog.store": "file"}
    if settings.gateway_url:
        config["http-server.process-forwarded"] = "true"
    if settings.certificate_authentication:
        coordinator["http-server.authentication.certificate.user-mapping.file"] = MAPPING_PATH

    coordinator_files: dict[str, str] = {
        # Trino reads the store's directory from a file of its own.
        "catalog-store.properties": f"catalog.config-dir={settings.catalog_store_dir}\n",
        "apchi-drain.sh": _script("drain", settings),
        "apchi-rejoin.sh": _script("rejoin", settings),
    }
    if settings.certificate_authentication:
        coordinator_files[MAPPING_FILE] = rendered["certificate_mapping"][MAPPING_PATH]

    coordinator_mounts: list[dict[str, Any]] = [
        {"name": "apchi-catalogs", "secretName": _CATALOGS_SECRET, "path": _CATALOGS_MOUNT}
    ]
    if settings.gateway_authorization_secret:
        coordinator_mounts.append(
            {
                "name": "apchi-gateway",
                "secretName": settings.gateway_authorization_secret,
                "path": _GATEWAY_MOUNT,
            }
        )
    mounts: list[dict[str, Any]] = [
        {"name": "apchi-certificates", "secretName": _CERTIFICATES_SECRET, "path": CERTIFICATES_DIR}
    ]
    if admin.raw_files:
        mounts.append({"name": "apchi-raw-files", "secretName": _RAW_SECRET, "path": RAW_DIR})

    values: dict[str, Any] = {
        # Catalogs are dynamic and come from the catalogs Job, never from the chart's own.
        "catalogs": {"tpch": None, "tpcds": None},
        "accessControl": {
            "type": "configmap",
            "refreshPeriod": settings.trino_security_refresh_period,
            "configFile": RULES_KEY,
            "rules": {RULES_KEY: next(iter(rendered["permissions"].values()))},
        },
        "additionalConfigProperties": _lines(config),
        "server": {
            "coordinatorExtraConfig": "\n".join(_lines(coordinator)),
            "workerExtraConfig": "\n".join(_lines(configuration.worker_config_properties)),
        },
        "additionalNodeProperties": _lines(configuration.node_properties),
        "additionalLogProperties": _lines(configuration.log_properties),
        "eventListenerProperties": _lines(configuration.event_listener_properties),
        "envFrom": [{"secretRef": {"name": _ENV_SECRET}}],
        "secretMounts": mounts,
        "coordinator": {
            "additionalConfigFiles": coordinator_files,
            "secretMounts": coordinator_mounts,
            "additionalVolumes": [{"name": "apchi-catalog-store", "emptyDir": {}}],
            "additionalVolumeMounts": [
                {"name": "apchi-catalog-store", "mountPath": settings.catalog_store_dir}
            ],
            # One coordinator at a time, which leaves routing and waits for its queries.
            "deployment": {
                "strategy": {"type": "Recreate"},
                "progressDeadlineSeconds": settings.drain_timeout_seconds + 600,
            },
            "terminationGracePeriodSeconds": settings.drain_timeout_seconds,
            "lifecycle": {
                "preStop": {"exec": {"command": ["bash", "/etc/trino/apchi-drain.sh"]}},
                "postStart": {"exec": {"command": ["bash", "/etc/trino/apchi-rejoin.sh"]}},
            },
        },
        # Workers finish their tasks before they stop. The chart requires the grace period to be
        # at least twice its shutdown period.
        "worker": {
            "gracefulShutdown": {"enabled": True, "gracePeriodSeconds": 120},
            "terminationGracePeriodSeconds": settings.drain_timeout_seconds,
        },
        "initContainers": {
            "coordinator": [
                {
                    "name": "apchi-catalogs",
                    "image": settings.job_image,
                    # The store is an emptyDir, so a restart starts it from the catalogs Secret.
                    "command": ["sh", "-c", f"cp {_CATALOGS_MOUNT}/*.properties /store/ || true"],
                    "securityContext": {
                        "runAsNonRoot": True,
                        "runAsUser": 1000,
                        "allowPrivilegeEscalation": False,
                        "capabilities": {"drop": ["ALL"]},
                        "seccompProfile": {"type": "RuntimeDefault"},
                    },
                    "volumeMounts": [
                        {"name": "apchi-catalogs", "mountPath": _CATALOGS_MOUNT},
                        {"name": "apchi-catalog-store", "mountPath": "/store"},
                    ],
                }
            ]
        },
    }
    if GROUPS_PATH in rendered["resource_groups"]:
        values["resourceGroups"] = {
            "type": "configmap",
            "resourceGroupsConfig": rendered["resource_groups"][GROUPS_PATH],
        }

    gateway = (
        {settings.gateway_authorization_secret: _GATEWAY_MOUNT}
        if settings.gateway_authorization_secret
        else {}
    )
    jobs = [
        _job("lock", "Sync", -1, settings),
        _job("catalogs", "PostSync", 0, settings, {_CATALOGS_SECRET: "/catalogs"}),
        _job("verify", "PostSync", 1, settings, gateway),
        _job("unlock", "PostSync", 2, settings),
    ]
    values["extraManifests"] = [
        *_rbac(),
        _secret(_ENV_SECRET, env),
        _secret(_CATALOGS_SECRET, render_secret(sections)),
        _secret(
            _CERTIFICATES_SECRET,
            {
                Path(path).name: content
                for path, content in render_certificates(sections["client_certificates"]).items()
            },
        ),
        *([_secret(_RAW_SECRET, dict(admin.raw_files))] if admin.raw_files else []),
        *jobs,
    ]
    return values


def dump(values: dict[str, Any]) -> str:
    """YAML Helm reads back exactly, with each embedded file kept readable in a diff."""
    return yaml.safe_dump(json.loads(json.dumps(values)), sort_keys=False, width=100)
