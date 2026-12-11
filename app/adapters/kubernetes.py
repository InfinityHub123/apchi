"""Kubernetes access, behind one interface.

The official client is synchronous, so every call is wrapped in a threadpool here
and nowhere else: pipeline code and route handlers stay plain async and never
mention threads. Keeping the whole surface in one protocol is also what lets the
fast test tier substitute it while MongoDB and Trino stay real.
"""

import logging
import time
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

logger = logging.getLogger(__name__)

#: Every annotation and label Apchi writes is under this prefix. Kubernetes keys a prefix to
#: keep tools from writing each other's keys on one object; `apchi.dev` is not a domain the
#: project owns, and an unprefixed key belongs to the cluster's own users.
PREFIX = "apchi/"


#: The mode for a Secret file that carries credentials.
#:
#: 0640 and not 0600, and that is not a compromise. A Secret volume's files are owned by
#: **root** whatever the container runs as -- only the group follows `fsGroup` -- so 0600
#: would be root-only and Trino, which runs as uid 1000, could not read its own private
#: keys. 0640 makes the file root-owned and group-readable, which is exactly what libpq
#: accepts for a key file: it refuses group-write, group-execute and any world bit, and
#: nothing else.
#:
#: Asking for 0600 is not even an error, it is a no-op: the kubelet ORs `roMask = 0440`
#: into every file's mode on a readOnly volume, so 0600 arrives as 0640 regardless. See
#: §13.2 for the measurements.
CREDENTIAL_FILE_MODE = 0o640

#: The `trino` user's group in the official image, verified by running `id` in it:
#: `uid=1000(trino) gid=1000(trino)`. It is the other half of the mode above -- a pod whose
#: `fsGroup` is this can read a file restricted to its group, and a pod with no `fsGroup`
#: cannot read one at all.
TRINO_GROUP = 1000


class PodState(BaseModel):
    """Enough to decide whether to keep waiting, connect, or give up.

    `problem` is set only for conditions waiting cannot fix -- an image that will
    not pull, a container that will not start. Validation fails on it immediately
    rather than burning its whole timeout.
    """

    phase: str = "Pending"
    host: str | None = None
    port: int = 8080
    problem: str | None = None


#: Container states that no amount of waiting resolves.
_HOPELESS = frozenset(
    {
        "ImagePullBackOff",
        "ErrImagePull",
        "InvalidImageName",
        "CreateContainerConfigError",
        "CreateContainerError",
        "CrashLoopBackOff",
    }
)


@runtime_checkable
class KubernetesAdapter(Protocol):
    async def deployment_image(self, deployment: str, container: str) -> str: ...

    async def deployment_pod_spec(self, deployment: str) -> dict[str, Any]: ...

    async def application(self, namespace: str, name: str) -> dict[str, Any] | None:
        """An Argo CD Application, or None when there is none by that name."""
        ...

    async def create_pod(self, manifest: dict[str, Any]) -> None: ...

    async def create_secret(
        self, name: str, data: dict[str, str], labels: dict[str, str]
    ) -> None: ...

    async def delete_secret(self, name: str) -> None: ...

    async def delete_secrets(self, label_selector: str) -> list[str]: ...

    async def pod_logs(self, name: str, tail: int) -> str: ...

    async def pod_state(self, name: str) -> PodState: ...

    async def delete_pod(self, name: str) -> None: ...

    async def delete_pods(self, label_selector: str) -> list[str]: ...


