"""Trino validation: proving a Candidate against a real coordinator before the
Cluster is touched.

Static validation already ran on every request, but static checks cannot tell you
whether Trino will accept a configuration. So Validation brings up an ephemeral
coordinator-only pod of the same image and version as the Cluster, issues the
Candidate's `CREATE CATALOG` statements against it, and throws it away.

This runs once per Apply against the whole Candidate, never once per resource: a pod
per request would be slow and expensive for something the Validate action already
offers on demand. A failure here leaves the Cluster completely unchanged, because
nothing has reached it yet. See section 6.
"""

import asyncio
import logging
import re
import time
from collections.abc import AsyncIterator, Mapping, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from app.adapters.kubernetes import (
    CREDENTIAL_FILE_MODE,
    PREFIX,
    TRINO_GROUP,
    KubernetesAdapter,
)
from app.adapters.trino import Trino
from app.config import (
    CA_BUNDLE_PATH,
    TRUSTSTORE_DIR,
    TRUSTSTORE_PATH,
    MountedFile,
    Settings,
    Truststore,
)
from app.pipeline.connectivity import unreachable
from app.pipeline.files import probe_files
from app.pipeline.references import missing_certificates
from app.sections import SectionName
from app.sections.base import (
    Cluster,
    Resources,
    SectionPlan,
    ValidationFailure,
)
from app.sections.catalogs import SECTION as CATALOGS
from app.sections.client_certificates import SECTION as CLIENT_CERTIFICATES
from app.sections.registry import REGISTERED
from app.sections.server_configuration import (
    CONFIG_PROPERTIES,
    LISTENER_FILES_KEY,
    LISTENER_PATH,
    LOG_PROPERTIES,
    NODE_ID,
    NODE_PROPERTIES,
    probe_properties,
    render_listener,
)

logger = logging.getLogger(__name__)

#: Every object Validation creates carries this, so orphans are findable. Apchi
#: sweeps them at startup: a crash mid-validation would otherwise leak a pod, and
#: leaked Trino pods are not cheap.
ROLE_LABEL = f"{PREFIX}role"
VALIDATION_ROLE = "trino-validation"
VALIDATION_SELECTOR = f"{ROLE_LABEL}={VALIDATION_ROLE}"

#: The official image's own config reads `catalog.management` from this variable, so
#: dynamic catalogs need no command override, and no config file of our own until a
#: Section wants one. The store stays the default in-memory one: the probe is discarded,
#: so there is nothing worth persisting. The Cluster sets catalog.store=file because its
#: catalogs must outlive its pod; this one's must not.
_CATALOG_MANAGEMENT_ENV = "CATALOG_MANAGEMENT"

#: The image ships example catalogs -- jmx, memory, tpch, tpcds. An empty volume over
#: that directory hides them, so the probe holds exactly what the Candidate declares.
#: Otherwise a Catalog an Operator quite reasonably named `memory` would fail
#: Validation as already existing, for a reason having nothing to do with it.
_STATIC_CATALOG_DIR = "/etc/trino/catalog"

#: Where the image keeps Trino's data directory, which Trino must be able to write.
_DATA_DIR = "/data/trino"

#: How often the probe is asked whether it is serving yet.
_POLL_SECONDS = 2.0

#: The volume carrying whatever files the Sections need inside the probe.
_FILES_VOLUME = "section-files"

#: The probe's own configuration, written only when a Section contributes a file. A file is
#: validated only if something is configured to read it, and the properties that do the
#: reading are ones the image does not set -- so the image's own config.properties has to be
#: replaced rather than added to. These four are what `trinodb/trino` ships, verbatim, down
#: to the environment reference the manifest sets; the Sections add their own on top.
_PROBE_CONFIG = {
    "coordinator": "true",
    "node-scheduler.include-coordinator": "true",
    "discovery.uri": "http://localhost:8080",
    "catalog.management": f"${{ENV:{_CATALOG_MANAGEMENT_ENV}}}",
}

_CONFIG_PATH = CONFIG_PROPERTIES
_NODE_PATH = NODE_PROPERTIES
_LOG_PATH = LOG_PROPERTIES

