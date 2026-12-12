"""Server configuration: `server/*.properties`, Trino's own files. An Admin's.

Trino reads them only at startup, so a change restarts it. Delivery puts `config.properties` on
every node, `coordinator.properties` and `worker.properties` into each role's
`config.properties`, and the rest at `/etc/trino/<name>`. A property the platform sets is
refused here; delivery refuses it too, and its list is the authority.
"""

import re
from typing import Final, Literal

from app import properties

DIRECTORY: Final = "server/"
File = Literal["config", "coordinator", "worker", "node", "log", "event-listener"]
LISTENER_NAME: Final = "event-listener.name"

#: Properties the platform's delivery sets.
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
#: A key a Java properties parser reads as one key.
_KEY = re.compile(r"[^\s=:#!\\][^\s=:\\]*")


def path_of(name: File) -> str:
    return f"{DIRECTORY}{name}.properties"


def problems(name: File, found: dict[str, str]) -> list[str]:
    problems = properties.problems(found)
    for key, value in found.items():
        if not _KEY.fullmatch(key):
            problems.append(f"{key!r} is not a property name Trino reads as written")
        elif key in OWNED or key.startswith("http-server.authentication."):
            problems.append(f"{key} is set by the platform's delivery")
        elif (len(value) - len(value.rstrip("\\"))) % 2:
            problems.append(f"the value of {key!r} ends in a backslash")
    if name == "event-listener" and found and LISTENER_NAME not in found:
        problems.append(f"{LISTENER_NAME} names the event listener plugin, and is required")
    return problems
