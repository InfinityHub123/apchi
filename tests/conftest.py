"""Test harness.

Two tiers, two seams. Every test drives the HTTP API; only the Kubernetes adapter
is ever substituted. MongoDB and Trino are real in both tiers.
"""

import re
import socket
import uuid
from collections.abc import AsyncIterator, Iterator, Sequence
from typing import Any

import pytest
from docker.types import Ulimit
from httpx import ASGITransport, AsyncClient
from testcontainers.community.mongodb import MongoDbContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from app.adapters.gateway import Backend
from app.adapters.kubernetes import CREDENTIAL_FILE_MODE, PodState, RolloutState
from app.adapters.trino import Trino
from app.config import Settings
from app.main import create_app
from app.pipeline.bootstrap import desired_secrets
from app.sections.admin import AdminValues
from app.sections.certificate_mapping.generator import MOUNT_DIR as MAPPING_DIR

# Pinned to match deploy/trino-dev and the supported range in section 8, so a
# Trino upgrade breaks CI rather than production.
TRINO_IMAGE = "trinodb/trino:484"

#: The image's own command, which these containers replace to prepare Trino's files first.
_TRINO_COMMAND = "/usr/lib/trino/bin/launcher run --etc-dir /etc/trino"

# Mirrors deploy/trino-dev: dynamic catalog management, with the store directory a
# plain path the non-root trino user can write. The stock TrinoContainer does not
# enable dynamic catalogs, so CREATE CATALOG would fail against it.
_DYNAMIC_CATALOGS = (
    'printf "\\ncatalog.management=dynamic\\ncatalog.store=file\\n"'
    " >> /etc/trino/config.properties"
    ' && printf "catalog.config-dir=/data/trino/catalogs\\n"'
    " > /etc/trino/catalog-store.properties"
    " && mkdir -p /data/trino/catalogs"
    f" && exec {_TRINO_COMMAND}"
)


#: Mirrors the pod of app.pipeline.validation: dynamic catalogs through the image's
#: own environment variable, and the image's example catalogs -- jmx, memory, tpch,
#: tpcds -- removed, so the probe holds exactly what the Candidate declares. The
#: Cluster does not need this because pointing catalog.config-dir elsewhere already
#: stops Trino reading that directory.
_VALIDATION_PROBE = f"rm -f /etc/trino/catalog/*.properties && exec {_TRINO_COMMAND}"


def _validation_container() -> DockerContainer:
    return (
        DockerContainer(TRINO_IMAGE)
        .with_exposed_ports(8080)
        .with_env("CATALOG_MANAGEMENT", "dynamic")
        .with_command(f"sh -c '{_VALIDATION_PROBE}'")
        .waiting_for(
            LogMessageWaitStrategy(
                re.compile(r"======== SERVER STARTED ========")
            ).with_startup_timeout(180)
        )
    )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _trino_container() -> DockerContainer:
    # A *bound* host port rather than a random one, because the Cluster's container is
    # restarted by tests of the rollout engine and Docker hands out a different random
    # port each time it comes back -- which would strand the client the app under test is
    # already holding.
    return (
        DockerContainer(TRINO_IMAGE)
        .with_bind_ports(8080, _free_port())
        .with_command(f"sh -c '{_DYNAMIC_CATALOGS}'")
        .waiting_for(
            LogMessageWaitStrategy(
                re.compile(r"======== SERVER STARTED ========")
            ).with_startup_timeout(180)
        )
    )


#: The tier 1 Trino is a plain-HTTP container, so the suite runs the shape without HTTPS. The
#: HTTPS shape's rendering and refusals are tested by naming it.
_SETTINGS = Settings()
MAPPING_SECRET = _SETTINGS.certificate_mapping_secret_name
RULES_SECRET = _SETTINGS.access_control_secret_name
SERVER_CONFIG_SECRET = _SETTINGS.server_configuration_secret_name
WORKER_CONFIG_SECRET = _SETTINGS.worker_server_configuration_secret_name

