"""Which parts of a file are secret, and swapping them for Vault placeholders (ADR-0012).

Git never holds a secret value. In its place a file holds a placeholder naming the value's Vault
path and the version it was written as, which the Argo CD Vault Plugin fills in on delivery. A
property is secret when its key looks like one -- the rule log redaction uses -- and a whole file
is secret when it is a private key or a Raw File, which can hold anything.
"""

from app import properties
from app.logging import is_secret_name
from app.vault import Vault

#: A secret's Vault path, its value, and the placeholder it was written as.
Known = dict[str, tuple[str, str]]


def is_whole(path: str) -> bool:
    return path.startswith("raw/") or (path.startswith("certificates/") and path.endswith(".key"))


def secrets_of(path: str, content: str) -> dict[str, str]:
    """Every secret value in a file, by its Vault path."""
    if is_whole(path):
        return {path: content}
    if not path.endswith(".properties"):
        return {}
    stem = path.removesuffix(".properties")
    return {
        f"{stem}/{key}": value
        for key, value in properties.parse(content).items()
        if is_secret_name(key)
    }


def refusal(path: str, content: str) -> str | None:
    """Why a file cannot be delivered as written.

    The Vault Plugin fills in any placeholder it finds, so one written by hand could deliver a
    secret Apchi never stored here. And Helm templates the values these files become, so `{{`
    would be run.
    """
    if "<path:" in content:
        return f"{path}: '<path:' is how a Vault secret is named, and cannot be written directly"
    if "{{" in content:
        return f"{path}: '{{{{' is Helm's template syntax, and cannot be written"
    return None


async def open_files(stored: dict[str, str], vault: Vault) -> tuple[dict[str, str], Known]:
    """The files with every placeholder replaced by its value, and what each one named."""
    known: Known = {}
    opened: dict[str, str] = {}
    for path, content in stored.items():
        for text, secret, version in vault.placeholders(content):
            value = await vault.read(secret, version)
            known[secret] = (value, text)
            content = content.replace(text, value)
        opened[path] = content
    return opened, known


async def seal(path: str, content: str, known: Known, vault: Vault) -> str:
    """The file as Git holds it. A value that has not changed keeps its placeholder, so an edit
    elsewhere writes no new version."""
    placeholders: dict[str, str] = {}
    for secret, value in secrets_of(path, content).items():
        if secret in known and known[secret][0] == value:
            placeholders[secret] = known[secret][1]
        else:
            placeholders[secret] = vault.placeholder(secret, await vault.write(secret, value))
    if is_whole(path):
        return placeholders.get(path, content)
    if not placeholders:
        return content
    stem = path.removesuffix(".properties")
    return properties.render(
        {
            key: placeholders.get(f"{stem}/{key}", value)
            for key, value in properties.parse(content).items()
        }
    )
