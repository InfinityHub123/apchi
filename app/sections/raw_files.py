"""Admin raw files: a file name and its content, with no schema over it.

Every raw file is delivered into one directory, `/etc/trino/raw`, which Apchi alone fills; the
Admin's properties refer to a file there by its path. Apchi forms no opinion about the content:
the validation probe judges it.

**The content is treated as a secret in its entirety**, because Apchi cannot know which part of
an arbitrary file is a credential. It is kept in Vault, delivered in a Secret, never logged, and
never returned by the listing.
"""

import re
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

RAW_DIR: Final = "/etc/trino/raw"
MAX_CONTENT_BYTES: Final = 256 * 1024
MAX_FILES: Final = 25
#: What one Kubernetes Secret may hold, and every raw file is in one.
SECRET_MAX_BYTES: Final = 1024 * 1024

#: A file name a Secret key and a path both accept as written.
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]*")


def path_of(name: str) -> str:
    return f"{RAW_DIR}/{name}"


def name_problem(name: str) -> str | None:
    if not _NAME.fullmatch(name) or len(name) > 253:
        return (
            f"{name!r} is not a file name Apchi can deliver: letters, digits, '.', '_' and '-', "
            "starting with a letter or digit"
        )
    return None


def too_large(files: dict[str, str]) -> str | None:
    """Why these files cannot be delivered together, or None when they can."""
    size = sum(len(content.encode()) for content in files.values())
    if size <= SECRET_MAX_BYTES:
        return None
    return (
        f"The raw files would take {size} bytes, past the {SECRET_MAX_BYTES} one Kubernetes "
        "Secret may hold. Remove a file that is no longer needed."
    )


class RawFileWrite(BaseModel):
    """What an Admin sends. The name is in the URL; this is the content."""

    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={"examples": [{"content": '{"rules": []}\n'}]},
    )

    content: str = Field(
        max_length=MAX_CONTENT_BYTES,
        description="The file's exact contents, delivered as written. Never returned or logged.",
    )


class RawFile(BaseModel):
    """A raw file as it is listed back, without its content."""

    model_config = ConfigDict(extra="forbid")

    name: str
    path: str
    bytes: int
