"""A client's values file, as Apchi reads and writes it (ADR-0012).

Each client has one values file for the official Trino chart and the delivery package's
templates, which the platform's automation writes first and admins edit by hand. It may be the
only one, or the last of several Helm layers. Apchi writes only the keys below, and keeps every
other byte: comments, order, and whatever anybody else wrote.

Inside Apchi the configuration is Trino's own files, by path. This module is the one place that
knows where each lives in the values:

| File | Key |
|---|---|
| `catalogs/<name>.properties` | `apchi.catalogs.<name>` |
| `certificates/<name>.pem`, `.key` | `trino.apchi.certificates.<name>` |
| `access-control/rules.json` | `trino.accessControl.rules` |
| `resource-groups/resource-groups.json` | `trino.resourceGroups.resourceGroupsConfig` |
| `certificate-mapping/user-mapping.json` | `trino.coordinator.additionalConfigFiles` |

Trino's server configuration and Raw Files are an Admin's, edited in Git. Apchi reads them, so
the validation probe runs them, and never writes them:

| File | Key |
|---|---|
| `server/config.properties` | `trino.additionalConfigProperties` |
| `server/coordinator.properties` | `trino.server.coordinatorExtraConfig` |
| `server/worker.properties` | `trino.server.workerExtraConfig` |
| `server/node.properties`, `log.properties` | `trino.additionalNodeProperties`, `...Log...` |
| `server/event-listener.properties` | `trino.eventListenerProperties` |
| `raw/<name>` | `trino.apchi.rawFiles.<name>` |

The chart renders server files into ConfigMaps, so a secret there is `${ENV:<name>}`, with its
Vault placeholder at `trino.apchi.env.<name>`.

What Trino mounts from Apchi's Secrets is under `trino.apchi`, where the chart's own pod
annotations can hash it: the official chart restarts Trino when its ConfigMaps change, and the
platform's values add those Secrets to that.
"""

import copy
import io
from collections.abc import Iterable
from typing import Any, Final

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.scalarstring import LiteralScalarString

from app import properties

#: Where each commit's change id is: delivery reports which change a cluster took by it, since
#: the chart cannot know the commit it is rendered from.
CHANGE: Final = ("apchi", "change")

#: Where each server file is in the values.
_SERVER: Final[dict[str, tuple[str, ...]]] = {
    "server/config.properties": ("additionalConfigProperties",),
    "server/coordinator.properties": ("server", "coordinatorExtraConfig"),
    "server/worker.properties": ("server", "workerExtraConfig"),
    "server/node.properties": ("additionalNodeProperties",),
    "server/log.properties": ("additionalLogProperties",),
    "server/event-listener.properties": ("eventListenerProperties",),
}
#: Server properties the platform's delivery sets for its own wiring, which the probe sets for
#: its own.
OWNED: Final = frozenset(
    {
        "coordinator",
        "discovery.uri",
        "http-server.http.port",
        "http-server.https.enabled",
        "http-server.https.port",
        "http-server.https.keystore.path",
        "http-server.process-forwarded",
        "internal-communication.shared-secret",
        "query.max-memory",
        "query.max-memory-per-node",
        "memory.heap-headroom-per-node",
        "shutdown.grace-period",
        "node.environment",
        "node.data-dir",
        "node.id",
        "plugin.dir",
        "access-control.config-files",
        "event-listener.config-files",
        "catalog.management",
        "catalog.store",
        "catalog.config-dir",
        "management.user",
        "node-scheduler.include-coordinator",
        "jmx.rmiregistry.port",
        "jmx.rmiserver.port",
        "access-control.name",
        "security.config-file",
        "security.refresh-period",
        "exchange-manager.name",
        "exchange.base-directories",
    }
)
_DOCUMENTS: Final[dict[str, tuple[str, ...]]] = {
    "access-control/rules.json": ("accessControl", "rules", "rules.json"),
    "resource-groups/resource-groups.json": ("resourceGroups", "resourceGroupsConfig"),
    "certificate-mapping/user-mapping.json": (
        "coordinator",
        "additionalConfigFiles",
        "user-mapping.json",
    ),
}
#: What the chart needs beside a document to use it; kept as written where already set.
_ALONGSIDE: Final[dict[str, dict[str, str]]] = {
    "access-control/rules.json": {
        "type": "configmap",
        "configFile": "rules.json",
        "refreshPeriod": "30s",
    },
    "resource-groups/resource-groups.json": {"type": "configmap"},
}


def _yaml() -> YAML:
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 4096
    yaml.indent(mapping=2, sequence=4, offset=2)
    return yaml


def load(text: str) -> CommentedMap:
    found = _yaml().load(text) if text.strip() else None
    return found if isinstance(found, CommentedMap) else CommentedMap()


def dump(doc: CommentedMap) -> str:
    out = io.StringIO()
    _yaml().dump(doc, out)
    return out.getvalue()


def merged(docs: Iterable[CommentedMap]) -> CommentedMap:
    """Values files layered as Helm layers them: a later file wins, maps merge key by key, and
    null removes a key."""
    result = CommentedMap()
    for doc in docs:
        _merge(result, doc)
    return result


def _merge(into: CommentedMap, over: dict[str, Any]) -> None:
    for key, value in over.items():
        if value is None:
            into.pop(key, None)
        elif isinstance(value, dict) and isinstance(into.get(key), dict):
            _merge(into[key], value)
        else:
            into[key] = copy.deepcopy(value)


def _get(node: Any, keys: tuple[str, ...]) -> Any:
    for key in keys:
        if not isinstance(node, dict) or key not in node:
            return None
        node = node[key]
    return node


