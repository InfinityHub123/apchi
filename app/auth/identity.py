"""The caller, resolved to one of Apchi's two roles.

Operators own the Sections; Admins can also set the Admin values. The commit that records a
change is named after `subject`.
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict

#: Apchi's own roles. Not Trino's -- a `TrinoIdentity` is an End User, which is the subject of
#: configuration rather than a caller of Apchi.
Role = Literal["operator", "admin"]

#: How the caller proved who they are. `none` is the mode where nobody proves anything.
Via = Literal["none", "password", "sso"]

#: What a caller is called when the mode asks nobody to authenticate. A real name rather than
#: an empty string, so an audit record from such a Cluster reads as "anonymous did this"
#: instead of looking like a record that lost its actor.
ANONYMOUS = "anonymous"


class Identity(BaseModel):
    """One caller, for one request."""

    model_config = ConfigDict(frozen=True)

    subject: str
    role: Role
    via: Via

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"


#: The caller in `none` mode. An **Admin**, and the choice matters: an Operator would leave
#: /admin/* with nobody able to reach it, and a Cluster that asks nobody to authenticate
#: cannot tell the two roles apart anyway.
NOBODY = Identity(subject=ANONYMOUS, role="admin", via="none")
