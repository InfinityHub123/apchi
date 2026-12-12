"""Raw files: `raw/<name>`, any file an Admin's properties refer to, at `/etc/trino/raw/<name>`.

Apchi cannot know which part of an arbitrary file is a credential, so the whole file is kept in
Vault, never logged, and never returned.
"""

import re
from typing import Final

from pydantic import BaseModel, ConfigDict, Field

DIRECTORY: Final = "raw/"
MOUNT: Final = "/etc/trino/raw"
MAX_BYTES: Final = 256 * 1024
#: A file name a Secret key and a path both accept as written.
NAME: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,252}")


class RawFileWrite(BaseModel):
    model_config = ConfigDict(
        extra="forbid", json_schema_extra={"examples": [{"content": '{"rules": []}\n'}]}
    )

    content: str = Field(max_length=MAX_BYTES, description="Never returned or logged.")


class RawFile(BaseModel):
    name: str
    path: str = Field(description="Where Trino reads it.")
    bytes: int


def listed(files: dict[str, str]) -> list[RawFile]:
    return [
        RawFile(
            name=path.removeprefix(DIRECTORY),
            path=f"{MOUNT}/{path.removeprefix(DIRECTORY)}",
            bytes=len(content.encode()),
        )
        for path, content in sorted(files.items())
        if path.startswith(DIRECTORY)
    ]