def _set(node: CommentedMap, keys: tuple[str, ...], value: Any) -> None:
    for key in keys[:-1]:
        if not isinstance(node.get(key), dict):
            node[key] = CommentedMap()
        node = node[key]
    node[keys[-1]] = value


def _pop(node: CommentedMap, keys: tuple[str, ...]) -> None:
    """Remove a key, and each map above it that is left empty."""
    parents = [node]
    for key in keys[:-1]:
        node = node.get(key) if isinstance(node, dict) else None
        if not isinstance(node, dict):
            return
        parents.append(node)
    parents[-1].pop(keys[-1], None)
    for parent, key in zip(reversed(parents[:-1]), reversed(keys[:-1]), strict=True):
        if parent.get(key) == {}:
            parent.pop(key)


def _lines(value: Any) -> list[str]:
    if isinstance(value, list):
        return [str(line) for line in value]
    if isinstance(value, str):
        return value.splitlines()
    return []


def _block(text: str) -> str | LiteralScalarString:
    """A multi-line string as a `|` block, so it reads as the file it is."""
    return LiteralScalarString(text) if "\n" in text.rstrip("\n") else text


def to_files(doc: CommentedMap) -> dict[str, str]:
    """The configuration in the values, as Trino's files by path."""
    trino = doc.get("trino") or {}
    apchi = doc.get("apchi") or {}
    mounted = trino.get("apchi") or {}
    env = mounted.get("env") or {}
    files: dict[str, str] = {}
    for path, keys in _SERVER.items():
        found: dict[str, str] = {}
        for key, value in properties.parse("\n".join(_lines(_get(trino, keys)))).items():
            if key in OWNED or key.startswith("http-server.authentication."):
                continue
            reference = value.removeprefix("${ENV:").removesuffix("}")
            found[key] = (
                str(env[reference]) if value.startswith("${ENV:") and reference in env else value
            )
        if found:
            files[path] = properties.render(found)
    for name, catalog in (apchi.get("catalogs") or {}).items():
        files[f"catalogs/{name}.properties"] = properties.render(
            {
                "connector.name": str(catalog["connector"]),
                **{str(k): str(v) for k, v in (catalog.get("properties") or {}).items()},
            }
        )
    for name, certificate in (mounted.get("certificates") or {}).items():
        files[f"certificates/{name}.pem"] = str(certificate["certificate"])
        files[f"certificates/{name}.key"] = str(certificate["key"])
    for name, content in (mounted.get("rawFiles") or {}).items():
        files[f"raw/{name}"] = str(content)
    for path, keys in _DOCUMENTS.items():
        if (content := _get(trino, keys)) is not None:
            files[path] = str(content)
    return files


def apply(doc: CommentedMap, files: dict[str, str]) -> None:
    """Write `files` into the values, leaving every key Apchi does not manage as it was."""
    trino = doc.get("trino")
    if not isinstance(trino, dict):
        trino = doc["trino"] = CommentedMap()
    apchi = doc.get("apchi")
    if not isinstance(apchi, dict):
        apchi = doc["apchi"] = CommentedMap()

    catalogs = CommentedMap()
    certificates = CommentedMap()
    for path, content in sorted(files.items()):
        if path.startswith("catalogs/"):
            found = properties.parse(content)
            connector = found.pop("connector.name", "")
            catalogs[path.removeprefix("catalogs/").removesuffix(".properties")] = CommentedMap(
                connector=connector, properties=CommentedMap(found)
            )
        elif path.startswith("certificates/") and path.endswith(".pem"):
            name = path.removeprefix("certificates/").removesuffix(".pem")
            certificates[name] = CommentedMap(
                certificate=_block(content), key=_block(files.get(f"certificates/{name}.key", ""))
            )
    if catalogs:
        apchi["catalogs"] = catalogs
    else:
        apchi.pop("catalogs", None)
    if certificates:
        _set(trino, ("apchi", "certificates"), certificates)
    else:
        _pop(trino, ("apchi", "certificates"))

    for path, keys in _DOCUMENTS.items():
        if path in files:
            _set(trino, keys, _block(files[path]))
            for key, default in _ALONGSIDE.get(path, {}).items():
                parent = _get(trino, keys[:1])
                if isinstance(parent, dict) and key not in parent:
                    parent[key] = default
        elif _get(trino, keys) is not None:
            _pop(trino, keys if path not in _ALONGSIDE else keys[:1])

    if not apchi:
        doc.pop("apchi")


def stamp(doc: CommentedMap, change: str) -> None:
    """Name the change this values file is, which every cluster's status will report."""
    _set(doc, CHANGE, change)


def change_of(text: str) -> str | None:
    found = _get(load(text), CHANGE)
    return None if found is None else str(found)


def image(doc: CommentedMap) -> str | None:
    """The Trino image the values run, as the official chart composes it. None when neither its
    tag nor its digest is pinned: the chart would fall back to its own version, which the
    values do not say."""
    found = _get(doc, ("trino", "image")) or {}
    repository = str(found.get("repository") or "trinodb/trino")
    if found.get("useRepositoryAsSoleImageReference"):
        return repository
    if registry := found.get("registry"):
        repository = f"{registry}/{repository}"
    if digest := found.get("digest"):
        return f"{repository}@{digest}"
    return f"{repository}:{tag}" if (tag := found.get("tag")) else None


def pull_secrets(doc: CommentedMap) -> list[dict[str, str]]:
    """The image pull secrets the values name."""
    return [
        {"name": str(entry["name"])} for entry in _get(doc, ("trino", "imagePullSecrets")) or []
    ]
