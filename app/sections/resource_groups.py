"""Resource groups: `resource-groups/resource-groups.json`, in Trino's own format.

Trino reads the file only at startup, so a change restarts it.
"""

from typing import Annotated, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator
from pydantic.alias_generators import to_camel

PATH: Final = "resource-groups/resource-groups.json"

#: A memory or CPU limit as Trino spells it: `80%`, `10GB`, `30m`, `1h`.
Limit = Annotated[str, StringConstraints(min_length=1, max_length=32)]
#: Trino rejects a `.` in a group name.
GroupName = Annotated[str, StringConstraints(min_length=1, max_length=128, pattern=r"^[^.]+$")]


class _Trino(BaseModel):
    model_config = ConfigDict(extra="forbid", alias_generator=to_camel, populate_by_name=True)


class Group(_Trino):
    name: GroupName
    hard_concurrency_limit: int = Field(ge=0)
    max_queued: int = Field(ge=0)
    soft_memory_limit: Limit | None = None
    soft_concurrency_limit: int | None = Field(default=None, ge=0)
    soft_cpu_limit: Limit | None = None
    hard_cpu_limit: Limit | None = None
    scheduling_policy: Literal["fair", "weighted", "weighted_fair", "query_priority"] | None = None
    scheduling_weight: int | None = None
    jmx_export: bool | None = None
    sub_groups: list["Group"] | None = None

    @model_validator(mode="after")
    def _cpu_limits_in_pairs(self) -> Self:
        # Trino refuses to start: "Must specify hard CPU limit in addition to soft limit".
        if self.soft_cpu_limit is not None and self.hard_cpu_limit is None:
            raise ValueError(f"{self.name}: softCpuLimit needs hardCpuLimit")
        return self

    def uses_cpu_limits(self) -> bool:
        return self.hard_cpu_limit is not None or any(
            group.uses_cpu_limits() for group in self.sub_groups or []
        )


class Selector(_Trino):
    group: str = Field(description="The dotted path of the group a matching query runs in.")
    user: str | None = None
    original_user: str | None = None
    authenticated_user: str | None = None
    user_group: str | None = None
    source: str | None = None
    query_type: str | None = None
    query_text: str | None = None
    client_tags: list[str] | None = None


class ResourceGroups(_Trino):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [
                {
                    "rootGroups": [
                        {"name": "global", "hardConcurrencyLimit": 100, "maxQueued": 1000}
                    ],
                    "selectors": [{"group": "global"}],
                }
            ]
        }
    )

    cpu_quota_period: Limit | None = None
    root_groups: list[Group] = Field(default_factory=list)
    selectors: list[Selector] = Field(default_factory=list, description="First match wins.")

    @model_validator(mode="after")
    def _quota_period_for_cpu_limits(self) -> Self:
        # Trino refuses to start: "cpuQuotaPeriod must be specified to use CPU limits".
        if self.cpu_quota_period is None and any(g.uses_cpu_limits() for g in self.root_groups):
            raise ValueError("cpuQuotaPeriod is required once a group sets a CPU limit")
        return self

    def render(self) -> str:
        return self.model_dump_json(by_alias=True, exclude_none=True, indent=2) + "\n"
