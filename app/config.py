"""Runtime settings. Everything here is overridable without a rebuild."""

import difflib
import os
import re
from collections.abc import Mapping
from enum import StrEnum
from functools import lru_cache
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, model_validator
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


class TrinoCluster(BaseModel):
    """One Trino cluster: an Argo CD Application of the official chart, whose name is also its
    Helm release."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    name: str
    #: The coordinator Deployment, whose image and pull secrets the validation probe uses.
    coordinator_deployment_name: str


class AuthMode(StrEnum):
    """How a caller proves who they are (§19, #128).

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
    #: §20's audit records an actor somebody has to be able to read. So: a login name, and a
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

    #: Whether a Catalog the validation probe cannot connect to fails the Apply.
    #:
    #: Off, because the probe's network is not the coordinator's. §6 already warns that a
    #: validation pod must reach the data sources a catalog references "or catalog validation
    #: fails for reasons unrelated to the configuration" -- and a firewall between the probe
    #: and a database would then block every Apply for a configuration that works. So the
    #: default reports and the Operator decides. Turn it on where the two are known to share
    #: a network and an unreachable catalog should stop a release.
    catalog_connectivity_blocks_apply: bool = False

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
    #: The branch that runs, and the working branch whose merge request is the Candidate.
    git_main_branch: str = "main"
    git_candidate_branch: str = "apchi-candidate"

    #: Where secret values are kept: a KV version 2 mount, and the path under it. Apchi signs
    #: in with `vault_token`, or else with its service account through Vault's Kubernetes
    #: auth as `vault_role`.
    vault_url: str | None = None
    vault_mount: str = "kv"
    vault_prefix: str = "trino"
    vault_token: str | None = None
    vault_role: str = "apchi"

    #: The namespace Apchi reads and writes: the Cluster's own.
    kubernetes_namespace: str = "default"

    #: The Trino clusters this Apchi manages, in the order an Apply rolls them out. They run
    #: one configuration -- the same Secrets, Snapshot and Admin values -- so a change
    #: validated once is rolled out to each in turn and verified there before the next.
    #: Each default is what the chart renders for a default install, which has one.
    clusters: list[TrinoCluster] = [
        TrinoCluster(name="trino", coordinator_deployment_name="trino-coordinator")
    ]
    #: The identity Apchi issues DDL as. It is the only identity granted `owner`
    #: on catalogs, which is what restricts catalog DDL to Apchi.
    trino_user: str = "apchi"

    #: Whether the clusters' HTTPS authenticates clients by certificate, so that the Certificate
    #: Mapping is delivered. How clients sign in is the platform's choice, in the chart's values.
    certificate_authentication: bool = False
    #: How often Trino re-reads the access-control rules. Without it Trino reads them once at
    #: startup, and every permission change after that never arrives.
    trino_security_refresh_period: str = "30s"

    #: How close to expiry a certificate has to be before Apchi calls it expiring. Renewal
    #: is manual for now, so this is the warning an Operator acts on. It covers both a Client
    #: Certificate, where it decides the `expiring` status an Operator filters on, and the
    #: certificates Apchi itself presents, where it decides what the Apply path warns about
    #: in the log (#196) -- one window, because an organisation that renews on a schedule
    #: renews everything on it.
    certificate_expiring_within_days: int = 30
    #: What a Kubernetes Secret may hold. An upload that would exceed it is refused with
    #: that reason rather than as a rejected write from the API server.
    client_certificate_max_bytes: int = 1024 * 1024

    #: Trino Gateway's API, so a coordinator leaves routing before it stops and returns when it
    #: serves. Unset: there is no Gateway, and a restart is not drained.
    gateway_url: str | None = None
    #: A Secret, in Trino's namespace, whose `authorization` key is the header the Gateway's API
    #: takes: `Bearer <token>`, or `Basic <base64>`. Unset: the API asks for none.
    gateway_authorization_secret: str | None = None
    #: The Gateway routing group a cluster's backend joins when it is first added.
    gateway_routing_group: str = "trino"
    #: How long a coordinator waits for its queries to finish before it stops anyway.
    drain_timeout_seconds: int = 3600
    #: What the sync's Jobs run: anything with sh, kubectl, curl and jq.
    job_image: str = "alpine/k8s:1.31.4"

    #: Where the clusters' Argo CD Applications are, so Apchi can see each sync's outcome.
    argocd_namespace: str = "argocd"
    #: How often Apchi looks at them.
    watch_seconds: float = 15.0

    #: Where the coordinator keeps its dynamic catalog store: an emptyDir, seeded from the
    #: catalogs' Secret when the pod starts.
    catalog_store_dir: str = "/data/trino/catalogs"

    #: The catalog the reserved access-control rules let Apchi's Trino identity read, for the
    #: test query a sync's verify step runs.
    verification_catalog: str = "system"
    trino_container_name: str = "trino"
    #: The hard timeout on Validation. A coordinator that never starts serving fails
    #: Validation; it must never hang the pipeline.
    validation_timeout_seconds: float = 300.0
    #: Requests and limits for the Validation pod's one container, in the shape a pod spec
    #: takes them: `{"requests": {"cpu": "1", "memory": "2Gi"}, "limits": {...}}`. Unset
    #: means none, which a permissive cluster accepts and a policy that requires limits on
    #: every container refuses -- and the Validation pod is Apchi's to build, so no chart
    #: can add them afterwards. A quantity may be a bare number, as Helm renders `cpu: 2`.
    validation_resources: dict[str, dict[str, str | int | float]] | None = None
    #: What the Validation pod trusts, mounted the way the chart mounts it on the Cluster's
    #: own Trino pods -- so a Catalog behind an internal CA validates as it will run. The
    #: bundle at `CA_BUNDLE_PATH`, for anything in the image that is not Java; the
    #: truststore at `TRUSTSTORE_PATH`, which the JVM is pointed at, because Java reads only
    #: its own store and the image's is the public one.
    validation_ca_bundle: MountedFile | None = None
    validation_java_truststore: Truststore | None = None

    #: The cluster assigns every pod its uid and its `fsGroup`, as OpenShift's restricted-v2
    #: SCC does: it refuses any group but the namespace's, and gives a pod that sets none
    #: exactly that one. So under this setting Apchi builds its Validation pod with no
    #: `fsGroup` and a writable data directory, and credentials stay 0640, readable through
    #: the group the platform gives. The rest of the securityContext such a cluster demands
    #: it adds itself. §13.2.
    restricted_pod_security: bool = False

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
    def _refresh_period(self) -> Self:
        if not self.trino_security_refresh_period.strip():
            raise ValueError(
                "trino_security_refresh_period is required: without it Trino reads the "
                "access-control rules once at startup and never again"
            )
        return self

    @model_validator(mode="after")
    def _clusters_apart(self) -> Self:
        if not self.clusters:
            raise ValueError("clusters is empty: Apchi manages at least one Trino cluster")
        for field in ("name", "coordinator_deployment_name"):
            values = [getattr(cluster, field) for cluster in self.clusters]
            if len(set(values)) != len(values):
                raise ValueError(f"two clusters share a {field}: {values}")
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

    pydantic-settings maps a variable to a setting by name and passes over any other, and
    `extra="forbid"` does not change that -- it only judges the sources parsed whole, never a
    prefixed variable that matched nothing. So a misspelt or invented name runs Apchi on the
    default it was meant to replace, and says nothing. That is how a real deployment set
    APCHI_MONGO_CERTIFICATE_FILE and APCHI_MONGO_KEY_FILE before either existed, connected to
    MongoDB with no client certificate, and spent a day on a 30-second server-selection
    timeout that never named a setting.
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