#: The probe's node.properties when an Admin adds to it: the image's own lines, which the
#: Admin's cannot replace. Wiring on the probe as on the Cluster.
_PROBE_NODE = {"node.environment": "apchi_probe", "node.data-dir": _DATA_DIR, "node.id": NODE_ID}

#: How much of a failed probe's log to read. Large because the interesting part is not at
#: the end: a bootstrap failure prints its error block and then dumps every configuration
#: property Trino knows, which on a coordinator is thousands of lines. Measured on a real
#: probe -- the cause sat at line 705 of 4026, over three thousand lines from the end -- so
#: a tail of any sane size finds the dump and misses the reason. What gets quoted back is
#: still only the few lines that say what went wrong.
_LOG_SCAN_LINES = 10_000

LABELS = {ROLE_LABEL: VALIDATION_ROLE, "app.kubernetes.io/managed-by": "apchi"}

#: The trinodb/trino image's `trino` user, the one its files belong to.
TRINO_USER = 1000

_CONTAINER_SECURITY: dict[str, Any] = {
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
    "runAsNonRoot": True,
    "seccompProfile": {"type": "RuntimeDefault"},
}


class ValidationFailed(Exception):
    """Raised with every failure found, not just the first.

    Collecting them is not the same as swallowing them: the operation still fails.
    An Operator fixing a Candidate wants the whole list, and each statement against
    the probe is independent of the others.
    """

    def __init__(self, failures: Sequence[ValidationFailure]) -> None:
        self.failures = list(failures)
        super().__init__("; ".join(str(failure) for failure in self.failures))


def pod_name(validation_id: str) -> str:
    """A DNS-1123 label carrying the id that caused it, so an orphan in `kubectl get
    pods` can be traced back to an Apply."""
    suffix = re.sub(r"[^a-z0-9]+", "-", validation_id.lower()).strip("-")
    return f"apchi-validate-{suffix}"[:63].rstrip("-")