#: The coordinator's own files, mounted from Apchi's Secret the way the chart mounts them.
SERVER_CONFIG_FILES = (
    "config.properties",
    "node.properties",
    "jvm.config",
    "log.properties",
    "catalog-store.properties",
    "access-control.properties",
)
WORKER_CONFIG_FILES = (
    "config.properties",
    "node.properties",
    "jvm.config",
    "log.properties",
    "access-control.properties",
    "worker-rules.json",
)


def bootstrap_secrets() -> dict[str, dict[str, str]]:
    """What a Cluster holds once Apchi has started on it and never applied.

    Apchi writes every Secret it owns that is missing when it starts (the chart creates none,
    because Argo CD recreated them on every sync), so this is that write for the empty
    configuration. Not empty, either: Trino refuses to start without the user-mapping file
    and the access-control rules. A fake holding less would make Apchi's own startup look
    like a change, and the first Apply restart a coordinator for nothing.
    """
    return {
        **desired_secrets(_SETTINGS, {}, AdminValues()),
        _SETTINGS.shared_secret_name: dict(SHARED_SECRET),
    }


#: What the fake holds as the shared secret. A real one is random, and only ever created.
SHARED_SECRET = {"internal-communication.shared-secret": "tier-1-shared-secret"}


def container_url(container: DockerContainer, port: int = 8080) -> str:
    """The URL a testcontainer's Trino answers on.

    A URL rather than a host and a port because that is what the adapter takes: the Trino
    client reads `https` from a port only at exactly 443, so the scheme has to be carried
    explicitly (#188).
    """
    return f"http://{container.get_container_host_ip()}:{int(container.get_exposed_port(port))}"


def healthy_pod_spec() -> dict[str, Any]:
    """A coordinator spec that meets §16's preconditions.

    Mirrors deploy/trino-dev: Apchi-managed Secrets mounted as whole volumes, the seed
    initContainer present, and an emptyDir -- writable, unlike a Secret -- over the
    catalog store.
    """
    return {
        # As deploy/trino-dev has it. Not decoration in a fake either: it is what makes the
        # credential files Apchi mounts group-readable rather than world-readable, and the
        # fake has to describe a Cluster that exists.
        "securityContext": {"fsGroup": 1000},
        "initContainers": [
            {
                "name": "seed-catalogs",
                "volumeMounts": [
                    {"name": "catalog-seed", "mountPath": "/data/trino/catalog-seed"},
                    {"name": "catalog-store", "mountPath": "/data/trino/catalogs"},
                ],
            }
        ],
        "containers": [
            {
                "name": "trino",
                "volumeMounts": [
                    *(
                        {
                            "name": "server-config",
                            "mountPath": f"/etc/trino/{file}",
                            "subPath": file,
                        }
                        for file in SERVER_CONFIG_FILES
                    ),
                    # The same Secret whole, for the optional Event Listener (#269).
                    {"name": "server-config", "mountPath": "/etc/trino/apchi", "readOnly": True},
                    {"name": "access-control", "mountPath": "/etc/trino/access-control"},
                    {"name": "apchi-user-mapping", "mountPath": MAPPING_DIR},
                    {"name": "catalog-store", "mountPath": "/data/trino/catalogs"},
                ],
            }
        ],
        "volumes": [
            {
                "name": "server-config",
                "secret": {
                    "secretName": SERVER_CONFIG_SECRET,
                    "defaultMode": CREDENTIAL_FILE_MODE,
                },
            },
            {"name": "access-control", "secret": {"secretName": "trino-access-control"}},
            {"name": "apchi-user-mapping", "secret": {"secretName": MAPPING_SECRET}},
            # With the mode, as deploy/trino-dev has it: the seed carries every
            # catalog's connection-password, and §16 refuses a pod that mounts it bare.
            {
                "name": "catalog-seed",
                "secret": {
                    "secretName": "trino-catalog-seed",
                    "defaultMode": CREDENTIAL_FILE_MODE,
                },
            },
            {"name": "catalog-store", "emptyDir": {}},
        ],
    }


