"""Permissions: `access-control/rules.json`, Trino's file-based access control.

An Operator grants an identity privileges on a catalog, schema or table, by literal name. Trino
matches every field of a rule as a regular expression, so each name is anchored and escaped:
granting on `finance` must not grant on `finance_archive`. Apchi reads its own rules back, and
refuses a file it did not write.

Trino re-reads the file on `security.refresh-period`, so a change needs no restart.
"""

import json
import re
from typing import Annotated, Any, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

PATH: Final = "access-control/rules.json"

Privilege = Literal["SELECT", "INSERT", "UPDATE", "DELETE", "OWNERSHIP", "GRANT_SELECT"]
_EVERY_PRIVILEGE: Final = ["SELECT", "INSERT", "UPDATE", "DELETE", "OWNERSHIP", "GRANT_SELECT"]
Name = Annotated[str, StringConstraints(min_length=1, max_length=256)]


class Grant(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        populate_by_name=True,
        json_schema_extra={
            "examples": [
                {
                    "identity": "analytics-team",
                    "catalog": "finance_pg",
                    "schema": "reporting",
                    "privileges": ["SELECT"],
                }
            ]
        },
    )

    identity: Name = Field(description="The Trino user being granted access.")
    catalog: Name
    schema_: Name | None = Field(default=None, alias="schema", description="Omit for every schema.")
    table: Name | None = Field(default=None, description="Omit for every table in the schema.")
    privileges: list[Privilege] = Field(min_length=1)

    @model_validator(mode="after")
    def _a_table_needs_its_schema(self) -> Self:
        if self.table is not None and self.schema_ is None:
            raise ValueError("table needs the schema it is in")
        return self


class Permissions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    grants: list[Grant] = Field(default_factory=list, description="First match wins.")
    enforced: bool = Field(
        default=False,
        description=(
            "False: everything no grant names stays allowed to everyone, as before any grant "
            "was written. True: an identity reaches only what it is granted. Admin only."
        ),
    )


def _exact(name: str) -> str:
    return f"^{re.escape(name)}$"


def _literal(pattern: str) -> str:
    if not (pattern.startswith("^") and pattern.endswith("$")):
        raise ValueError(f"{pattern!r} is not a rule Apchi wrote")
    return re.sub(r"\\(.)", r"\1", pattern[1:-1])


def _reserved(trino_user: str) -> dict[str, Any]:
    """Delivery's own user reads Trino's own catalog, to verify a sync. A tables block denies
    every table it does not match, so without this enforcing the grants would lock it out."""
    return {"user": _exact(trino_user), "catalog": "^system$", "privileges": ["SELECT"]}


def render(permissions: Permissions, trino_user: str) -> str:
    """The whole file.

    - Only delivery's user may create or drop catalogs, so what it applied cannot drift.
    - A `queries` block denies whatever it does not match, `execute` included, so everyone may
      execute; each identity granted anything may view and kill its own queries.
    - A file-based access control denies every procedure no rule allows, so `kill_query` is
      allowed; the queries block still decides whose query.
    - `system_information` read is what `/metrics` checks.
    """
    grants = permissions.grants
    tables: list[dict[str, Any]] = [_reserved(trino_user)]
    for grant in grants:
        rule: dict[str, Any] = {"user": _exact(grant.identity), "catalog": _exact(grant.catalog)}
        if grant.schema_ is not None:
            rule["schema"] = _exact(grant.schema_)
        if grant.table is not None:
            rule["table"] = _exact(grant.table)
        tables.append(rule | {"privileges": list(grant.privileges)})
    if not permissions.enforced:
        tables.append({"privileges": _EVERY_PRIVILEGE})
    identities = sorted({grant.identity for grant in grants} - {trino_user})
    rules = {
        "catalogs": [{"user": _exact(trino_user), "allow": "owner"}, {"allow": "all"}],
        "tables": tables,
        "procedures": [
            {
                "catalog": "^system$",
                "schema": "^runtime$",
                "procedure": "^kill_query$",
                "privileges": ["EXECUTE"],
            }
        ],
        "queries": [
            {"user": _exact(trino_user), "allow": ["execute", "view", "kill"]},
            *(
                {"user": _exact(i), "queryOwner": _exact(i), "allow": ["view", "kill"]}
                for i in identities
            ),
            {"allow": ["execute"]},
        ],
        "system_information": [{"allow": ["read"]}],
    }
    return json.dumps(rules, indent=2) + "\n"


def read(content: str | None) -> Permissions:
    if content is None:
        return Permissions()
    tables = json.loads(content)["tables"][1:]
    enforced = not tables or set(tables[-1]) != {"privileges"}
    if not enforced:
        tables = tables[:-1]
    grants = [
        Grant(
            identity=_literal(rule["user"]),
            catalog=_literal(rule["catalog"]),
            schema=_literal(rule["schema"]) if "schema" in rule else None,
            table=_literal(rule["table"]) if "table" in rule else None,
            privileges=rule["privileges"],
        )
        for rule in tables
    ]
    return Permissions(grants=grants, enforced=enforced)
