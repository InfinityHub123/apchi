"""Runtime settings. Everything here is overridable without a rebuild."""

import difflib
import os
import re
from collections.abc import Mapping
from enum import StrEnum
from functools import lru_cache
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

#: What Kubernetes injects into every pod for every Service in its namespace, unasked: a
#: Service named `apchi` -- which is what the chart names its own -- yields `APCHI_PORT`,
#: `APCHI_SERVICE_HOST`, `APCHI_PORT_8000_TCP_ADDR` and more. Measured on a cluster with the
#: chart installed: eighteen of them, none Apchi's. They share the prefix by accident, so they
#: are not settings anybody mistyped. The chart turns service links off as well; this is for
#: the deployments that do not use it.
_SERVICE_LINK = re.compile(
    r"\A[A-Z0-9_]+_(SERVICE_HOST|SERVICE_PORT(_[A-Z0-9_]+)?|PORT(_\d+_(TCP|UDP|SCTP)(_ADDR|_PORT|_PROTO)?)?)\Z"
)

_PREFIX = "APCHI_"


class AuthMode(StrEnum):
    """How a caller proves who they are.

    `NONE` is the default so that a new install answers with nothing to set up first; the
    chart's install notes say what it means, and `password` or `sso` is for anything other
    people can reach. Tokens are not a mode: they are a credential an authenticated user
    mints, so they need one of the others.
    """

    NONE = "none"
    PASSWORD = "password"
    SSO = "sso"


#: Where the CA bundle and the Java truststore are mounted, in every pod that gets them. The
#: bundle at the path RHEL-based images, Trino's among them, read their system trust from; the
#: truststore in a directory of its own, so that a mount over a file the image already has --
#: `/etc/pki/java/cacerts` is a symlink in trinodb/trino -- cannot land somewhere unexpected.
CA_BUNDLE_PATH = "/etc/pki/tls/certs/ca-bundle.crt"
TRUSTSTORE_DIR = "/etc/pki/java/truststore"
TRUSTSTORE_PATH = f"{TRUSTSTORE_DIR}/cacerts"


class MountedFile(BaseModel):
    """One key of a ConfigMap or a Secret, which Apchi mounts into the pods it creates."""

    model_config = ConfigDict(extra="forbid")

    config_map: str | None = None
    secret: str | None = None
    key: str

    @model_validator(mode="after")
    def _one_source(self) -> Self:
        if (self.config_map is None) == (self.secret is None):
            raise ValueError("name exactly one of config_map and secret")
        return self


class Truststore(MountedFile):
    """A Java truststore, and the Secret holding its password if it needs one to load.

    Usually it does not: Java reads the certificates in a truststore without its password,
    which only protects the store's integrity.
    """

    password_secret: str | None = None
    password_key: str | None = None

    @model_validator(mode="after")
    def _password_whole(self) -> Self:
        if (self.password_secret is None) != (self.password_key is None):
            raise ValueError("password_secret and password_key go together")
        return self