def healthy_worker_pod_spec() -> dict[str, Any]:
    """A worker spec that meets the one precondition workers are held to.

    Mirrors `deploy/trino-dev/20-worker.yaml`, which carries the certificate volume and
    nothing else Apchi writes: a connector presenting a certificate to a data source runs
    on a worker (ADR-0005), while access control, resource groups, event listeners and user
    mapping are all coordinator-only.
    """
    return {
        "securityContext": {"fsGroup": 1000},
        "containers": [
            {
                "name": "trino",
                "volumeMounts": [
                    *(
                        {
                            "name": "server-config",
                            "mountPath": f"/etc/trino/{file}",
                            "subPath": file,
                        }
                        for file in WORKER_CONFIG_FILES
                    ),
                    {"name": "client-certificates", "mountPath": "/etc/trino/certs"},
                ],
            }
        ],
        "volumes": [
            {
                "name": "server-config",
                "secret": {
                    "secretName": WORKER_CONFIG_SECRET,
                    "defaultMode": CREDENTIAL_FILE_MODE,
                },
            },
            {
                "name": "client-certificates",
                "secret": {
                    "secretName": _SETTINGS.client_certificate_secret_name,
                    "defaultMode": CREDENTIAL_FILE_MODE,
                },
            },
        ],
    }


def _is_worker(deployment: str) -> bool:
    """Every cluster's coordinators share one pod template here, and every cluster's workers
    another: the chart renders them all from the same one."""
    return deployment.endswith("-worker")


