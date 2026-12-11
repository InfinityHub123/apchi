"""The Admin's properties for Trino's own files.

The official Trino chart renders `config.properties`, `node.properties`, `log.properties` and the
Event Listener file. Apchi adds the Admin's properties to them through the chart's values, one
field per value. A property the chart or Apchi already sets is refused here, where the Admin can
see why, rather than left for two values to disagree in a file.
"""

import re
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

Role = Literal["coordinator", "worker"]

CONFIG_DIR: Final = "/etc/trino"
CONFIG_PROPERTIES: Final = f"{CONFIG_DIR}/config.properties"
NODE_PROPERTIES: Final = f"{CONFIG_DIR}/node.properties"
LOG_PROPERTIES: Final = f"{CONFIG_DIR}/log.properties"
#: Where the validation probe reads the Event Listener from.
LISTENER_PATH: Final = f"{CONFIG_DIR}/apchi/event-listener.properties"
LISTENER_NAME_KEY: Final = "event-listener.name"
LISTENER_FILES_KEY: Final = "event-listener.config-files"
#: Every node is named after its pod.
NODE_ID: Final = "${ENV:HOSTNAME}"

_CHART = "the chart"
_APCHI = "Apchi"
#: Properties an Admin may not set, and who sets them.
OWNED: Final[dict[str, str]] = {
    "coordinator": _CHART,
    "discovery.uri": _CHART,
    "http-server.http.port": _CHART,
    "http-server.https.enabled": _CHART,
    "http-server.https.port": _CHART,
    "http-server.https.keystore.path": _CHART,
    "http-server.authentication.type": _CHART,
    "internal-communication.shared-secret": _CHART,
    "query.max-memory": _CHART,
    "query.max-memory-per-node": _CHART,
    "memory.heap-headroom-per-node": _CHART,
    "shutdown.grace-period": _CHART,
    "node.environment": _CHART,
    "node.data-dir": _CHART,
    "node.id": _CHART,
    "plugin.dir": _CHART,
    "access-control.config-files": _CHART,
    LISTENER_FILES_KEY: _CHART,
    "catalog.management": _APCHI,
    "catalog.store": _APCHI,
    "catalog.config-dir": _APCHI,
    "http-server.process-forwarded": _APCHI,
    "http-server.authentication.certificate.user-mapping.file": _APCHI,
    # Fixes the identity of every management request, the worker's graceful shutdown
    # included, which Trino then refuses (measured on 483: 403).
    "management.user": _APCHI,
}

MAX_PROPERTIES: Final = 500
MAX_VALUE_BYTES: Final = 16 * 1024

#: A key a Java properties parser reads as one key.
_KEY = re.compile(r"[^\s=:#!\\][^\s=:\\]*")


def _problems(name: str, properties: dict[str, str]) -> list[str]:
    problems: list[str] = []
    if len(properties) > MAX_PROPERTIES:
        problems.append(f"{name}: more than {MAX_PROPERTIES} properties")
    for key, value in properties.items():
        if not _KEY.fullmatch(key):
            problems.append(
                f"{name}: {key!r} is not a property name Trino would read as written: it may not "
                "contain whitespace, '=', ':' or '\\', nor start with '#' or '!'"
            )
        elif key in OWNED:
            problems.append(f"{name}: {key} is set by {OWNED[key]}")
        elif key.startswith("http-server.authentication."):
            problems.append(f"{name}: {key} is set by the chart, with how clients sign in")
        if "{{" in value:
            # Helm renders these values as templates, so this would be read as one.
            problems.append(f"{name}: the value of {key!r} contains '{{{{'")
        elif "\n" in value or "\r" in value:
            problems.append(f"{name}: the value of {key!r} contains a line break")
        elif (len(value) - len(value.rstrip("\\"))) % 2:
            problems.append(f"{name}: the value of {key!r} ends in a backslash")
        elif len(value.encode()) > MAX_VALUE_BYTES:
            problems.append(f"{name}: the value of {key!r} is longer than {MAX_VALUE_BYTES} bytes")
    return problems


class ServerConfiguration(BaseModel):
    """The Admin's properties, each field one of the official chart's values."""

    model_config = ConfigDict(extra="forbid")

    config_properties: dict[str, str] = Field(
        default_factory=dict, description="config.properties on every node."
    )
    coordinator_config_properties: dict[str, str] = Field(
        default_factory=dict, description="config.properties on the coordinator only."
    )
    worker_config_properties: dict[str, str] = Field(
        default_factory=dict, description="config.properties on the workers only."
    )
    node_properties: dict[str, str] = Field(default_factory=dict)
    log_properties: dict[str, str] = Field(
        default_factory=dict,
        description='Log levels by logger name: {"io.trino.plugin.postgresql": "DEBUG"}.',
    )
    event_listener_properties: dict[str, str] = Field(
        default_factory=dict,
        description=(
            f"The Event Listener. Empty is none. `{LISTENER_NAME_KEY}` names the plugin and the "
            "rest are its own properties."
        ),
    )

    @model_validator(mode="after")
    def _refuse_what_trino_would_misread_or_another_owner_sets(self) -> "ServerConfiguration":
        problems = [
            problem
            for name, properties in self.files().items()
            for problem in _problems(name, properties)
        ]
        listener = self.event_listener_properties
        if listener and not problems:
            plugin = listener.get(LISTENER_NAME_KEY)
            if not plugin:
                problems.append(f"event_listener_properties: {LISTENER_NAME_KEY} is required")
            else:
                problems.extend(_curated_problems(plugin, listener))
        if problems:
            raise ValueError("; ".join(problems))
        return self

    def files(self) -> dict[str, dict[str, str]]:
        return {
            "config_properties": self.config_properties,
            "coordinator_config_properties": self.coordinator_config_properties,
            "worker_config_properties": self.worker_config_properties,
            "node_properties": self.node_properties,
            "log_properties": self.log_properties,
            "event_listener_properties": self.event_listener_properties,
        }

    def config_for(self, role: Role) -> dict[str, str]:
        """config.properties as one role reads it."""
        own = (
            self.coordinator_config_properties
            if role == "coordinator"
            else (self.worker_config_properties)
        )
        return {**self.config_properties, **own}

    @property
    def empty(self) -> bool:
        return not any(self.files().values())


def _curated_problems(plugin: str, listener: dict[str, str]) -> list[str]:
    """A listener Apchi has a schema for is checked against it, so a misspelled property is
    named now rather than found as a coordinator that will not start."""
    from app.sections.event_listeners.types import PropertyProblem, validate_properties

    rest = {key: value for key, value in listener.items() if key != LISTENER_NAME_KEY}
    try:
        validate_properties(plugin, rest)
    except PropertyProblem as exc:
        return [
            f"event_listener_properties: {problem.get('property', '')}: "
            f"{problem.get('problem', '')}"
            for problem in exc.problems
        ]
    return []


def properties(lines: dict[str, str]) -> str:
    """A properties file, keys sorted."""
    return "".join(f"{key}={value}\n" for key, value in sorted(lines.items()))


def render_listener(listener: dict[str, str]) -> str:
    """The plugin's name first, as Trino's own examples have it, then the rest sorted."""
    rest = {key: value for key, value in listener.items() if key != LISTENER_NAME_KEY}
    return f"{LISTENER_NAME_KEY}={listener[LISTENER_NAME_KEY]}\n" + properties(rest)
