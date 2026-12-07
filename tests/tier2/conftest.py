"""Tier 2: the same HTTP API, but against a real Kubernetes cluster.

Skipped unless a cluster is reachable, so the fast suite stays runnable anywhere.
CI provides one via kind.

MongoDB still comes from testcontainers: what tier 2 adds is a real Kubernetes and
a real in-cluster Trino, not a different database.
"""

import asyncio
import base64
import json
import logging
import os
import socket
import subprocess
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from httpx import ASGITransport, AsyncClient

from app.adapters.kubernetes import ROLLED_OUT_CHECKSUM, PodState, RealKubernetes, RolloutState
from app.adapters.mongo import Mongo
from app.adapters.trino import Trino
from app.audit.events import AuditStore
from app.config import Settings
from app.main import create_app
from app.pipeline.admin_values import AdminStore

logger = logging.getLogger(__name__)

#: The wiring the chart passes Apchi for `deploy/trino-dev`, generated beside it by
#: scripts/export_trino_dev.py. Tier 2 runs Apchi with it, so Apchi renders Trino's files
#: exactly as the committed manifests have them: otherwise its first Apply would see a
#: difference in node.environment or the refresh period, and restart the coordinator for
#: nothing.
_DEV_WIRING = Path(__file__).resolve().parents[2] / "deploy" / "trino-dev.apchi.env"


def dev_wiring() -> dict[str, str]:
    """The fixture's wiring, as `APCHI_` variables."""
    wiring: dict[str, str] = {}
    for line in _DEV_WIRING.read_text().splitlines():
        if line and not line.startswith("#"):
            name, value = line.split("=", 1)
            wiring[name] = value
    return wiring


@pytest.fixture(scope="session", autouse=True)
def _apchi_wired_like_the_fixture() -> Iterator[None]:
    """Set for the session and put back after it, rather than at import: tier 1 imports this
    module to check the forwarding wrapper, and a variable set on import leaked into every
    tier 1 Settings built after it."""
    previous = {name: os.environ.get(name) for name in dev_wiring()}
    for name, value in dev_wiring().items():
        os.environ.setdefault(name, value)
    yield
    for name, value in previous.items():
        if value is None:
            os.environ.pop(name, None)
        else:
            os.environ[name] = value


COORDINATOR = "deploy/trino-coordinator"
TRINO_SERVICE = "svc/trino"
CATALOG_SEED_SECRET = "trino-catalog-seed"
ACCESS_CONTROL_SECRET = "trino-access-control"
USER_MAPPING_SECRET = "trino-user-mapping"
RESOURCE_GROUPS_SECRET = "trino-resource-groups"
CLIENT_CERTIFICATE_SECRET = "trino-client-certificates"
SERVER_CONFIG_SECRET = "trino-server-config-coordinator"
WORKER_CONFIG_SECRET = "trino-server-config-worker"
WORKER = "deploy/trino-worker"

#: The mounts Apchi adds and removes on the coordinator, by the volume that carries
#: them. What the reset has to take back off between tests.
#: Every volume Apchi adds and removes on the coordinator. The raw files volume (§14) is
#: here but not in APCHI_MOUNTS below: an Admin writes raw files at whatever paths they
#: choose, so its mount paths are read from the live Deployment rather than listed. A reset
#: that guessed would leave mounts behind for the next test to trip over.
OPTIONAL_VOLUMES = (
    "apchi-resource-groups",
    "apchi-admin-raw-files",
)

APCHI_MOUNTS = {
    "apchi-resource-groups": [
        "/etc/trino/resource-groups.json",
        "/etc/trino/resource-groups.properties",
    ],
}


def _cluster_available() -> bool:
    """Probed with kubectl rather than by constructing the adapter: the adapter now
    builds its clients lazily, so constructing one proves nothing."""
    try:
        subprocess.run(["kubectl", "cluster-info"], capture_output=True, timeout=30, check=True)
    except Exception:
        return False
    return True


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def kubectl(*args: str, timeout: float = 600, stdin: str | None = None) -> str:
    result = subprocess.run(
        ["kubectl", *args],
        input=stdin,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=True,
    )
    return result.stdout