def validation_manifest(
    name: str,
    image: str,
    deadline_seconds: int,
    files: dict[str, str] | None = None,
    *,
    restricted: bool = False,
    resources: dict[str, dict[str, str | int | float]] | None = None,
    ca_bundle: MountedFile | None = None,
    truststore: Truststore | None = None,
    image_pull_secrets: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """A coordinator-only Trino and nothing else.

    No workers: this tests whether configuration *loads*, not whether queries run.
    No access control either -- the Cluster's rules are a Section of their own, and
    an unconfigured Trino allows the DDL this probe exists to issue.

    The image is left to start itself. Overriding the command to patch config in a
    shell was the first approach and a worse one: it duplicated a key the image
    already exposes as an environment variable, and it left the example catalogs in
    place.

    activeDeadlineSeconds is the backstop behind Apchi's own cleanup: an Apchi that
    dies mid-validation and never comes back still leaves a pod that stops itself.
    """
    container: dict[str, Any] = {
        "name": "trino",
        "image": image,
        # What Kubernetes' "restricted" Pod Security level demands of every container, and what
        # OpenShift's restricted-v2 sets anyway: without it a namespace that enforces the level
        # refuses the probe, and every Validation fails before Trino has run. The image already
        # runs as its non-root `trino` user, so nothing about what runs changes.
        # Plus the image's uid where Apchi may set one: the image names its user `trino` rather
        # than numbering it, and with runAsNonRoot the kubelet refuses a name it cannot verify
        # (measured on kind). Not under restricted-v2, which assigns the uid itself.
        "securityContext": (
            dict(_CONTAINER_SECURITY)
            if restricted
            else {**_CONTAINER_SECURITY, "runAsUser": TRINO_USER}
        ),
        "env": [{"name": _CATALOG_MANAGEMENT_ENV, "value": "dynamic"}],
        "ports": [{"containerPort": 8080, "name": "http"}],
        "volumeMounts": [
            {"name": "no-catalogs", "mountPath": _STATIC_CATALOG_DIR},
            *_file_mounts(files or {}),
        ],
    }
    if resources:
        container["resources"] = resources
    volumes: list[dict[str, Any]] = [{"name": "no-catalogs", "emptyDir": {}}]

    security: dict[str, Any] = {}
    if restricted:
        # No fsGroup: restricted-v2 refuses any but the namespace's, and gives a pod that sets
        # none exactly that one. The rest of the securityContext it demands -- the uid,
        # runAsNonRoot, seccomp, dropped capabilities -- it adds to the pod on admission, so
        # nothing here has to know the platform's choices.
        #
        # The image's data directory belongs to uid 1000, and under an arbitrary uid Trino
        # dies before it logs anything useful: `pid file is not writeable ... mkdir
        # /data/trino/var: permission denied`. Measured with trinodb/trino:483.
        container["volumeMounts"].append({"name": "data", "mountPath": _DATA_DIR})
        volumes.append({"name": "data", "emptyDir": {}})
        # Restricted all the same: restricted-v2 gives a pod that sets no fsGroup the
        # namespace's, at admission, and the files are that group's.
        file_mode = CREDENTIAL_FILE_MODE
    else:
        # The probe holds the same files as the Cluster, including Client Certificate
        # private keys, so it restricts them the same way -- and unlike the Cluster's pod
        # template this one is Apchi's, so both halves can simply be set. Without the group
        # the 0640 below is root-only and the probe cannot read its own configuration.
        # §13.2.
        security["fsGroup"] = TRINO_GROUP
        file_mode = CREDENTIAL_FILE_MODE

    if files:
        volumes.append(
            {"name": _FILES_VOLUME, "secret": {"secretName": name, "defaultMode": file_mode}}
        )
    if ca_bundle is not None:
        volumes.append(_trust_volume("ca-bundle", ca_bundle, Path(CA_BUNDLE_PATH).name))
        container["volumeMounts"].append(
            {
                "name": "ca-bundle",
                "mountPath": CA_BUNDLE_PATH,
                "subPath": Path(CA_BUNDLE_PATH).name,
                "readOnly": True,
            }
        )
    if truststore is not None:
        volumes.append(_trust_volume("java-truststore", truststore, Path(TRUSTSTORE_PATH).name))
        container["volumeMounts"].append(
            {"name": "java-truststore", "mountPath": TRUSTSTORE_DIR, "readOnly": True}
        )
        container["env"].extend(_truststore_env(truststore))
    return {
        "apiVersion": "v1",
        "kind": "Pod",
        "metadata": {"name": name, "labels": dict(LABELS)},
        "spec": {
            # A crash is a validation failure to report, never something to retry.
            "restartPolicy": "Never",
            "activeDeadlineSeconds": deadline_seconds,
            **({"securityContext": security} if security else {}),
            # A registry that requires authentication refuses the image without them, and the
            # probe is no pod the chart renders: these are the coordinator's own.
            **({"imagePullSecrets": image_pull_secrets} if image_pull_secrets else {}),
            "containers": [container],
            "volumes": volumes,
        },
    }


def _trust_volume(name: str, source: MountedFile, filename: str) -> dict[str, Any]:
    """A volume holding one key of a ConfigMap or Secret, under a fixed filename."""
    items = [{"key": source.key, "path": filename}]
    if source.secret is not None:
        return {"name": name, "secret": {"secretName": source.secret, "items": items}}
    return {"name": name, "configMap": {"name": source.config_map, "items": items}}


def _truststore_env(truststore: Truststore) -> list[dict[str, Any]]:
    """Point the probe's JVM at the mounted truststore.

    Through `JDK_JAVA_OPTIONS`, because the probe runs the image's own `jvm.config` and Apchi
    does not replace it; the `java` launcher reads the variable itself, before Trino's
    launcher has a say. The password, when there is one, comes from its Secret by Kubernetes'
    own `$(VAR)` expansion, so it is never written into the pod spec.
    """
    options = f"-Djavax.net.ssl.trustStore={TRUSTSTORE_PATH}"
    env: list[dict[str, Any]] = []
    if truststore.password_secret is not None:
        env.append(
            {
                "name": "TRUSTSTORE_PASSWORD",
                "valueFrom": {
                    "secretKeyRef": {
                        "name": truststore.password_secret,
                        "key": truststore.password_key,
                    }
                },
            }
        )
        options += " -Djavax.net.ssl.trustStorePassword=$(TRUSTSTORE_PASSWORD)"
    env.append({"name": "JDK_JAVA_OPTIONS", "value": options})
    return env


def _file_mounts(files: dict[str, str]) -> list[dict[str, Any]]:
    """One subPath mount per file a Section needs in the probe.

    subPath is right here for the reason it is wrong on the Cluster: the probe is a fresh
    pod every time, so a mount that never updates is a mount that never needs to.
    """
    return [
        {"name": _FILES_VOLUME, "mountPath": path, "subPath": Path(path).name, "readOnly": True}
        for path in sorted(files)
    ]


def probe_secret(files: dict[str, str]) -> dict[str, str]:
    """The probe's companion Secret, keyed by filename.

    Two Sections wanting files of the same name would collide, so it is asserted rather
    than assumed: the Secret is flat and the mount paths are not.
    """
    keyed = {Path(path).name: content for path, content in files.items()}
    if len(keyed) != len(files):
        raise ValueError(f"two Sections want probe files with the same name: {sorted(files)}")
    return keyed


@asynccontextmanager
async def ephemeral_trino(
    kubernetes: KubernetesAdapter,
    settings: Settings,
    validation_id: str,
    files: dict[str, str] | None = None,
    blame: Mapping[str, str] | None = None,
) -> AsyncIterator[Trino]:
    """An ephemeral coordinator, deleted however this block exits.

    Readiness is Trino's own `/v1/info` reporting `starting: false` -- the signal the
    standard readiness probe uses -- rather than the pod being Running, which happens
    well before Trino is serving.
    """
    coordinator = settings.clusters[0].coordinator_deployment_name
    image = await kubernetes.deployment_image(coordinator, settings.trino_container_name)
    pull_secrets = (await kubernetes.deployment_pod_spec(coordinator)).get("imagePullSecrets")
    name = pod_name(validation_id)
    timeout = settings.validation_timeout_seconds

    if files:
        # Born and dies with the pod, and labelled like it, so a crash mid-Validation
        # leaves a Secret the startup sweep can find.
        await kubernetes.create_secret(name, probe_secret(files), dict(LABELS))
    await kubernetes.create_pod(
        validation_manifest(
            name,
            image,
            int(timeout) + 60,
            files,
            restricted=settings.restricted_pod_security,
            resources=settings.validation_resources,
            ca_bundle=settings.validation_ca_bundle,
            truststore=settings.validation_java_truststore,
            image_pull_secrets=pull_secrets,
        )
    )
    logger.info(
        "validation pod created", extra={"pod": name, "image": image, "files": len(files or {})}
    )
    try:
        yield await _await_serving(kubernetes, name, timeout, blame)
    finally:
        await kubernetes.delete_pod(name)
        if files:
            await kubernetes.delete_secret(name)
        logger.info("validation pod deleted", extra={"pod": name})


#: Trino's numbered list of configuration errors, which follows "Configuration is invalid" and
#: is where the reason actually is: "1) Configuration property 'query.max-memroy' was not used.
#: Did you mean ...". Measured on Trino 483 -- the line carries none of the other markers.
_NUMBERED_ERROR = re.compile(r"^\d+\) ")


def _merged(
    coordinator: dict[str, dict[str, str]], worker: dict[str, dict[str, str]]
) -> dict[str, dict[str, str]]:
    """Both roles' properties in one probe, the coordinator's value where they clash."""
    return {file: {**worker[file], **coordinator[file]} for file in coordinator}


def _clashing(coordinator: dict[str, dict[str, str]], worker: dict[str, dict[str, str]]) -> bool:
    """Whether some key has a different value on each role."""
    return any(
        key in coordinator[file] and coordinator[file][key] != value
        for file in worker
        for key, value in worker[file].items()
    )


def _probe_node_and_log(admin_files: dict[str, dict[str, str]]) -> dict[str, str]:
    files: dict[str, str] = {}
    if admin_files["node.properties"]:
        files[_NODE_PATH] = "".join(
            f"{key}={value}\n"
            for key, value in {**admin_files["node.properties"], **_PROBE_NODE}.items()
        )
    if admin_files["log.properties"]:
        files[_LOG_PATH] = "".join(
            f"{key}={value}\n" for key, value in sorted(admin_files["log.properties"].items())
        )
    return files


async def _probe_the_workers_apart(
    cluster: Cluster, validation_id: str, worker_files: dict[str, dict[str, str]]
) -> None:
    """Boot a probe on the workers' properties alone. Raises ValidationFailed if it will not."""
    files = _probe_node_and_log(worker_files)
    properties = {**worker_files["config.properties"], **_PROBE_CONFIG}
    files[_CONFIG_PATH] = "".join(f"{key}={value}\n" for key, value in properties.items())
    logger.info("probing the workers' properties on a probe of their own")
    try:
        async with ephemeral_trino(
            cluster.kubernetes, cluster.settings, f"{validation_id}-workers", files
        ):
            pass
    except ValidationFailed as failed:
        raise ValidationFailed(
            [
                failure.model_copy(update={"reason": f"The workers' properties: {failure.reason}"})
                for failure in failed.failures
            ]
        ) from failed


def _why(logs: str) -> str:
    """The lines of a failed probe's log that say what went wrong."""
    interesting = [
        stripped
        for line in logs.splitlines()
        if (
            "ERROR" in line
            or "Caused by" in line
            or "Configuration is invalid" in line
            or _NUMBERED_ERROR.match(line.strip())
        )
        # Guice points at its own wiki beside the real cause, which is a line of the quote
        # spent telling an Operator to read about dependency injection.
        and not (stripped := line.strip()).startswith("http")
    ]
    # Each reason once: Guice repeats one cause per injection point that hit it, and three
    # copies of the same sentence crowd out the one line that differs.
    return " / ".join(list(dict.fromkeys(interesting))[-3:])


def _blame(logs: str, blame: Mapping[str, str]) -> str | None:
    """Which Section's resource to hang a refusal to start on.

    Trino names the file it choked on -- `Invalid JSON file
    '/etc/trino/user-mapping/user-mapping.json' for ...` -- so the log is the only honest
    attribution once more than one Section puts a file in front of the probe. With a single
    contributor there is nothing to weigh up, and with none the failure is the probe's own.
    """
    named = [resource for path, resource in blame.items() if path in logs]
    if len(named) == 1:
        return named[0]
    if not named and len(blame) == 1:
        return next(iter(blame.values()))
    return None


async def _await_serving(
    kubernetes: KubernetesAdapter, name: str, timeout: float, blame: Mapping[str, str] | None = None
) -> Trino:
    deadline = time.monotonic() + timeout
    while True:
        state = await kubernetes.pod_state(name)
        if state.problem is not None:
            # A probe that will not start is how a file-based Section fails Validation, and
            # its log is the only place the reason exists: Trino writes nothing to the
            # termination-log file Kubernetes would otherwise surface.
            logs = await kubernetes.pod_logs(name, _LOG_SCAN_LINES)
            raise ValidationFailed(
                [
                    ValidationFailure(
                        resource=_blame(logs, blame or {}),
                        reason=(
                            f"The validation coordinator could not start: {state.problem}. "
                            f"{_why(logs)}"
                        ).strip(),
                    )
                ]
            )
        if state.host is not None:
            # Plaintext, and deliberately: the probe is Apchi's own ephemeral pod on the pod
            # network, reached by IP. It has no certificate and needs none, so #188's TLS
            # settings are about the Cluster's coordinator and never this one.
            probe = Trino(url=f"http://{state.host}:{state.port}")
            if await probe.is_starting() is False:
                logger.info("validation coordinator serving", extra={"pod": name})
                return probe
        if time.monotonic() >= deadline:
            raise ValidationFailed(
                [
                    ValidationFailure(
                        reason=(
                            f"The validation coordinator was not serving within {timeout:.0f}s "
                            f"(last seen {state.phase}). The Cluster was not touched."
                        )
                    )
                ]
            )
        await asyncio.sleep(_POLL_SECONDS)


def _where(found: Sequence[tuple[Cluster, list[ValidationFailure]]]) -> list[ValidationFailure]:
    """One list of failures from every cluster's, each once, naming the clusters it is on when
    that is not all of them."""
    everyone = len(found)
    on: dict[str, list[str]] = {}
    first: dict[str, ValidationFailure] = {}
    for member, failures in found:
        for failure in failures:
            key = failure.model_dump_json()
            on.setdefault(key, []).append(member.member.name)
            first.setdefault(key, failure)
    named: list[ValidationFailure] = []
    for key, failure in first.items():
        clusters = on[key]
        if len(clusters) == everyone:
            named.append(failure)
        else:
            where = " and ".join(clusters)
            named.append(failure.model_copy(update={"reason": f"{failure.reason} (on {where})"}))
    return named


async def validate_candidate(
    sections: dict[SectionName, Resources],
    plans: dict[SectionName, SectionPlan],
    clusters: Sequence[Cluster],
    validation_id: str,
    *,
    admin_changed: bool = False,
) -> list[ValidationFailure]:
    """Raises ValidationFailed if the Candidate should not be applied.

    Returns what is worth saying but not worth refusing over. Today that is one thing: a
    Catalog the probe could not connect to (§6). An empty list is the normal answer, and a
    non-empty one does **not** mean the Candidate failed.

    Two phases, because one of them is expensive. Every Section's own checks run first,
    against the Cluster and the Candidate alone; only if some Section has something an
    ephemeral coordinator could reject is a pod created at all.

    References *between* Sections are checked here too, over the whole Candidate,
    because request-time validation deliberately stops at the resource in front of it --
    adding a permission before the catalog it names has to be allowed, since the
    Candidate is coherent once both exist. A Catalog naming a Client Certificate is the
    first rule of that kind to span two Sections, and it is checked here rather than
    inside either of them (§6).
    """
    cluster = clusters[0]
    failures: list[ValidationFailure] = []
    warnings: list[ValidationFailure] = []
    # Every cluster, because a Section's checks read the live cluster -- a catalog already on
    # one is a collision there and not on the others -- and an Apply reaches every cluster.
    # Checked on the first alone, a collision on a later one surfaced only as that cluster's
    # failed DDL, after the clusters before it had taken the change.
    for section in REGISTERED:
        desired = sections.get(section.name, {})
        found = [
            (member, await section.check(member, desired, plans[section.name]))
            for member in clusters
        ]
        failures.extend(_where(found))
    # And the rules that belong to no single Section, because they are about two of them.
    failures.extend(missing_certificates(sections))
    if failures:
        raise ValidationFailed(failures)

    probing = [
        section for section in REGISTERED if section.needs_probe(sections.get(section.name, {}))
    ]
    if not probing and not admin_changed:
        # No pod for a Candidate with nothing a coordinator could reject. The pod is the
        # expensive part of Validation, and an empty Candidate is a real case: the first
        # Apply of a fresh Cluster, and every Apply that only drops things.
        #
        # Unless what changed is the Admin's. Their server configuration and raw files are
        # the class of configuration most able to stop Trino booting (§14), and an Admin
        # Apply moves no Section -- so before this, an Admin Apply on a Cluster with nothing
        # else to probe delivered raw files straight to the Cluster, unvalidated.
        logger.info("no Trino validation needed")
        return warnings

    files: dict[str, str] = {}
    # The Admin's properties first and the probe's own wiring over them: the probe needs its
    # wiring to read the files under test at all, and the Admin's keys are what is on trial.
    # Sizing never reaches the probe -- see `probe_properties`.
    #
    # The probe is a coordinator, and it judges the workers' properties too: measured on 483, a
    # coordinator accepts worker-side properties and a worker coordinator-side ones, and both
    # refuse a misspelled one. So the workers' keys join the coordinator's -- except where the
    # two roles give one key different values, which one probe cannot hold both of. Those are
    # proved on a second probe of the workers' own.
    configuration = cluster.admin.server_configuration
    coordinator_files = probe_properties(configuration, "coordinator")
    worker_files = probe_properties(configuration, "worker")
    admin_files = _merged(coordinator_files, worker_files)
    worker_only = _clashing(coordinator_files, worker_files)
    properties = {**admin_files["config.properties"], **_PROBE_CONFIG}
    files.update(_probe_node_and_log(admin_files))
    # The Admin's Event Listener, where the Cluster reads it and pointed at the same way: a
    # listener Trino will not load is a coordinator that will not start (measured on 483: its
    # numbered reasons name the property), so the probe is where that is found out. Not blamed
    # on a Section's resource -- it is no Section's -- and its reasons say which property.
    listener = configuration.coordinator.event_listener_properties
    if listener:
        files[LISTENER_PATH] = render_listener(listener)
        properties[LISTENER_FILES_KEY] = LISTENER_PATH
    # Which resource to blame if the probe refuses to start: Trino names the file, and the
    # file is the Section's, so the path is what ties a startup failure back to a resource.
    blame: dict[str, str] = {}
    for section in probing:
        staged = sections.get(section.name, {})
        contributed = probe_files(section, cluster.settings, staged, cluster.admin)
        files.update(contributed)
        blame.update({path: sorted(staged)[0] for path in contributed if staged})
        for spec in section.coordinator_files(cluster.settings):
            # Both shapes, because a pointer is a pointer. Reading it only from
            # `CoordinatorFile` meant that moving a Section to a directory mount silently
            # stopped configuring the probe to read it -- and a probe holding a file nothing
            # points at passes everything.
            properties.update(spec.probe_config)
    # The Catalogs' certificates, though Trino reads none at startup: the reachability check
    # below connects to every Catalog, and one that presents a Client Certificate opens the
    # file to do it. Without it the driver refused before reaching the database -- "Could not
    # open SSL certificate file", measured against a PostgreSQL that requires a certificate --
    # so a working Catalog warned and a broken one could not be told apart from it.
    if sections.get(CATALOGS) and sections.get(CLIENT_CERTIFICATES):
        certificates = next(s for s in REGISTERED if s.name == CLIENT_CERTIFICATES)
        files.update(
            probe_files(
                certificates, cluster.settings, sections[CLIENT_CERTIFICATES], cluster.admin
            )
        )
    # The Admin's raw files (§14) are validated like everything else: they are the class of
    # configuration most able to stop Trino booting, so the probe is where that should be
    # found out rather than the Cluster. None can be at a path Apchi renders -- those are
    # refused before Validation -- so none can replace the probe's own configuration.
    raw = dict(cluster.admin.raw_files)
    if raw:
        logger.info("probing admin raw files", extra={"raw_files": sorted(raw)})
    files.update(raw)

    if files or admin_files["config.properties"]:
        files[_CONFIG_PATH] = "".join(f"{key}={value}\n" for key, value in properties.items())

    if worker_only:
        await _probe_the_workers_apart(cluster, validation_id, worker_files)

    async with ephemeral_trino(
        cluster.kubernetes, cluster.settings, validation_id, files, blame
    ) as probe:
        for section in probing:
            failures.extend(
                await section.check_against_probe(probe, sections.get(section.name, {}))
            )
        # Reachability last, and only if the statements were accepted. Asking a catalog that
        # Trino refused to create would report it unreachable, which is true and useless --
        # the Operator already has the real reason.
        catalogs = sections.get(CATALOGS, {})
        if catalogs and not failures:
            unreached = await unreachable(probe, catalogs)
            if cluster.settings.catalog_connectivity_blocks_apply:
                failures.extend(unreached)
            else:
                warnings.extend(unreached)

    if failures:
        raise ValidationFailed(failures)
    logger.info("validation passed", extra={"sections": len(probing), "warnings": len(warnings)})
    return warnings
