"""What a Section is: a model, the files it renders for Trino, and what it checks on the
validation probe.

A Section knows nothing about Git, Vault or delivery. It edits plain resources, renders them,
and returns failures as data.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Protocol

from pydantic import BaseModel

from app.adapters.trino import Trino
from app.config import Settings
from app.sections import SectionName
from app.sections.admin import AdminValues

#: One Section's resources, keyed by resource name. The shape belongs to the Section's model.
Resources = dict[str, Any]


class ValidationFailure(BaseModel):
    """One reason a configuration should not be applied, named well enough to fix."""

    section: SectionName | None = None
    resource: str | None = None
    reason: str

    def __str__(self) -> str:
        where = "/".join(part for part in (self.section, self.resource) if part)
        return f"{where}: {self.reason}" if where else self.reason


@dataclass(frozen=True)
class CoordinatorDirectory:
    """A Secret mounted whole as a directory, so its files change while the pod stays and
    Trino re-reads them on its own. Access-control rules and client certificates need this."""

    secret: str
    #: The directory the Secret is mounted at. Every rendered file is directly inside it.
    path: str
    #: Files the validation probe needs beside these, because a file Trino was not told to
    #: read is a file Trino never rejects.
    probe_files: Mapping[str, str] = field(default_factory=dict)
    #: Properties the probe needs to read these files at all.
    probe_config: Mapping[str, str] = field(default_factory=dict)
    #: Whether these files can hold a credential.
    credentials: bool = False


@dataclass(frozen=True)
class CoordinatorFile:
    """One file at one path, which Trino reads only at startup."""

    secret: str
    volume: str
    path: str
    probe_config: Mapping[str, str] = field(default_factory=dict)
    credentials: bool = False

    @property
    def key(self) -> str:
        """The Secret key, which is the filename."""
        return PurePosixPath(self.path).name


Delivery = CoordinatorFile | CoordinatorDirectory


class Section(Protocol):
    """One managed area of the configuration."""

    name: SectionName

    def coordinator_files(self, settings: Settings) -> tuple[Delivery, ...]:
        """Where this Section's files go on the coordinator. Empty when it renders none."""
        ...

    def render_files(
        self, desired: Resources, settings: Settings, admin: AdminValues
    ) -> dict[str, str]:
        """What belongs at each declared path. A path left out is a file not delivered."""
        ...

    def problems(self, desired: Resources) -> list[ValidationFailure]:
        """What is wrong across this Section's resources, judged without a coordinator. Run
        before the probe, which is the expensive part."""
        ...

    def needs_probe(self, desired: Resources) -> bool:
        """Whether this Section has anything for the validation probe to reject."""
        ...

    async def check_against_probe(
        self, probe: Trino, desired: Resources
    ) -> list[ValidationFailure]:
        """Prove `desired` against a real Trino that is not the cluster."""
        ...