class FakeKubernetes:
    """Stands in for the Kubernetes adapter in tier 1.

    Records what was written so tests can assert on it through observable
    behaviour rather than by reaching into the pipeline.

    The ephemeral validation pod is stood in for by a second Trino container. A pod
    "created" here hands back that container's endpoint, and deleting the pod puts
    the container back the way it was -- because a real pod is destroyed with every
    catalog Validation created in it.
    """

    def __init__(self, validation: DockerContainer | None = None) -> None:
        self.secrets: dict[str, dict[str, str]] = bootstrap_secrets()
        #: The Admin's ConfigMaps, seeded the way deploy/trino-dev seeds them, which Apchi
        #: reads to check that Trino was told to re-read the rules -- and the one it writes
        #: while a rollout has backends out of Trino Gateway's routing.
        self.config_maps: dict[str, dict[str, str]] = {
            "trino-config": {
                "access-control.properties": (
                    "access-control.name=file\n"
                    "security.config-file=/etc/trino/access-control/rules.json\n"
                    "security.refresh-period=1s\n"
                )
            }
        }
        self.replicas: dict[str, int] = {}
        self.image = TRINO_IMAGE
        #: What the coordinator Deployment looks like. Defaults to a spec that satisfies
        #: every precondition, so a test only describes the violation it cares about.
        self.pod_spec: dict[str, Any] = healthy_pod_spec()
        #: And the worker's, which one precondition reads as well (#184). Separate rather
        #: than the same dict: the two roles mount different volumes, and a test that
        #: described an exposed key on the coordinator by editing one spec would otherwise
        #: be describing it on both.
        self.worker_pod_spec: dict[str, Any] | None = healthy_worker_pod_spec()
        #: The fsGroup each Deployment's pods were admitted with, where a test makes it
        #: differ from the template's -- as OpenShift does, giving a pod with none its
        #: namespace's. Unset, a pod is admitted as its template says, as on Kubernetes.
        self.admitted: dict[str, list[int | None]] = {}
        #: Each Deployment's strategy, where a test sets one other than RollingUpdate.
        self.strategies: dict[str, str] = {}
        self.pods: dict[str, dict[str, Any]] = {}
        #: Every pod ever created, so a test can prove one was and that it went away.
        self.pod_history: list[str] = []
        #: What Apchi asked for, kept after deletion. `pods` and `secrets` hold only what is
        #: live, and most of what is worth asserting about a probe is true only while it
        #: exists -- which is exactly when a test cannot look.
        self.pod_manifests: dict[str, dict[str, Any]] = {}
        self.secret_history: dict[str, dict[str, str]] = {}
        #: Set by a test to make the pod report a condition waiting cannot fix.
        self.pod_problem: str | None = None
        #: Set by a test to make reading a Secret fail, which is the only way to see a
        #: caller that reports what it could not determine rather than guessing at it.
        self.secret_read_problem: str | None = None
        #: Set by a test to make the pod never reach serving, proving the timeout.
        self.pod_never_serves = False
        #: Set by a test to force exactly one Verification failure, at the worker
        #: check. One-shot on purpose: it is how a test gets an Apply to fail and the
        #: Auto Rollback that follows it to succeed, which two verifications against a
        #: permanently broken cluster could never show.
        self.report_a_missing_worker_once = False
        #: Every Rollout Apchi asked for, with the reason it gave.
        self.restarts: list[str] = []
        #: And which Deployment each was of, in the same order: a worker-only change must
        #: restart the workers and leave the coordinator, and only this can show it.
        self.restarted: list[str] = []
        #: The checksum each Deployment's pod template carries, as the last restart wrote it.
        #: Empty until Apchi restarts one, as on a fresh install.
        self.checksums: dict[str, str] = {}
        #: Annotations on each Deployment itself, which restart nothing.
        self.deployment_annotations: dict[str, dict[str, str]] = {}
        #: Set by a test to make the container behind the Cluster genuinely restart.
        self.restarts_for_real = False
        #: Set by a test to make the rollout never finish, proving the hard timeout.
        self.rollout_never_completes = False
        #: Set by a test to let the first N-1 Rollouts finish and stall every one after.
        #: How a rollback's *own* rollout is made to fail while the Apply's succeeded --
        #: a flag that stalls them all could never show the difference.
        self.stall_rollout_from: int | None = None
        #: The file mounts Apchi owns on the coordinator, keyed by the path they are at --
        #: as the pod template keys them, and because one volume may carry several files.
        self.mounts: dict[str, dict[str, str]] = {}
        #: Labels on Secrets Apchi created, so a test can prove the sweep can find them.
        self.secret_labels: dict[str, dict[str, str]] = {}
        #: What a failed probe's log says. Set by a test that makes one fail.
        self.pod_log = ""
        self._cluster: DockerContainer | None = None
        self._validation = validation
        self._baselines: dict[str, set[str]] = {}

    async def read_secret(self, name: str) -> dict[str, str]:
        if self.secret_read_problem is not None:
            raise RuntimeError(self.secret_read_problem)
        return dict(self.secrets.get(name, {}))

    async def read_secret_if_present(self, name: str) -> dict[str, str] | None:
        """Absence distinguishable from emptiness, as the real adapter has it.

        A fake folding the two together would let a caller skip creating a Secret that
        Trino then cannot mount, with every tier 1 test passing.
        """
        if name not in self.secrets:
            return None
        return dict(self.secrets[name])

    async def read_config_map(self, name: str) -> dict[str, str]:
        return dict(self.config_maps.get(name, {}))

    async def write_config_map(self, name: str, data: dict[str, str]) -> None:
        self.config_maps[name] = dict(data)

    async def delete_config_map(self, name: str) -> None:
        self.config_maps.pop(name, None)

    async def write_secret(self, name: str, data: dict[str, str]) -> None:
        self.secrets[name] = dict(data)

    async def ready_replicas(self, deployment: str) -> int:
        ready = self.replicas.get(deployment, 0)
        if self.report_a_missing_worker_once:
            self.report_a_missing_worker_once = False
            # Kubernetes says there is one more ready worker than Trino can see, which
            # is what a worker dropping out mid-Apply looks like.
            return ready + 1
        return ready

    async def deployment_image(self, deployment: str, container: str) -> str:
        return self.image

    async def deployment_strategy(self, deployment: str) -> str:
        return self.strategies.get(deployment, "RollingUpdate")

    async def deployment_pod_spec(self, deployment: str) -> dict[str, Any]:
        if _is_worker(deployment) and self.worker_pod_spec is not None:
            return self.worker_pod_spec
        return self.pod_spec

    async def deployment_pod_spec_if_present(self, deployment: str) -> dict[str, Any] | None:
        """None for a worker a test has taken away, which is how a Cluster with no worker
        Deployment is described -- the case the real adapter answers with a 404."""
        if _is_worker(deployment):
            return self.worker_pod_spec
        return self.pod_spec

    async def admitted_fs_groups(self, deployment: str) -> list[int | None]:
        if deployment in self.admitted:
            return self.admitted[deployment]
        spec = self.worker_pod_spec if _is_worker(deployment) else self.pod_spec
        return [((spec or {}).get("securityContext") or {}).get("fsGroup")]

    async def restart_deployment(self, deployment: str, reason: str, checksum: str) -> None:
        """Records the restart, and optionally performs one.

        Restarting the container for real is opt-in because it costs twenty seconds. What
        it buys is Verification polling through a coordinator that becomes unreachable and
        then serves, which is the behaviour the rollout engine exists to get right and
        which no amount of recording proves.
        """
        self.restarts.append(reason)
        self.restarted.append(deployment)
        self.checksums[deployment] = checksum
        if self.restarts_for_real and self._cluster is not None:
            self._cluster.get_wrapped_container().restart()

    async def rolled_out_checksum(self, deployment: str) -> str | None:
        return self.checksums.get(deployment)

    async def annotate_deployment(self, deployment: str, annotations: dict[str, str]) -> bool:
        if _is_worker(deployment) and self.worker_pod_spec is None:
            return False
        self.deployment_annotations.setdefault(deployment, {}).update(annotations)
        return True

    async def rollout_state(self, deployment: str) -> RolloutState:
        """Reports what Kubernetes would report.

        A rollout is complete only when every replica is *ready*, and the coordinator's
        readiness probe is Trino's own health check -- so while the restarted container is
        still initialising, Kubernetes would say one replica is unavailable. Claiming
        completion the moment a restart was requested would let Verification interrogate a
        coordinator that is still booting, which is precisely the race the rollout wait
        exists to close.
        """
        if self.rollout_never_completes:
            return RolloutState(generation=2, observed_generation=1, replicas=1)
        if self.stall_rollout_from is not None and len(self.restarts) >= self.stall_rollout_from:
            return RolloutState(generation=2, observed_generation=1, replicas=1)
        if self.restarts_for_real and self._cluster is not None and self.restarts:
            probe = Trino(url=container_url(self._cluster))
            if await probe.is_starting() is not False:
                return RolloutState(
                    generation=2, observed_generation=2, replicas=1, updated=1, unavailable=1
                )
        return RolloutState(generation=1, observed_generation=1, replicas=1, updated=1, ready=1)

    async def mount_secret_file(
        self, deployment: str, container: str, volume: str, secret: str, path: str, key: str
    ) -> None:
        """Record the mount, and put it on the pod template the way the API server would.

        Both halves are needed. `mounts` is what a test asserts against; `pod_spec` is what
        Apchi itself reads -- the preconditions. A fake that kept only `mounts` would describe
        a Cluster that does not exist, where a file Apchi had just mounted was invisible to
        Apchi.
        """
        # The mode, and the condition on it, mirror the real adapter: a credential file is
        # restricted to its group only where every pod has an fsGroup, from its template or
        # its admission, because a root-owned 0640 file with no group Trino belongs to is one
        # it cannot read.
        secret_volume: dict[str, Any] = {"secretName": secret}
        groups = await self.admitted_fs_groups(deployment)
        if groups and all(group is not None for group in groups):
            secret_volume["defaultMode"] = CREDENTIAL_FILE_MODE
        self.mounts[path] = {
            "volume": volume,
            "secret": secret,
            "key": key,
            "mode": secret_volume.get("defaultMode"),
        }
        volumes = self.pod_spec.setdefault("volumes", [])
        if not any(existing["name"] == volume for existing in volumes):
            volumes.append({"name": volume, "secret": dict(secret_volume)})
        container_spec = next(c for c in self.pod_spec["containers"] if c["name"] == container)
        mounts = container_spec.setdefault("volumeMounts", [])
        if not any(mount["mountPath"] == path for mount in mounts):
            mounts.append({"name": volume, "mountPath": path, "subPath": key, "readOnly": True})

    async def unmount_secret_files(
        self, deployment: str, container: str, volume: str, paths: Sequence[str], drop_volume: bool
    ) -> None:
        """The API server rejects a volume removed while a mount still names it, so the fake
        refuses it too: a test double that accepts what production rejects is how a bug
        reaches a real cluster."""
        for path in paths:
            self.mounts.pop(path, None)
        remaining = [p for p, mount in self.mounts.items() if mount["volume"] == volume]
        assert not (drop_volume and remaining), (
            f"volume {volume!r} dropped while {remaining} still mount it"
        )
        for container_spec in self.pod_spec["containers"]:
            container_spec["volumeMounts"] = [
                mount
                for mount in container_spec.get("volumeMounts", [])
                if mount["mountPath"] not in set(paths)
            ]
        if drop_volume:
            self.pod_spec["volumes"] = [
                existing
                for existing in self.pod_spec.get("volumes", [])
                if existing["name"] != volume
            ]

    def attach_cluster(self, container: DockerContainer) -> None:
        """The container standing in for the Cluster, so a Rollout can really restart it."""
        self._cluster = container

    def attach_validation(self, container: DockerContainer) -> None:
        """Point the stand-in validation pod at a container. Until this is called a
        pod never reports serving, which is what tests of the timeout want."""
        self._validation = container

    def _probe(self) -> Trino:
        assert self._validation is not None
        return Trino(url=container_url(self._validation))

    async def create_secret(self, name: str, data: dict[str, str], labels: dict[str, str]) -> None:
        self.secrets[name] = dict(data)
        self.secret_history[name] = dict(data)
        self.secret_labels[name] = dict(labels)

    async def delete_secret(self, name: str) -> None:
        self.secrets.pop(name, None)
        self.secret_labels.pop(name, None)

    async def delete_secrets(self, label_selector: str) -> list[str]:
        names = [
            name
            for name, labels in self.secret_labels.items()
            if label_selector in {f"{k}={v}" for k, v in labels.items()}
        ]
        for name in names:
            await self.delete_secret(name)
        return names

    async def pod_logs(self, name: str, tail: int) -> str:
        return self.pod_log

    async def create_pod(self, manifest: dict[str, Any]) -> None:
        name = manifest["metadata"]["name"]
        self.pods[name] = manifest
        self.pod_manifests[name] = manifest
        self.pod_history.append(name)
        if self._validation is not None:
            self._baselines[name] = await self._probe().catalogs()

    async def pod_state(self, name: str) -> PodState:
        if name not in self.pods:
            return PodState(phase="Missing", problem="the pod no longer exists")
        if self.pod_problem is not None:
            return PodState(phase="Pending", problem=self.pod_problem)
        if self.pod_never_serves or self._validation is None:
            return PodState(phase="Pending")
        return PodState(
            phase="Running",
            host=self._validation.get_container_host_ip(),
            port=int(self._validation.get_exposed_port(8080)),
        )

    async def delete_pod(self, name: str) -> None:
        if self.pods.pop(name, None) is None:
            return
        baseline = self._baselines.pop(name, None)
        if baseline is None:
            return
        probe = self._probe()
        for catalog in await probe.catalogs() - baseline:
            await probe.drop_catalog(catalog)

    async def delete_pods(self, label_selector: str) -> list[str]:
        names = [
            name
            for name, manifest in self.pods.items()
            if label_selector in {f"{k}={v}" for k, v in manifest["metadata"]["labels"].items()}
        ]
        for name in names:
            await self.delete_pod(name)
        return names


