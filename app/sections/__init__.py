"""Sections: Trino's native files, as Apchi edits them.

Each module models one kind of file in the configuration repository: it reads the file, writes
it, and says what is wrong with it before a coordinator is asked. The validation probe is the
authority on everything else.
"""

from pydantic import BaseModel


class Failure(BaseModel):
    """One reason a configuration should not be applied, named well enough to fix."""

    file: str | None = None
    reason: str

    def __str__(self) -> str:
        return f"{self.file}: {self.reason}" if self.file else self.reason
