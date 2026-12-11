"""What a Section is: a model, the files it renders for Trino, and what it checks on the
validation probe.

A Section knows nothing about Git, Vault or delivery. It edits plain resources, renders them,
and returns failures as data.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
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
class Probe:
    """What the validation probe needs to judge a Section: the files Trino reads, and the
    properties that tell Trino to read them. A file Trino was not told to read is a file Trino
    never rejects."""

    files: Mapping[str, str] = field(default_factory=dict)
    config: Mapping[str, str] = field(default_factory=dict)


class Section(Protocol):
    """One managed area of the configuration."""

    name: SectionName

    def render_files(
        self, desired: Resources, settings: Settings, admin: AdminValues
    ) -> dict[str, str]:
        """The files Trino reads, by path. Empty when the Section renders none."""
        ...

    def probe(self, desired: Resources, settings: Settings, admin: AdminValues) -> Probe:
        """What the validation probe needs for this Section."""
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