@pytest.fixture(scope="session")
def mongo_container() -> Iterator[MongoDbContainer]:
    """The MongoDB both tiers run against, with the open-file limit MongoDB asks for.

    **The `nofile` limit is the whole of #69.** Docker's default soft limit is 1024, and
    MongoDB's production notes ask for 64000. At 1024, mongod stops accepting connections and
    says so in its own log --

        "Error accepting new connection on local endpoint", error: "Too many open files"

    -- at which point every test blocks on a database that is up, idle, and unreachable, with
    no assertion ever failing. That is why the suite looked like it degraded: it was running
    out of descriptors, not out of memory, time or connections.

    The giveaway was visible all along in `connections.available`, which mongod derives from
    the same budget: 401 with the default limit against 25595 with this one. Sockets were only
    part of what spent them -- WiredTiger holds file handles per collection and per index, so
    the database-per-test that nothing dropped was spending them too.
    """
    limit = Ulimit(name="nofile", soft=64000, hard=64000)
    with MongoDbContainer().with_kwargs(ulimits=[limit]) as container:
        yield container


@pytest.fixture(scope="session")
def trino_cluster() -> Iterator[DockerContainer]:
    """The Trino standing in for the Cluster."""
    with _trino_container() as container:
        yield container


@pytest.fixture(scope="session")
def trino_validation() -> Iterator[DockerContainer]:
    """A second Trino, standing in for the ephemeral validation coordinator.

    Validation issues CREATE CATALOG against it; pointing it at the Cluster's
    container would create the catalog for real and corrupt the test.
    """
    with _validation_container() as container:
        yield container


