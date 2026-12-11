"""Which values are secrets, and moving them between Git and Vault.

Git never holds a secret value. In its place it holds a reference: the value's Vault path and
the version it was written as. A value is a secret when its key looks like one -- the rule the
log redaction uses -- or when it is a Raw File, which can hold anything.
"""

from collections.abc import Awaitable, Callable
from typing import Any

from app.logging import is_secret_name

#: The keys of a reference, which is how one is told apart from an ordinary mapping.
_REFERENCE = frozenset({"vault", "version"})


def is_reference(value: Any) -> bool:
    return isinstance(value, dict) and set(value) == _REFERENCE


def _segment(key: object) -> str:
    return str(key).strip("/").replace("/", "_") or "_"


def _walk(
    node: Any, path: tuple[str, ...], secret: bool, visit: Callable[[tuple[str, ...], Any], Any]
) -> Any:
    """`node` with `visit` applied to every secret value, keyed by where it sits."""
    if is_reference(node) or (secret and isinstance(node, str)):
        return visit(path, node)
    if isinstance(node, dict):
        return {
            key: _walk(
                value,
                (*path, _segment(key)),
                secret or is_secret_name(str(key)) or key == "raw_files",
                visit,
            )
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [_walk(item, (*path, str(i)), secret, visit) for i, item in enumerate(node)]
    return node


def secrets_in(tree: Any) -> dict[str, Any]:
    """Every secret value in `tree`, keyed by its Vault path."""
    found: dict[str, Any] = {}

    def keep(path: tuple[str, ...], value: Any) -> Any:
        found["/".join(path)] = value
        return value

    _walk(tree, (), False, keep)
    return found


def replace(tree: Any, values: dict[str, Any]) -> Any:
    """`tree` with each secret value swapped for the one in `values` at its path."""
    return _walk(tree, (), False, lambda path, _: values["/".join(path)])


async def resolve(tree: Any, read: Callable[[str, int], Awaitable[str]]) -> Any:
    """`tree` with every reference replaced by the value it names."""
    values = {
        path: await read(ref["vault"], ref["version"]) if is_reference(ref) else ref
        for path, ref in secrets_in(tree).items()
    }
    return replace(tree, values)


async def stash(
    tree: Any,
    stored: dict[str, tuple[dict[str, Any], str]],
    write: Callable[[str, str], Awaitable[int]],
) -> Any:
    """`tree` with every secret value replaced by a reference, ready for Git.

    `stored` is what the branch held: each secret's reference and the value it named. A value
    that has not changed keeps its reference, so an edit elsewhere writes no new version.
    """
    references: dict[str, Any] = {}
    for path, value in secrets_in(tree).items():
        if is_reference(value):
            references[path] = value
        elif path in stored and stored[path][1] == value:
            references[path] = stored[path][0]
        else:
            references[path] = {"vault": path, "version": await write(path, value)}
    return replace(tree, references)
