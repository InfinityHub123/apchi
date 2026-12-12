"""The certificate mapping: `certificate-mapping/user-mapping.json`, in Trino's own format.

How a caller's certificate subject becomes a Trino user, when clients sign in by certificate.
Trino reads it only at startup -- tested on 484 -- so a change restarts it. Trino denies a
subject no rule matches.
"""

from typing import Annotated, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

PATH: Final = "certificate-mapping/user-mapping.json"


class Rule(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pattern: Annotated[str, StringConstraints(min_length=1, max_length=512)] = Field(
        description="A Java regular expression matched against the certificate's subject."
    )
    user: str | None = Field(default=None, description="The user; $1 by default.")
    allow: bool | None = None
    case: Literal["keep", "lower", "upper"] | None = None


class CertificateMapping(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        json_schema_extra={
            "examples": [{"rules": [{"pattern": "CN=([^,]+),OU=analytics.*", "case": "lower"}]}]
        },
    )

    rules: list[Rule] = Field(min_length=1, description="First match wins.")

    def render(self) -> str:
        return self.model_dump_json(exclude_none=True, indent=2) + "\n"