class PortForward:
    """A kubectl port-forward that can be re-established.

    A forward attaches to whichever pod is behind the Service, so it dies with that
    pod. The restart test deliberately kills that pod, which is why this is an
    explicit object rather than a fixture that sets one up once.
    """

    def __init__(self, target: str, remote_port: int) -> None:
        self._target = target
        self._remote_port = remote_port
        self.port = free_port()
        self._process: subprocess.Popen[bytes] | None = None

    def _spawn(self) -> None:
        self._process = subprocess.Popen(
            ["kubectl", "port-forward", self._target, f"{self.port}:{self._remote_port}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

    def start(self, timeout: float = 120, await_trino: bool = True) -> None:
        """With await_trino, returns only once Trino is serving through the tunnel.
        Without it, returns as soon as the tunnel accepts a connection -- for a pod
        whose Trino is still starting and whose readiness the caller polls itself."""
        self._spawn()
        if await_trino:
            self._await_coordinator(timeout)
        else:
            self._await_tunnel(timeout)

    def _await_tunnel(self, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self._alive():
                raise AssertionError(f"port-forward to {self._target} exited")
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=2):
                    return
            except OSError:
                time.sleep(0.5)
        raise AssertionError(f"port-forward to {self._target} never accepted a connection")

    def _alive(self) -> bool:
        return self._process is not None and self._process.poll() is None

    def stop(self) -> None:
        if self._process is None:
            return
        self._process.terminate()
        try:
            self._process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self._process.kill()
        self._process = None

    def restart(self, await_trino: bool = True) -> None:
        """Keeps the same local port. Callers already hold it -- the app under test
        built its Trino adapter from it -- so moving it would strand them."""
        self.stop()
        self.start(await_trino=await_trino)

    def ensure_alive(self) -> None:
        """A forward started before the pod was listening exits on the first refused
        connection. Nothing revives it on its own, and a dead tunnel looks exactly
        like a coordinator that never served."""
        if not self._alive():
            self.restart(await_trino=False)

    def serving(self, timeout: float = 2.0) -> bool:
        """Whether Trino answers *through this tunnel*.

        Process liveness is not enough: a forward to a Service keeps running after the pod
        it chose has gone, accepting local connections and failing every stream. That looks
        exactly like a coordinator that died.
        """
        if not self._alive():
            return False
        try:
            response = httpx.get(f"http://127.0.0.1:{self.port}/v1/info", timeout=timeout)
            return response.status_code == 200 and not response.json().get("starting", True)
        except Exception:
            return False

    def _await_coordinator(self, timeout: float) -> None:
        """Ready means Trino answers, not merely that the tunnel is up: a forward to
        a starting coordinator accepts connections and then refuses queries."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self._alive():
                # kubectl exits on its own when the pod it chose is not accepting, or when
                # that pod goes away. Respawn and keep checking: returning here on the
                # strength of having respawned would hand back a tunnel nothing has
                # verified, which is how a coordinator that is serving perfectly well ends
                # up refusing Verification's first query.
                self._spawn()
                time.sleep(1)
                continue
            try:
                info = httpx.get(f"http://127.0.0.1:{self.port}/v1/info", timeout=5)
                if info.status_code == 200 and not info.json().get("starting", True):
                    return
            except Exception:
                pass
            time.sleep(1)
        raise AssertionError(f"coordinator not serving through the forward on {self.port}")


def mounted_paths(volume: str) -> list[str]:
    """Which paths a volume is mounted at on the coordinator right now.

    Read rather than listed, because the Admin raw files volume (§14) is mounted at whatever
    paths an Admin wrote -- there is no static list of them, and a reset that guessed would
    leave mounts behind for the next test to trip over.

    Filtered in Python rather than with a jsonpath `?()` predicate: kubectl's jsonpath does
    not accept one reliably across versions and fails the whole command rather than returning
    nothing, which took out every test in the file that touched this.
    """
    spec = json.loads(
        kubectl(
            "get",
            "deployment",
            "trino-coordinator",
            "-o",
            "jsonpath={.spec.template.spec.containers[0].volumeMounts}",
        )
        or "[]"
    )
    return [mount["mountPath"] for mount in spec if mount.get("name") == volume]


def _unmount_patch(volumes: list[str]) -> dict[str, Any]:
    """A strategic patch taking those volumes and their mounts off the pod template."""
    return {
        "spec": {
            "template": {
                "spec": {
                    "volumes": [{"name": volume, "$patch": "delete"} for volume in volumes],
                    "containers": [
                        {
                            "name": "trino",
                            "volumeMounts": [
                                {"mountPath": path, "$patch": "delete"}
                                for volume in volumes
                                for path in APCHI_MOUNTS.get(volume) or mounted_paths(volume)
                            ],
                        }
                    ],
                }
            }
        }
    }


def _apchi_volumes_present() -> list[str]:
    """Which of Apchi's optional volumes are on the coordinator right now.

    Checked before patching them away, because a patch that changes nothing still bumps the
    Deployment's generation and starts a rollout nobody needed. The user-mapping volume is
    not here: it is part of the manifest, because that file cannot be absent.
    """
    volumes = kubectl(
        "get",
        "deployment",
        "trino-coordinator",
        "-o",
        "jsonpath={.spec.template.spec.volumes[*].name}",
    ).split()
    return [name for name in OPTIONAL_VOLUMES if name in volumes]


def trino_selector(component: str) -> str:
    """How `deploy/trino-dev` labels a Trino pod.

    The chart's scheme, which the manifests inherited when they became generated output
    (#95). Stated once because it is a real selector -- the Deployments match on exactly
    these labels, and a stale copy of it silently selects nothing, which looks like a
    Cluster with no pods rather than like a test looking in the wrong place.
    """
    return (
        "app.kubernetes.io/name=trino,"
        "app.kubernetes.io/instance=trino,"
        f"app.kubernetes.io/component={component}"
    )


def _coordinator_pods() -> int:
    """How many coordinator pods exist, Terminating included."""
    listed = kubectl("get", "pods", "-l", trino_selector("coordinator"), "--no-headers")
    return len([line for line in listed.splitlines() if line.strip()])


async def file_appears(
    directory: str, filename: str, deployment: str = COORDINATOR, within: float = 150.0
) -> bool:
    """Polls a pod's own filesystem until the file is there.

    Read from outside the product, like the coordinator log below. Apchi cannot see the
    pod's filesystem -- which is why nothing in Apply waits for a certificate to land, and
    why a test that wants to see one arrive has to look for itself.

    The bound is the kubelet's `syncFrequency`, a minute by default, with room to spare:
    projection is normally seconds, but the worst case is what a test must tolerate.
    """
    deadline = asyncio.get_running_loop().time() + within
    while asyncio.get_running_loop().time() < deadline:
        if filename in kubectl("exec", deployment, "-c", "trino", "--", "ls", directory).split():
            return True
        await asyncio.sleep(3)
    return False


def coordinator_log(lines: int = 400) -> str:
    """The coordinator's own log.

    How Tier 2 proves a listener was adopted. Nothing functional can tell Apchi whether an
    Event Listener loaded -- its output goes to an external sink -- so the proof is read
    from outside the product rather than turned into a product capability.
    """
    return kubectl("logs", f"deploy/{'trino-coordinator'}", "-c", "trino", f"--tail={lines}")


def pod_template(deployment: str = COORDINATOR) -> dict[str, Any]:
    """The Deployment's pod template: what changes when, and only when, its pods are replaced.

    Not the Deployment's generation, which Kubernetes also bumps when the Deployment's own
    annotations change -- it copies them onto the ReplicaSets -- and every committed Apply
    writes one (#290)."""
    return dict(json.loads(kubectl("get", deployment, "-o", "json"))["spec"]["template"])


def template_checksum(deployment: str) -> str | None:
    """`deployment` in the `deploy/<name>` form `COORDINATOR` and `WORKER` are written in."""
    template = json.loads(kubectl("get", deployment, "-o", "json"))["spec"]["template"]
    value = (template["metadata"].get("annotations") or {}).get(ROLLED_OUT_CHECKSUM)
    return None if value is None else str(value)


def put_back_checksum(deployment: str, checksum: str | None) -> bool:
    """Put the pod template's checksum back to `checksum`, and wait for the rollout that is.

    A test's Apply leaves the checksum of what it delivered on the template, and putting the
    Secrets back by hand does not move it: the next test's Apply would read pods started from
    other files and restart them for nothing. Changing the template is a restart, so this is
    the restart the reset would otherwise make. False when there was nothing to put back.
    """
    if template_checksum(deployment) == checksum:
        return False
    patch = {"spec": {"template": {"metadata": {"annotations": {ROLLED_OUT_CHECKSUM: checksum}}}}}
    kubectl("patch", deployment, "--type=strategic", "-p", json.dumps(patch))
    kubectl("rollout", "status", deployment, "--timeout=600s")
    return True


def restart_coordinator() -> None:
    kubectl("rollout", "restart", COORDINATOR)
    kubectl("rollout", "status", COORDINATOR, "--timeout=600s")


def restart_workers() -> None:
    kubectl("rollout", "restart", WORKER)
    kubectl("rollout", "status", WORKER, "--timeout=600s")


#: The manifests are the baseline rather than a copy of them kept here. Two of them are
#: generated by scripts with CI drift gates, so a restated copy would be a third truth.
MANIFESTS = Path(__file__).resolve().parents[2] / "deploy" / "trino-dev"


def manifest_secrets() -> dict[str, dict[str, str]]:
    """Every Secret `deploy/trino-dev` ships, with the contents it ships."""
    secrets: dict[str, dict[str, str]] = {}
    for path in sorted(MANIFESTS.glob("*.yaml")):
        for document in yaml.safe_load_all(path.read_text()):
            if document and document.get("kind") == "Secret":
                secrets[document["metadata"]["name"]] = document.get("stringData") or {}
    return secrets


def _live_secret(name: str) -> dict[str, str] | None:
    """What the cluster holds, or None when the Secret is not there at all."""
    try:
        raw = kubectl("get", "secret", name, "-o", "json")
    except subprocess.CalledProcessError:
        return None
    data = json.loads(raw).get("data") or {}
    return {key: base64.b64decode(value).decode() for key, value in data.items()}


def _off_the_loop(coroutine_function: Callable[[], Awaitable[set[str]]]) -> set[str]:
    """Run an async call from code that may itself be inside a running event loop.

    This check is called from two places: a synchronous session fixture, which has no loop,
    and tests, which do. `asyncio.run` refuses the second, and refuses it with an exception
    this function's caller would read as "the cluster is unreachable" -- so the loop gets a
    thread of its own rather than an answer that is quietly wrong.
    """
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(lambda: asyncio.run(coroutine_function())).result()


def _live_catalogs(settings: Settings, within: float = 180.0) -> set[str] | None:
    """What the coordinator is serving, or None when it cannot be asked.

    Read through a port-forward of its own rather than the `forward` fixture: this runs once
    per session, before any test has a fixture.
    """
    # Retried, because "cannot reach Trino this second" is not the same as "the cluster is
    # wrong": a coordinator that has just been restarted has no endpoints for a moment, and
    # a port-forward to a Service with no endpoints exits rather than waiting.
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        tunnel = PortForward(TRINO_SERVICE, 8080)
        try:
            tunnel.start()
            return _off_the_loop(
                Trino(url=f"http://127.0.0.1:{tunnel.port}", user=settings.trino_user).catalogs
            )
        except Exception:
            time.sleep(5)
        finally:
            tunnel.stop()
    return None


def _divergence(settings: Settings) -> list[str]:
    """How the cluster differs from what the manifests ship.

    Every check is a comparison rather than a correction, so a cluster already at baseline
    can be left completely alone: rewriting a Secret that already matches would be free, but
    taking a mount off the coordinator costs a rollout, and paying that on every run would
    make the whole suite slower to avoid a problem it does not have.
    """
    problems = []
    for name, wanted in manifest_secrets().items():
        if _live_secret(name) != wanted:
            problems.append(f"secret {name}")
    volumes = kubectl(
        "get",
        "deployment",
        "trino-coordinator",
        "-o",
        "jsonpath={.spec.template.spec.volumes[*].name}",
    ).split()
    problems.extend(f"mount {volume}" for volume in OPTIONAL_VOLUMES if volume in volumes)
    # The manifests ship no checksum, and one left by an earlier run names files the
    # restored Secrets no longer hold.
    problems.extend(
        f"checksum on {deployment}"
        for deployment in (COORDINATOR, WORKER)
        if template_checksum(deployment) is not None
    )

    # A catalog the seed does not name is one a previous run created. The store is an
    # emptyDir reseeded at pod start, so it survives only until the coordinator restarts --
    # which means finding one is also how a half-finished run announces itself.
    seeded = {
        key.removesuffix(".properties") for key in manifest_secrets().get(CATALOG_SEED_SECRET, {})
    } | {"system"}
    serving = _live_catalogs(settings)
    if serving is None:
        problems.append("the coordinator is not serving")
    else:
        problems.extend(f"catalog {name}" for name in sorted(serving - seeded))
    return problems


def _manifest_selectors() -> dict[str, dict[str, str]]:
    """Each Deployment the manifests ship, with the selector it declares."""
    selectors: dict[str, dict[str, str]] = {}
    for path in sorted(MANIFESTS.glob("*.yaml")):
        for document in yaml.safe_load_all(path.read_text()):
            if document and document.get("kind") == "Deployment":
                selectors[document["metadata"]["name"]] = document["spec"]["selector"][
                    "matchLabels"
                ]
    return selectors


def _drop_deployments_with_a_stale_selector() -> None:
    """Delete a Deployment whose selector the manifests no longer declare.

    `spec.selector` is immutable, so `kubectl apply` cannot change it -- it fails with
    "field is immutable", and the baseline apply fails with it. CI never sees this, because
    its cluster is new every run; a developer's cluster sees it the first time the labels
    change, as a setup error that says nothing about what to do.

    It happened when deploy/trino-dev became generated output and inherited the chart's
    `app.kubernetes.io/*` labels in place of its own `app`/`component` ones (#95). Deleting
    the Deployment costs one coordinator start, which the baseline was going to wait for
    anyway.
    """
    for name, wanted in _manifest_selectors().items():
        live = kubectl(
            "get",
            "deployment",
            name,
            "-o",
            "jsonpath={.spec.selector.matchLabels}",
            "--ignore-not-found",
        ).strip()
        if not live or json.loads(live) == wanted:
            continue
        # Said out loud rather than logged: this path is unreachable in CI, so the only
        # person who ever sees it is someone whose cluster just lost a Deployment.
        print(f"deleting {name}: its selector {live} is not the {wanted} these manifests use")
        kubectl("delete", "deployment", name, "--wait=true")


def _restore_baseline(settings: Settings) -> None:
    """Put the cluster back to what the manifests ship, and prove it worked.

    Deleted and re-applied rather than patched: `kubectl apply` leaves keys it never
    applied, and those are exactly the keys a previous run added -- a catalog in the seed, a
    certificate, a rules file an Operator's grant rewrote.
    """
    workers_diverged = _live_secret(WORKER_CONFIG_SECRET) != manifest_secrets().get(
        WORKER_CONFIG_SECRET
    )
    for name in manifest_secrets():
        kubectl("delete", "secret", name, "--ignore-not-found")
    _drop_deployments_with_a_stale_selector()
    kubectl("apply", "-f", str(MANIFESTS))

    if volumes := [
        v
        for v in OPTIONAL_VOLUMES
        if v
        in kubectl(
            "get",
            "deployment",
            "trino-coordinator",
            "-o",
            "jsonpath={.spec.template.spec.volumes[*].name}",
        ).split()
    ]:
        kubectl(
            "patch",
            "deployment",
            "trino-coordinator",
            "--type=strategic",
            "-p",
            json.dumps(_unmount_patch(volumes)),
        )

    # The catalog store is an emptyDir reseeded from the Secret at pod start, so a restart
    # is what removes a catalog a previous run created -- and it is also how the coordinator
    # picks up a restored user-mapping file, which it reads once when it starts.
    if not put_back_checksum(COORDINATOR, None):
        restart_coordinator()
    # The workers read their files once at start too, so a restored Secret reaches them only
    # through a restart -- paid for only when theirs had moved.
    if not put_back_checksum(WORKER, None) and workers_diverged:
        restart_workers()

    if remaining := _divergence(settings):
        raise AssertionError(
            "the cluster could not be brought to the baseline deploy/trino-dev describes: "
            f"{', '.join(remaining)}. Running the suite against it would prove less than it "
            "claims."
        )


#: Divergence from the manifests immediately after the session's baseline restore. See
#: `baseline`, and `test_baseline.py` for the assertion that reads it.
_AT_SESSION_START: list[str] = []


def divergence_at_session_start() -> list[str]:
    """How the cluster differed from the manifests once the session had set it up."""
    return list(_AT_SESSION_START)


@pytest.fixture(scope="session", autouse=True)
def baseline(cluster: None, _apchi_wired_like_the_fixture: None) -> None:
    """Put the cluster into a known state once, before any test runs.

    The per-test reset restores what a test changed, which is not the same thing: it
    captures each Secret as it finds it at setup, so a run that dies mid-test leaves its
    mess behind and every run after it adopts that mess as its own baseline and faithfully
    preserves it. That has cost real time more than once, and CI never saw any of it --
    each shard gets a fresh kind cluster, so nothing carries over there.

    A cluster already at baseline is left completely alone, because the restore ends in a
    coordinator restart and paying that on every run would make the suite slower to avoid a
    problem it does not have.
    """
    # Its own Settings rather than the test fixture's: that one is function-scoped, and
    # nothing it overrides -- the MongoDB a test talks to -- has any bearing on the state of
    # the cluster.
    settings = Settings()
    if problems := _divergence(settings):
        logger.warning("tier 2 cluster is not at baseline: %s", ", ".join(problems))
        _restore_baseline(settings)
    # Recorded, because "the suite starts from what the manifests ship" is a property of this
    # moment and of nothing later. The per-test reset restores each Secret to how it found it
    # at setup, not to the manifest, so a test that changes one leaves it changed for the rest
    # of the shard -- and a test asserting live divergence passes or fails on which files
    # happen to share its shard. That is how this broke: adding a tier 2 file shifted the
    # positional shards and put the assertion after something that moves the catalog seed.
    _AT_SESSION_START.clear()
    _AT_SESSION_START.extend(_divergence(settings))


@pytest.fixture(scope="session")
def cluster() -> None:
    if not _cluster_available():
        pytest.skip("no Kubernetes cluster reachable; tier 2 requires kind")


@pytest.fixture(scope="session")
def real_kubernetes(cluster: None) -> RealKubernetes:
    return RealKubernetes()


class ForwardedKubernetes:
    """The real adapter, with validation pods reached through a port-forward.

    In production Apchi runs inside the cluster and talks to a validation pod by its
    pod IP. This test process runs outside, where pod IPs are not routable, so the
    host `pod_state` reports is rewritten to a local forward. It is the same
    accommodation already made to reach the Cluster's own coordinator, and it is the
    only thing adapted: the API server, the pod, its image, the kubelet's states and
    the Trino inside it are all real.
    """

    def __init__(self, real: RealKubernetes, cluster: PortForward | None = None) -> None:
        self._real = real
        #: The tunnel to the Cluster's coordinator. A Rollout kills the pod it is attached
        #: to, so the harness has to revive it -- in production Apchi reaches the
        #: coordinator through its Service, which outlives the pod.
        self._cluster = cluster
        self._forwards: dict[str, PortForward] = {}
        #: Every pod Apchi asked for, so a test can prove one was really created.
        self.created_pods: list[str] = []

    async def read_config_map(self, name: str) -> dict[str, str]:
        return await self._real.read_config_map(name)

    async def write_config_map(self, name: str, data: dict[str, str]) -> None:
        await self._real.write_config_map(name, data)

    async def delete_config_map(self, name: str) -> None:
        await self._real.delete_config_map(name)

    async def read_secret(self, name: str) -> dict[str, str]:
        return await self._real.read_secret(name)

    async def read_secret_if_present(self, name: str) -> dict[str, str] | None:
        return await self._real.read_secret_if_present(name)

    async def write_secret(self, name: str, data: dict[str, str]) -> None:
        await self._real.write_secret(name, data)

    async def ready_replicas(self, deployment: str) -> int:
        return await self._real.ready_replicas(deployment)

    async def deployment_image(self, deployment: str, container: str) -> str:
        return await self._real.deployment_image(deployment, container)

    async def deployment_strategy(self, deployment: str) -> str:
        return await self._real.deployment_strategy(deployment)

    async def deployment_pod_spec(self, deployment: str) -> dict[str, Any]:
        return await self._real.deployment_pod_spec(deployment)

    async def deployment_pod_spec_if_present(self, deployment: str) -> dict[str, Any] | None:
        return await self._real.deployment_pod_spec_if_present(deployment)

    async def admitted_fs_groups(self, deployment: str) -> list[int | None]:
        return await self._real.admitted_fs_groups(deployment)

    async def create_pod(self, manifest: dict[str, Any]) -> None:
        self.created_pods.append(manifest["metadata"]["name"])
        await self._real.create_pod(manifest)

    async def create_secret(self, name: str, data: dict[str, str], labels: dict[str, str]) -> None:
        await self._real.create_secret(name, data, labels)

    async def delete_secret(self, name: str) -> None:
        await self._real.delete_secret(name)

    async def delete_secrets(self, label_selector: str) -> list[str]:
        return await self._real.delete_secrets(label_selector)

    async def pod_logs(self, name: str, tail: int) -> str:
        return await self._real.pod_logs(name, tail)

    async def restart_deployment(self, deployment: str, reason: str, checksum: str) -> None:
        await self._real.restart_deployment(deployment, reason, checksum)

    async def rolled_out_checksum(self, deployment: str) -> str | None:
        return await self._real.rolled_out_checksum(deployment)

    async def annotate_deployment(self, deployment: str, annotations: dict[str, str]) -> bool:
        return await self._real.annotate_deployment(deployment, annotations)

    async def rollout_state(self, deployment: str) -> RolloutState:
        """Revives the Cluster tunnel while polling.

        This is the one call made repeatedly *during* a rollout, so it is where the harness
        notices its own port-forward died with the pod being replaced. Verification runs
        straight afterwards and would otherwise be told the coordinator did not respond --
        which would be the harness's fault, not the Cluster's.
        """
        state = await self._real.rollout_state(deployment)
        if self._cluster is None or not state.complete:
            return state

        unready = state.model_copy(update={"ready": 0, "unavailable": state.replicas})

        # Kubernetes calls the rollout complete while the previous pod is still
        # Terminating, and a Terminating pod still matches the Service selector -- so a
        # port-forward can be attached to one that is about to vanish. Waiting for exactly
        # one coordinator pod is what makes the tunnel's target unambiguous.
        if _coordinator_pods() != 1:
            return unready

        # Rebuilt rather than reused, so the tunnel is established *after* the rollout
        # finished and cannot be holding the pod that was replaced. Verification talks to
        # Trino before it talks to Kubernetes, so there is no later chance to fix this.
        try:
            self._cluster.restart(await_trino=True)
        except AssertionError:
            return unready
        return state

    async def mount_secret_file(
        self, deployment: str, container: str, volume: str, secret: str, path: str, key: str
    ) -> None:
        await self._real.mount_secret_file(deployment, container, volume, secret, path, key)

    async def unmount_secret_files(
        self, deployment: str, container: str, volume: str, paths: Sequence[str], drop_volume: bool
    ) -> None:
        await self._real.unmount_secret_files(deployment, container, volume, paths, drop_volume)

    async def pod_state(self, name: str) -> PodState:
        state = await self._real.pod_state(name)
        if state.host is None or state.problem is not None:
            # No point tunnelling to a pod that is already failing -- and a probe that is
            # *meant* to fail, like a listener whose brokers cannot be reached, would take
            # the forward down with it and turn a clean Validation failure into a harness
            # error.
            return state
        if name not in self._forwards:
            forward = PortForward(f"pod/{name}", state.port)
            try:
                # The pod has an address but Trino may still be starting, which the caller
                # is already polling for; wait only for the tunnel.
                forward.start(await_trino=False)
            except AssertionError:
                # The pod went away while the tunnel was being built. Report what Kubernetes
                # said and let the caller poll again; the harness failing to connect is not
                # a verdict about the Candidate.
                forward.stop()
                return state
            self._forwards[name] = forward
        else:
            try:
                self._forwards[name].ensure_alive()
            except AssertionError:
                # The same race as above, one poll later. A forward built while the pod was
                # addressable cannot be revived once the pod has gone -- and Kubernetes has
                # not necessarily reported a problem yet, which is how control reaches here
                # at all. Reviving it fails, and that is not a verdict about the Candidate
                # either.
                #
                # Unguarded, this is what a probe that is *meant* to fail looks like from
                # the outside: the AssertionError surfaces from `pod_state` in place of the
                # ValidationFailed that names the resource, and the Operator-facing failure
                # arrives with `resource: None`. Which is a harness error wearing a product
                # bug's clothes, and it cost a CI shard to tell apart (#174).
                self._forwards.pop(name).stop()
                return state
        return state.model_copy(update={"host": "127.0.0.1", "port": self._forwards[name].port})

    async def delete_pod(self, name: str) -> None:
        if (forward := self._forwards.pop(name, None)) is not None:
            forward.stop()
        await self._real.delete_pod(name)

    async def delete_pods(self, label_selector: str) -> list[str]:
        names = await self._real.delete_pods(label_selector)
        for name in names:
            if (forward := self._forwards.pop(name, None)) is not None:
                forward.stop()
        return names

    def shutdown(self) -> None:
        for forward in self._forwards.values():
            forward.stop()
        self._forwards.clear()


@pytest.fixture
async def cluster_state(
    real_kubernetes: RealKubernetes, forward: PortForward, settings: Settings
) -> AsyncIterator[None]:
    """Puts the shared cluster back after each test: the Secrets Apchi writes, the Admin
    values it reads, and any catalog left behind.

    One fixture owns the whole reset because the order matters. The access-control
    Secret has to go back *before* stray catalogs are dropped: Apply delivers the rules
    as its first step, generated from the Trino identity Apchi is configured with, so a
    test that runs Apchi under a different identity to force a failure also revokes the
    real one's `owner` -- and the cleanup would then be denied its own DROP CATALOG.
    """
    # Admin values outlive an Apply by design (invariant 2), which makes them exactly the
    # kind of thing one test can leave behind for every test after it. A posture left closed
    # would deny identities in unrelated tests, and the failure would look like anything but
    # its cause.
    mongo = Mongo(settings)
    admin = AdminStore(mongo.database, AuditStore(mongo.database))
    admin_before = await admin.load()

    secrets = (
        CATALOG_SEED_SECRET,
        ACCESS_CONTROL_SECRET,
        USER_MAPPING_SECRET,
        RESOURCE_GROUPS_SECRET,
        CLIENT_CERTIFICATE_SECRET,
        SERVER_CONFIG_SECRET,
        WORKER_CONFIG_SECRET,
    )
    originals = {name: await real_kubernetes.read_secret(name) for name in secrets}
    checksums = {deployment: template_checksum(deployment) for deployment in (COORDINATOR, WORKER)}

    def cluster() -> Trino:
        return Trino(url=f"http://127.0.0.1:{forward.port}", user=settings.trino_user)

    baseline = await cluster().catalogs()
    try:
        yield
    finally:
        await admin.save(admin_before)
        await mongo.close()
        # Both are rule files the running coordinator will not pick up again on its own:
        # the access-control rules only on their refresh timer, the user-mapping rules never
        # -- UserMapping parses them when the authenticator is built. Either one changed
        # means the pod has to go.
        changed_rules = False
        # And Trino's own files (ADR-0010), which the coordinator reads once at start: a test
        # that applied a property leaves a coordinator running it until it restarts.
        for name in (ACCESS_CONTROL_SECRET, USER_MAPPING_SECRET, SERVER_CONFIG_SECRET):
            if await real_kubernetes.read_secret(name) != originals[name]:
                changed_rules = True
        # The workers' files the same way: a worker reads them once at start, so a test that
        # applied a worker property leaves workers running it until they restart.
        changed_workers = (
            await real_kubernetes.read_secret(WORKER_CONFIG_SECRET)
            != originals[WORKER_CONFIG_SECRET]
        )
        for name, content in originals.items():
            await real_kubernetes.write_secret(name, content)
        if not put_back_checksum(WORKER, checksums[WORKER]) and changed_workers:
            restart_workers()
        # Apchi mounts its own volumes on the coordinator for resource groups and raw files.
        # Left behind, the next test inherits configuration it never asked for.
        #
        # Removing it changes the pod template, which starts a rollout -- so this waits for
        # it. Leaving a rollout in flight was the whole bug: the next test began while the
        # coordinator was being replaced, its port-forward attached to a pod on its way out,
        # and its very first Trino call was refused long before it reached a rollout of its
        # own.
        if volumes := _apchi_volumes_present():
            patch = {
                "spec": {
                    "template": {
                        "spec": {
                            "volumes": [{"name": volume, "$patch": "delete"} for volume in volumes],
                            "containers": [
                                {
                                    "name": "trino",
                                    "volumeMounts": [
                                        {"mountPath": path, "$patch": "delete"}
                                        for volume in volumes
                                        for path in APCHI_MOUNTS.get(volume)
                                        or mounted_paths(volume)
                                    ],
                                }
                            ],
                        }
                    }
                }
            }
            kubectl(
                "patch",
                "deployment",
                "trino-coordinator",
                "--type=strategic",
                "-p",
                json.dumps(patch),
            )
            kubectl("rollout", "status", COORDINATOR, "--timeout=600s")
            forward.restart()

        if put_back_checksum(COORDINATOR, checksums[COORDINATOR]):
            forward.restart()
        elif changed_rules:
            # Writing the Secret back is not enough. Trino re-reads the rules on its own
            # security.refresh-period, and the kubelet takes up to its syncFrequency to
            # project the change -- the two delays of §7.5, adding up to longer than the
            # next test waits. A restart is slower but certain, and the forward dies with
            # the pod it was attached to.
            restart_coordinator()
            forward.restart()
        for name in await cluster().catalogs() - baseline:
            await cluster().drop_catalog(name)


@pytest.fixture
def forward(cluster: None) -> Iterator[PortForward]:
    tunnel = PortForward(TRINO_SERVICE, 8080)
    tunnel.start()
    try:
        yield tunnel
    finally:
        tunnel.stop()


@pytest.fixture
def forwarded_kubernetes(
    real_kubernetes: RealKubernetes, forward: PortForward
) -> ForwardedKubernetes:
    return ForwardedKubernetes(real_kubernetes, cluster=forward)


@asynccontextmanager
async def running_apchi(
    settings: Settings,
    kubernetes: ForwardedKubernetes,
    forward: PortForward,
) -> AsyncIterator[AsyncClient]:
    """Apchi over a real cluster, with settings of the test's choosing.

    Used where a test needs a second Apchi differing only in configuration -- a
    different Trino identity, a Verification that cannot pass -- against the same
    cluster and the same MongoDB.
    """
    app = create_app(settings)
    app.state.kubernetes = kubernetes
    app.state.trinos = [Trino(url=f"http://127.0.0.1:{forward.port}", user=settings.trino_user)]
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="https://apchi") as client,
        app.router.lifespan_context(app),
    ):
        yield client


@pytest.fixture
async def e2e_client(
    settings: Settings,
    forwarded_kubernetes: ForwardedKubernetes,
    forward: PortForward,
    cluster_state: None,
) -> AsyncIterator[AsyncClient]:
    """The primary seam with nothing faked behind it.

    Same app, same routes, same pipeline as tier 1 -- the only difference is that
    Kubernetes and Trino are real, so an Apply changes a live cluster.
    """
    kubernetes = forwarded_kubernetes
    app = create_app(settings)
    app.state.kubernetes = kubernetes
    app.state.trinos = [Trino(url=f"http://127.0.0.1:{forward.port}", user=settings.trino_user)]
    try:
        async with (
            AsyncClient(transport=ASGITransport(app=app), base_url="https://apchi") as http_client,
            app.router.lifespan_context(app),
        ):
            yield http_client
    finally:
        # Catalogs are cleaned up by cluster_state, which tears down after this and can
        # do it with the real identity's rules back in force.
        kubernetes.shutdown()
