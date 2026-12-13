"""The chart's `values.yaml`, as Apchi reads and writes it (ADR-0012).

Each client's folder in the configuration repository is a Helm chart: the official Trino chart,
the delivery package's templates, and one `values.yaml` that the platform's automation writes
first and admins may edit by hand. Apchi edits only the keys below, and keeps every other byte:
comments, order, and whatever anybody else wrote.

Inside Apchi the configuration is Trino's own files, by path. This module is the one place that
knows where each lives in the values:

| File | Key |
|---|---|
| `catalogs/<name>.properties` | `apchi.catalogs.<name>` |
| `certificates/<name>.pem`, `.key` | `apchi.certificates.<name>` |
| `raw/<name>` | `apchi.rawFiles.<name>` |
| `access-control/rules.json` | `trino.accessControl.rules` |
| `resource-groups/resource-groups.json` | `trino.resourceGroups.resourceGroupsConfig` |
| `certificate-mapping/user-mapping.json` | `trino.coordinator.additionalConfigFiles` |
| `server/config.properties` | `trino.additionalConfigProperties` |
| `server/coordinator.properties` | `trino.server.coordinatorExtraConfig` |
| `server/worker.properties` | `trino.server.workerExtraConfig` |
| `server/node.properties`, `log.properties` | `trino.additionalNodeProperties`, `...Log...` |
| `server/event-listener.properties` | `trino.eventListenerProperties` |

The chart renders server files into ConfigMaps, so a secret there is `${ENV:...}`, its Vault
placeholder in `apchi.env`. A property the platform owns stays where it was written, and Apchi
never shows or changes it.
"""

import hashlib
import io
from collections.abc import Iterator
from typing import Any, Final

from ruamel.yaml import YAML
from ruamel.yaml.comments import CommentedMap
from ruamel.yaml.scalarstring import LiteralScalarString

from app import properties
from app.sections.server import OWNED

PATH: Final = "values.yaml"
#: Where each commit's change id is: delivery reports which change a cluster took by it, since
#: the chart cannot know the commit it is rendered from.
CHANGE: Final = ("apchi", "change")
CHECKSUM: Final = "checksum/apchi"

#: Each server file: the keys that hold it, and whether they hold a list of lines or one string.
_SERVER: Final[dict[str, tuple[tuple[str, ...], bool]]] = {
    "server/config.properties": (("additionalConfigProperties",), True),
    "server/coordinator.properties": (("server", "coordinatorExtraConfig"), False),
    "server/worker.properties": (("server", "workerExtraConfig"), False),
    "server/node.properties": (("additionalNodeProperties",), True),
    "server/log.properties": (("additionalLogProperties",), True),
    "server/event-listener.properties": (("eventListenerProperties",), True),
}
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


def _key(line: str) -> str:
    return line.partition("=")[0].strip()


def _block(text: str) -> str | LiteralScalarString:
    """A multi-line string as a `|` block, so it reads as the file it is."""
    return LiteralScalarString(text) if "\n" in text.rstrip("\n") else text


def _env_name(path: str, key: str) -> str:
    return "APCHI_" + hashlib.sha256(f"{path}/{key}".encode()).hexdigest()[:12].upper()


def to_files(doc: CommentedMap) -> dict[str, str]:
    """The configuration in the values, as Trino's files by path."""
    trino = doc.get("trino") or {}
    apchi = doc.get("apchi") or {}
    env = apchi.get("env") or {}
    files: dict[str, str] = {}
    for path, (keys, _) in _SERVER.items():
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
    for name, certificate in (apchi.get("certificates") or {}).items():
        files[f"certificates/{name}.pem"] = str(certificate["certificate"])
        files[f"certificates/{name}.key"] = str(certificate["key"])
    for name, content in (apchi.get("rawFiles") or {}).items():
        files[f"raw/{name}"] = str(content)
    for path, keys in _DOCUMENTS.items():
        if (content := _get(trino, keys)) is not None:
            files[path] = str(content)
    return files


def _startup(files: dict[str, str]) -> Iterator[str]:
    """What Trino reads only at startup, so a change to it must restart the pods."""
    for path in sorted(files):
        if not path.startswith(("catalogs/", "access-control/")):
            yield f"{path}\0{files[path]}\0"


def apply(doc: CommentedMap, files: dict[str, str]) -> None:
    """Write `files` into the values, leaving every key Apchi does not manage as it was."""
    trino = doc.get("trino")
    if not isinstance(trino, dict):
        trino = doc["trino"] = CommentedMap()
    apchi = doc.get("apchi")
    if not isinstance(apchi, dict):
        apchi = doc["apchi"] = CommentedMap()

    env: dict[str, str] = {}
    for path, (keys, is_list) in _SERVER.items():
        current = _lines(_get(trino, keys))
        owned = [
            line
            for line in current
            if _key(line) in OWNED or _key(line).startswith("http-server.authentication.")
        ]
        lines = list(owned)
        for key, value in properties.parse(files.get(path, "")).items():
            if value.startswith("<path:"):
                env[_env_name(path, key)] = value
                value = f"${{ENV:{_env_name(path, key)}}}"
            lines.append(f"{key}={value}")
        if lines == current:
            continue
        if not lines and _get(trino, keys) is None:
            continue
        _set(trino, keys, lines if is_list else _block("\n".join(lines)))

    catalogs = CommentedMap()
    certificates = CommentedMap()
    raw = CommentedMap()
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
        elif path.startswith("raw/"):
            raw[path.removeprefix("raw/")] = _block(content)
    for key, block in (
        ("catalogs", catalogs),
        ("certificates", certificates),
        ("rawFiles", raw),
        ("env", CommentedMap(sorted(env.items()))),
    ):
        if block:
            apchi[key] = block
        else:
            apchi.pop(key, None)

    for path, keys in _DOCUMENTS.items():
        if path in files:
            _set(trino, keys, _block(files[path]))
            for key, default in _ALONGSIDE.get(path, {}).items():
                parent = _get(trino, keys[:1])
                if isinstance(parent, dict) and key not in parent:
                    parent[key] = default
        elif _get(trino, keys) is not None:
            _pop(trino, keys if path not in _ALONGSIDE else keys[:1])

    checksum = hashlib.sha256("".join(_startup(files)).encode()).hexdigest()
    for role in ("coordinator", "worker"):
        _set(trino, (role, "annotations", CHECKSUM), checksum)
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