@pytest.fixture
def settings(mongo_container: MongoDbContainer) -> Settings:
    # A database per test. The Configuration Candidate is a singleton per Cluster,
    # so tests sharing one database share one Candidate and leak state into each
    # other -- the same shared-mutable-state problem the design accepts for
    # Operators, which tests must not inherit.
    return Settings(
        mongo_uri=mongo_container.get_connection_url(),
        mongo_database=f"apchi_test_{uuid.uuid4().hex}",
    )


@pytest.fixture
def fake_kubernetes() -> FakeKubernetes:
    """No validation target. For tests that never run an Apply."""
    return FakeKubernetes()


@pytest.fixture
async def client(settings: Settings, fake_kubernetes: FakeKubernetes) -> AsyncIterator[AsyncClient]:
    """The primary seam, with no Trino wired.

    For tests that never reach Trino. Use `applying_client` where an Apply must run.
    """
    app = create_app(settings)
    app.state.kubernetes = fake_kubernetes
    app.state.trinos = [Trino(url="http://127.0.0.1:1")]
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="https://apchi") as http_client,
        app.router.lifespan_context(app),
    ):
        yield http_client


@pytest.fixture
async def applying_client(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> AsyncIterator[AsyncClient]:
    """The same seam, with two real Trinos behind it.

    MongoDB and Trino are real; only Kubernetes is faked. An Apply driven through
    here validates against one container and issues real DDL against the other --
    validating against the Cluster's own container would create the catalog for real
    and prove nothing.
    """
    fake_kubernetes.attach_validation(trino_validation)
    fake_kubernetes.attach_cluster(trino_cluster)
    app = create_app(settings)
    app.state.kubernetes = fake_kubernetes
    app.state.trinos = [Trino(url=container_url(trino_cluster), user=settings.trino_user)]
    baseline = await app.state.trinos[0].catalogs()
    try:
        async with (
            AsyncClient(transport=ASGITransport(app=app), base_url="https://apchi") as http_client,
            app.router.lifespan_context(app),
        ):
            yield http_client
    finally:
        # The coordinator outlives the test but its MongoDB does not, so a Catalog
        # left behind would collide with the next test's Apply.
        for name in await app.state.trinos[0].catalogs() - baseline:
            await app.state.trinos[0].drop_catalog(name)


# --- a change Trino adopts only by restarting --------------------------------------------------

#: The Operator Section whose change restarts the coordinator, for the tests about the Rollout
#: rather than about the Section: Trino reads resource-groups.properties once, at startup. It
#: was the Event Listener until that became the Admin's (#269).
RESTART_SECTION = "resource_groups"
RESTART_SECRET = "trino-resource-groups"
RESTART_VOLUME = "apchi-resource-groups"
RESTART_GROUP = "global"


async def stage_a_restart(client: Any, limit: int = 10) -> None:
    """Stage one resource group and the selector that routes every query to it."""
    created = await client.post(
        "/api/v1/resource-groups", json={"path": RESTART_GROUP, "hard_concurrency_limit": limit}
    )
    assert created.status_code == 201, created.text
    routed = await client.put(
        "/api/v1/resource-groups/selectors", json={"selectors": [{"group": RESTART_GROUP}]}
    )
    assert routed.status_code == 200, routed.text


async def change_the_restart(client: Any, limit: int = 20) -> None:
    """Edit the staged group in place, which changes the rules file Trino read at startup."""
    edited = await client.put(
        f"/api/v1/resource-groups/{RESTART_GROUP}", json={"hard_concurrency_limit": limit}
    )
    assert edited.status_code == 200, edited.text


async def unstage_the_restart(client: Any) -> None:
    """Empty the Section again: no selectors, no group, and so no files to mount."""
    cleared = await client.put("/api/v1/resource-groups/selectors", json={"selectors": []})
    assert cleared.status_code == 200, cleared.text
    removed = await client.delete(f"/api/v1/resource-groups/{RESTART_GROUP}")
    assert removed.status_code == 204, removed.text


class FakeGateway:
    """Stands in for Trino Gateway's backend API: one row per backend name, as its table has.

    `events` is shared with whatever else a test wants ordered against it -- a restart, most
    often -- so "off before the restart, on after the verification" is asserted as a sequence.
    """

    def __init__(self, backends: list[Backend] | None = None) -> None:
        self.rows: dict[str, Backend] = {b.name: b for b in backends or []}
        self.events: list[tuple[str, str]] = []
        self.pending: set[str] = set()

    async def backends(self) -> list[Backend]:
        return [b.model_copy() for b in self.rows.values()]

    async def add(self, backend: Backend) -> None:
        self.events.append(("add", backend.name))
        self.rows[backend.name] = backend.model_copy()

    async def activate(self, name: str) -> bool:
        return self._set(name, True)

    async def deactivate(self, name: str) -> bool:
        return self._set(name, False)

    async def healthy(self, name: str) -> bool:
        """PENDING for one look after activation, as until the Gateway's next check."""
        if name in self.pending:
            self.pending.discard(name)
            return False
        self.events.append(("healthy", name))
        return True

    def _set(self, name: str, active: bool) -> bool:
        self.events.append(("activate" if active else "deactivate", name))
        if name not in self.rows:
            return False
        self.rows[name] = self.rows[name].model_copy(update={"active": active})
        if active:
            self.pending.add(name)
        return True

    def active(self) -> dict[str, bool]:
        return {name: b.active for name, b in self.rows.items()}