class RealKubernetes:
    """Clients are built on first use, not in the constructor.

    Loading the config eagerly would make an unreachable cluster a startup crash.
    Apchi reports that through health instead, the same choice it makes for an
    unreachable MongoDB: a pod that crashloops on a transient blip loses its logs.
    """

    def __init__(self, namespace: str = "default") -> None:
        self._namespace = namespace
        self._core_api: Any = None
        self._apps_api: Any = None
        self._custom_api: Any = None

    def _load(self) -> None:
        if self._core_api is not None:
            return
        from kubernetes import client, config

        try:
            config.load_incluster_config()
        except Exception:
            config.load_kube_config()
        self._core_api = client.CoreV1Api()
        self._apps_api = client.AppsV1Api()
        self._custom_api = client.CustomObjectsApi()

    @property
    def _core(self) -> Any:
        self._load()
        return self._core_api

    @property
    def _apps(self) -> Any:
        self._load()
        return self._apps_api

    async def application(self, namespace: str, name: str) -> dict[str, Any] | None:
        from kubernetes.client.exceptions import ApiException

        self._load()
        try:
            found: dict[str, Any] = await self._call(
                self._custom_api.get_namespaced_custom_object,
                "argoproj.io", "v1alpha1", namespace, "applications", name,
            )  # fmt: skip
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise
        return found

    async def _call(self, method: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """One API call in the threadpool, logged at DEBUG by verb, object and timing.

        Never the body, in either direction: a request or response here can be a Secret, and
        its values are base64 with no field name next to them for the redaction filter to
        recognise. The client's own debug logging prints exactly that, which is why it stays
        off and this exists.
        """
        from kubernetes.client.exceptions import ApiException

        target = _target(method.__name__, args, kwargs, self._namespace)
        started = time.monotonic()
        try:
            result = await run_in_threadpool(method, *args, **kwargs)
        except ApiException as exc:
            logger.debug(
                "kubernetes: %s %s -> %s in %dms",
                method.__name__,
                target,
                exc.status,
                _elapsed(started),
            )
            raise
        except Exception as exc:
            logger.debug(
                "kubernetes: %s %s -> %s in %dms",
                method.__name__,
                target,
                type(exc).__name__,
                _elapsed(started),
            )
            raise
        logger.debug("kubernetes: %s %s -> ok in %dms", method.__name__, target, _elapsed(started))
        return result

    async def _read(self, read: Any, name: str) -> Any:
        """One read, with "there is no such object" distinguished from a real failure.

        Only a 404 is swallowed. A 403 means Apchi's Role is wrong and a 500 means the API
        server is unwell, and reporting either as an empty object would make a Cluster look
        unconfigured rather than unreadable.
        """
        from kubernetes.client.exceptions import ApiException

        try:
            return await self._call(read, name, self._namespace)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    async def deployment_image(self, deployment: str, container: str) -> str:
        """Read from the live Deployment rather than configured separately, so the
        validation pod cannot drift from the version the Cluster actually runs."""
        dep = await self._call(self._apps.read_namespaced_deployment, deployment, self._namespace)
        for spec in dep.spec.template.spec.containers:
            if spec.name == container:
                return str(spec.image)
        raise LookupError(f"Deployment {deployment!r} has no container named {container!r}")

    async def deployment_pod_spec(self, deployment: str) -> dict[str, Any]:
        """The pod template's spec, as plain data.

        Serialised rather than handed over as client objects: the preconditions that
        read it live in `pipeline/`, which stays free of the Kubernetes client.
        """
        from kubernetes import client

        dep = await self._call(self._apps.read_namespaced_deployment, deployment, self._namespace)
        serialised = client.ApiClient().sanitize_for_serialization(dep.spec.template.spec)
        return dict(serialised)

    async def create_pod(self, manifest: dict[str, Any]) -> None:
        await self._call(self._core.create_namespaced_pod, self._namespace, manifest)

    async def create_secret(self, name: str, data: dict[str, str], labels: dict[str, str]) -> None:
        """Created rather than patched, because this one is born and dies with a pod."""
        await self._call(
            self._core.create_namespaced_secret,
            self._namespace,
            {
                "apiVersion": "v1",
                "kind": "Secret",
                "metadata": {"name": name, "labels": labels},
                "stringData": data,
            },
        )

    async def delete_secret(self, name: str) -> None:
        """Idempotent: one already gone is the outcome the caller wanted."""
        from kubernetes.client.exceptions import ApiException

        try:
            await self._call(self._core.delete_namespaced_secret, name, self._namespace)
        except ApiException as exc:
            if exc.status != 404:
                raise

    async def delete_secrets(self, label_selector: str) -> list[str]:
        secrets = await self._call(
            self._core.list_namespaced_secret, self._namespace, label_selector=label_selector
        )
        names = [secret.metadata.name for secret in secrets.items]
        for name in names:
            await self.delete_secret(name)
        return names

    async def pod_logs(self, name: str, tail: int) -> str:
        """The pod's own account of why it stopped.

        Read for one reason: when a probe refuses to start, its log is the only place the
        reason exists. Trino writes nothing to the termination-log file Kubernetes would
        otherwise surface.
        """
        from kubernetes.client.exceptions import ApiException

        try:
            # `_preload_content=False` because the client's own deserialisation of this
            # endpoint is `str(response.data)` -- a `b'...'` repr with the newlines
            # escaped, which arrives as one enormous line that no error can be picked out
            # of. Taking the raw body and decoding it is the only way to get a log back.
            # An earlier attempt at this guarded on `isinstance(logs, bytes)`, which never
            # fires: what comes back is a str that *contains* the repr.
            response = await self._call(
                self._core.read_namespaced_pod_log,
                name,
                self._namespace,
                tail_lines=tail,
                _preload_content=False,
            )
            raw = response.data
            return raw.decode(errors="replace") if isinstance(raw, bytes) else str(raw)
        except ApiException:
            return ""

    async def pod_state(self, name: str) -> PodState:
        from kubernetes.client.exceptions import ApiException

        try:
            pod = await self._call(self._core.read_namespaced_pod, name, self._namespace)
        except ApiException as exc:
            if exc.status == 404:
                return PodState(phase="Missing", problem="the pod no longer exists")
            raise

        status = pod.status
        state = PodState(phase=str(status.phase or "Pending"), host=status.pod_ip or None)
        if state.phase == "Failed":
            state.problem = str(status.reason or "the pod failed")
            return state
        for container in status.container_statuses or []:
            waiting = container.state.waiting if container.state else None
            if waiting and waiting.reason in _HOPELESS:
                state.problem = f"{waiting.reason}: {waiting.message or 'no detail'}"
        return state

    async def delete_pod(self, name: str) -> None:
        """Idempotent: a pod already gone is the outcome the caller wanted."""
        from kubernetes.client.exceptions import ApiException

        try:
            await self._call(self._core.delete_namespaced_pod, name, self._namespace)
        except ApiException as exc:
            if exc.status != 404:
                raise

    async def delete_pods(self, label_selector: str) -> list[str]:
        pods = await self._call(
            self._core.list_namespaced_pod, self._namespace, label_selector=label_selector
        )
        names = [pod.metadata.name for pod in pods.items]
        for name in names:
            await self.delete_pod(name)
        return names


def _target(verb: str, args: tuple[Any, ...], kwargs: dict[str, Any], namespace: str) -> str:
    """What a call acted on, in words: an object's name, or the selector a list used.

    A create is passed the namespace and then the whole object, so its name is read out of
    the object's metadata rather than from the arguments.
    """
    if "label_selector" in kwargs:
        return f"[{kwargs['label_selector']}]"
    if verb.startswith("create_") and len(args) >= 2 and isinstance(args[1], dict):
        return str(args[1].get("metadata", {}).get("name", "?"))
    named = [a for a in args if isinstance(a, str) and a != namespace]
    return named[0] if named else ""


def _elapsed(started: float) -> int:
    return round((time.monotonic() - started) * 1000)
