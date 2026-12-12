"""Trino's `.properties` files: one `key=value` per line.

Apchi writes every file it reads, so this is the subset Apchi writes: no continuation lines and
no escapes. A value with a line break is refused before it gets here.
"""


def parse(content: str) -> dict[str, str]:
    lines = (line.strip() for line in content.splitlines())
    pairs = (line.partition("=") for line in lines if line and not line.startswith(("#", "!")))
    return {key.strip(): value.strip() for key, _, value in pairs}


def render(properties: dict[str, str]) -> str:
    return "".join(f"{key}={value}\n" for key, value in properties.items())


def problems(properties: dict[str, str]) -> list[str]:
    """What cannot be written as a line of a properties file."""
    return [
        f"{key}: a key or value cannot contain a line break, and a key cannot contain '='"
        for key, value in properties.items()
        if "\n" in key or "\n" in value or "=" in key or not key.strip()
    ]
