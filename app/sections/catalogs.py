"""Catalogs: `catalogs/<name>.properties`, applied by SQL so a change never restarts Trino."""

import re
from typing import Annotated, Final

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from app import properties

DIRECTORY: Final = "catalogs/"
CONNECTOR: Final = "connector.name"
#: Trino's own catalog, on every cluster and impossible to create or drop.
TRINOS_OWN: Final = "system"


def _not_trinos_own(name: str) -> str:
    if name == TRINOS_OWN:
        raise ValueError(f"'{TRINOS_OWN}' is Trino's own catalog and cannot be managed")
    return name


#: Survives a round trip through a file name and SQL without quoting.
CatalogName = Annotated[
    str, StringConstraints(pattern=r"^[a-z][a-z0-9_]{0,62}$"), AfterValidator(_not_trinos_own)
]


class CatalogWrite(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [
                {
                    "connector": "postgresql",
                    "properties": {
                        "connection-url": "jdbc:postgresql://pg.finance:5432/ledger",
                        "connection-user": "trino_reader",
                        "connection-password": "the-password-goes-here",
                    },
                }
            ]
        },
    )

    connector: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]
    properties: dict[str, str] = Field(
        default_factory=dict,
        description="The connector's properties. Secret ones are kept in Vault.",
    )


class Catalog(CatalogWrite):
    model_config = ConfigDict(
        json_schema_extra={
            "examples": [{"name": "scratch", "connector": "memory", "properties": {}}]
        }
    )

    name: CatalogName


def path_of(name: str) -> str:
    return f"{DIRECTORY}{name}.properties"


def name_of(path: str) -> str | None:
    match = re.fullmatch(rf"{DIRECTORY}([^/]+)\.properties", path)
    return match.group(1) if match else None


def read(files: dict[str, str]) -> dict[str, Catalog]:
    catalogs: dict[str, Catalog] = {}
    for path, content in files.items():
        if (name := name_of(path)) is not None:
            found = properties.parse(content)
            connector = found.pop(CONNECTOR, "")
            catalogs[name] = Catalog(name=name, connector=connector, properties=found)
    return dict(sorted(catalogs.items()))


def render(write: CatalogWrite) -> str:
    return properties.render({CONNECTOR: write.connector, **dict(sorted(write.properties.items()))})


def problems(write: CatalogWrite) -> list[str]:
    found = properties.problems(write.properties)
    if CONNECTOR in write.properties:
        found.append(f"{CONNECTOR} is the connector field, not a property")
    return found