class ValidationSettings(BaseSettings):
    """The settings of `python -m app.validate`, which the merge request's pipeline runs: Vault
    by its own standard variables, the rest `APCHI_VALIDATION_*`. Vault takes `VAULT_TOKEN`, or
    else the job's ID token in `VAULT_ID_TOKEN` through Vault's JWT login as `vault_role`."""

    model_config = SettingsConfigDict(env_prefix=f"{_PREFIX}VALIDATION_", extra="ignore")

    vault_addr: str | None = Field(default=None, validation_alias="VAULT_ADDR")
    vault_token: str | None = Field(default=None, validation_alias="VAULT_TOKEN")
    vault_id_token: str | None = Field(default=None, validation_alias="VAULT_ID_TOKEN")
    vault_role: str | None = None
    #: Where Vault's JWT auth method is mounted.
    vault_jwt_path: str = "jwt"
    #: A CA to trust beside the public store, for Vault (see `app.trust`).
    ca_file: str | None = None
    #: Where the probe runs: the job's own namespace unless set.
    namespace: str | None = None
    #: A coordinator that is not serving by then fails the validation; it must never hang the
    #: pipeline.
    timeout_seconds: float = 300.0
    #: Requests and limits for the probe's container, as a pod spec takes them. Unset means
    #: none, which a policy requiring limits on every container refuses.
    resources: dict[str, dict[str, str | int | float]] | None = None
    #: What the probe trusts, mounted as the chart mounts it on Trino's own pods, so a catalog
    #: behind an internal CA validates as it will run: the bundle at `CA_BUNDLE_PATH` for
    #: anything in the image that is not Java, the truststore the JVM is pointed at.
    ca_bundle: MountedFile | None = None
    java_truststore: Truststore | None = None
    #: The cluster assigns every pod its uid and `fsGroup`, as OpenShift's restricted-v2 SCC
    #: does, so the probe sets neither and gets a writable data directory.
    restricted_pod_security: bool = False
    #: Whether a catalog the probe cannot connect to fails the validation rather than warn.
    unreachable_catalogs_fail: bool = False
    #: The values files a client's clusters are rendered with, in Helm's order and from the
    #: root of the checkout, as the platform's Argo CD Applications list them. Space separated;
    #: `{folder}` is the client's folder, and `{<key>}` a key of its parameters file.
    values_files: str = "{folder}/values.yaml"
    #: A JSON file in each client's folder whose keys the values files name, as Argo CD's Git
    #: files generator reads it: nested keys joined with dots.
    parameters_file: str | None = None


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix=_PREFIX, env_file=".env", extra="ignore")

    #: Defaults to `none`, which resolves every caller to an Admin, so a new install answers
    #: with nothing to set up first (see `AuthMode`).
    auth_mode: AuthMode = AuthMode.NONE
    #: The one password `password` mode accepts, set when the chart is installed. Whoever
    #: signs in with it is an Admin named `auth_username`.
    auth_password: str | None = None
    auth_username: str = "admin"
    #: Signs the session cookie, so a session needs no storage. Required unless the mode is
    #: `none`; changing it signs everybody out.
    auth_session_key: str | None = None
    #: How long a sign-in lasts.
    auth_session_hours: float = 12.0

    #: The identity provider, in `sso` mode. Every endpoint Apchi uses is discovered from
    #: here rather than configured: a provider that rotates its keys or moves an endpoint
    #: keeps working, and a mistyped endpoint is a failure at the worst possible moment.
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: str | None = None
    #: Where the provider sends the browser back. Deployment-specific, and a wrong one is a
    #: login loop with no error anywhere, so the chart spells out the consequence.
    oidc_redirect_url: str | None = None
    #: `groups` is not a standard OIDC scope, and whether a provider needs one to emit the
    #: role claim differs: Dex and Keycloak want it, Entra puts roles in the token with no
    #: extra scope at all. Configurable because no single default is right everywhere.
    oidc_scopes: str = "openid profile email groups"
    #: Which claim names the person. `sub` is the only claim OIDC guarantees is stable, but
    #: it is routinely an opaque blob -- Dex returns `Cg0wLTM4NS0yODA4OS0wEgRtb2Nr` -- and
    #: a commit is named after an actor somebody has to be able to read. So: a login name, and a
    #: login whose token lacks that claim is refused rather than recorded under a blob.
    #:
    #: The consequence, stated because it is not recoverable afterwards: this value is the
    #: Apchi username, so a provider that *changes* somebody's login name produces a new
    #: Apchi user. Their tokens (#131) stay with the old name for an Admin to revoke.
    oidc_username_claim: str = "preferred_username"
    #: Which claim carries group membership, and which of its values mean Admin. Comma
    #: separated rather than a JSON list: pydantic-settings parses a list-typed setting as
    #: JSON, and `["a","b"]` inside a Helm value is a quoting trap nobody needs.
    oidc_role_claim: str = "groups"
    oidc_admin_groups: str = ""
    #: How long a browser has to come back from the provider. Short: this covers one
    #: redirect round trip, and the pending login it keeps is what makes a replayed `state`
    #: refusable.
    oidc_login_seconds: float = 300.0

    #: A CA to trust **in addition to** the public store, for every outbound TLS connection
    #: Apchi makes: the Git provider, Vault and the OIDC provider.
    #:
    #: One setting and not one per destination, because a CA bundle is conventionally one
    #: thing and an organisation with an internal PKI has one root for all four. Passed to
    #: every client explicitly rather than left to the environment: Apchi reaches those four
    #: through three libraries, and `requests` reads `REQUESTS_CA_BUNDLE` while httpx reads
    #: `SSL_CERT_FILE`, so one destination could need two variables set. See `app.trust`.
    ca_file: str | None = None

    #: Apchi's own HTTPS, beside its HTTP port, for a router that passes TLS through or
    #: re-encrypts. The certificate and its key as two files, as an issuer writes them. Read
    #: once, at startup, like every certificate Apchi holds: a rotation is a pod restart.
    https_port: int | None = None
    https_certificate_file: str | None = None
    https_key_file: str | None = None

    #: Where the configuration is kept (ADR-0012). `gitlab` is the target; `forgejo` also
    #: covers Gitea. The repository is `group/name` on either.
    git_provider: Literal["gitlab", "forgejo"] = "gitlab"
    git_url: str | None = None
    git_repository: str | None = None
    git_token: str | None = None
    #: The branch that runs, and how the branches of the Candidate's merge requests start.
    git_main_branch: str = "main"
    git_candidate_prefix: str = "apchi-candidate"
    #: This client's folder in the repository, and the values file in it that Apchi edits.
    git_folder: str = ""
    git_values_file: str = "values.yaml"

    #: Where secret values are kept: a KV version 2 mount, and the path under it. Apchi signs
    #: in with `vault_token`, or else with its service account through Vault's Kubernetes
    #: auth as `vault_role`.
    vault_url: str | None = None
    vault_mount: str = "kv"
    vault_prefix: str = "trino"
    vault_token: str | None = None
    vault_role: str = "apchi"

    #: The Trino namespace, where delivery reports.
    kubernetes_namespace: str = "default"

    #: The Trino clusters in this namespace. They run one configuration, and delivery rolls it
    #: out to one at a time. The default is a single cluster installed as `trino`.
    clusters: list[str] = ["trino"]
    #: The Trino user delivery's Jobs run as. The access-control rules let it alone create and
    #: drop catalogs, so nothing changes catalogs behind delivery's record of them.
    trino_user: str = "apchi"

    #: How close to expiry a client certificate has to be before Apchi calls it expiring.
    certificate_expiring_within_days: int = 30
    #: How often Apchi reads delivery's status.
    watch_seconds: float = 15.0
    #: How long Apply waits for the merge request's pipeline to start before setting auto-merge,
    #: which with no pipeline would merge at once. Past it, Apply is refused, and pressed again.
    pipeline_start_seconds: float = 30.0

    # None means INFO and console lines; an explicit value always wins, so the level can be
    # raised during a production incident without a rebuild.
    log_level: str | None = None
    log_json: bool | None = None
    #: Debugging mode: DEBUG unless `log_level` says otherwise, and every line names the
    #: logger and line it came from. It never turns on a dependency's own debug output --
    #: see `configure_logging` for why that is not safe at any level of redaction.
    debug: bool = False

    @property
    def admin_groups(self) -> frozenset[str]:
        return frozenset(g.strip() for g in self.oidc_admin_groups.split(",") if g.strip())

    @property
    def oidc_scope_list(self) -> list[str]:
        return self.oidc_scopes.split()

    @model_validator(mode="after")
    def _https_whole(self) -> Self:
        given = (self.https_port, self.https_certificate_file, self.https_key_file)
        if any(v is not None for v in given) and None in given:
            raise ValueError(
                "https_port, https_certificate_file and https_key_file go together: "
                "an HTTPS port serves the certificate and key the other two name"
            )
        return self

    @model_validator(mode="after")
    def _signed_sessions(self) -> Self:
        if self.auth_mode != AuthMode.NONE and not self.auth_session_key:
            raise ValueError("auth_session_key is required to sign sessions in this auth mode")
        if self.auth_mode == AuthMode.PASSWORD and not self.auth_password:
            raise ValueError("auth_password is required in password mode")
        return self

    @model_validator(mode="after")
    def _refuse_unrecognised_settings(self) -> Self:
        refuse_unrecognised(os.environ)
        return self

    @model_validator(mode="after")
    def _clusters_apart(self) -> Self:
        if not self.clusters or len(set(self.clusters)) != len(self.clusters):
            raise ValueError(f"clusters must name at least one cluster, each once: {self.clusters}")
        return self

    @property
    def effective_log_level(self) -> str:
        if self.log_level is not None:
            return self.log_level.upper()
        if self.debug:
            return "DEBUG"
        return "INFO"

    @property
    def effective_log_json(self) -> bool:
        if self.log_json is not None:
            return self.log_json
        return False


def refuse_unrecognised(environ: Mapping[str, str]) -> None:
    """Stop Apchi starting with an `APCHI_` variable it does not read.

    pydantic-settings passes over a prefixed variable that matches no setting, and
    `extra="forbid"` does not change that. So a misspelt name would run Apchi on the default
    it was meant to replace, and say nothing.
    """
    known = {_PREFIX + name.upper() for name in Settings.model_fields}
    unrecognised = sorted(
        name
        for name in environ
        if name.upper().startswith(_PREFIX)
        and name.upper() not in known
        and not _SERVICE_LINK.match(name.upper())
    )
    if not unrecognised:
        return
    lines = []
    for name in unrecognised:
        close = difflib.get_close_matches(name.upper(), known, n=1)
        lines.append(f"{name} (did you mean {close[0]}?)" if close else name)
    raise ValueError(
        "Apchi does not read "
        + ", ".join(lines)
        + ". A setting Apchi does not read would leave it running on a default instead, "
        "so it refuses to start. Remove the variable or correct its name."
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
