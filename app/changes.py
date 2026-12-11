"""What changed between two configurations, resource by resource.

Derived rather than declared, so a route never describes its own change and cannot describe it
wrongly. It is what a commit message says, and what Review shows.
"""

import json
from dataclasses import dataclass
from typing import Any, Literal

Action = Literal["created", "updated", "removed"]

#: A configuration as Git holds it: each file's name, then its resources by name.
Files = dict[str, dict[str, Any]]

_SIGNS: dict[Action, str] = {"created": "+", "updated": "~", "removed": "-"}


@dataclass(frozen=True)
class Change:
    file: str
    resource: str
    action: Action

    def __str__(self) -> str:
        return f"{self.file}: {_SIGNS[self.action]}{self.resource}"


def _same(left: Any, right: Any) -> bool:
    return json.dumps(left, sort_keys=True) == json.dumps(right, sort_keys=True)


def changes_between(before: Files, after: Files) -> list[Change]:
    changes: list[Change] = []
    for name in sorted(set(before) | set(after)):
        was, now = before.get(name) or {}, after.get(name) or {}
        for resource in sorted(set(was) | set(now)):
            if resource not in was:
                changes.append(Change(name, resource, "created"))
            elif resource not in now:
                changes.append(Change(name, resource, "removed"))
            elif not _same(was[resource], now[resource]):
                changes.append(Change(name, resource, "updated"))
    return changes


def summary(changes: list[Change]) -> str:
    """One line, such as `catalogs: +finance ~sales; permissions: ~rules`."""
    by_file: dict[str, list[str]] = {}
    for change in changes:
        by_file.setdefault(change.file, []).append(f"{_SIGNS[change.action]}{change.resource}")
    return "; ".join(f"{name}: {' '.join(parts)}" for name, parts in by_file.items())
