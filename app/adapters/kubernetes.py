"""Kubernetes, in Apchi's own namespace: the validation probe, and delivery's status.

The official client is synchronous, so every call is wrapped in a threadpool here and nowhere
else.
"""

import logging
import time
from collections.abc import Callable
from typing import Any, Protocol, runtime_checkable

from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel

logger = logging.getLogger(__name__)

#: The mode for a Secret file that carries credentials. A Secret volume's files belong to root
#: whatever the container runs as, and only the group follows `fsGroup`, so 0640 is what lets
#: Trino read its own keys. libpq accepts a group-readable key.
CREDENTIAL_FILE_MODE = 0o640
#: The `trino` user's group in the official image.
TRINO_GROUP = 1000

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


class PodState(BaseModel):
    phase: str = "Pending"
    host: str | None = None
    port: int = 8080
    #: Set only for a state waiting cannot fix, so validation fails at once.
    problem: str | None = None


@runtime_checkable
class KubernetesAdapter(Protocol):
    async def pod_spec(self, cluster: str) -> dict[str, Any]:
        """A cluster's coordinator pod template, so the probe runs what the cluster runs."""
        ...

    async def create_pod(self, manifest: dict[str, Any]) -> None: ...

    async def pod_state(self, name: str) -> PodState: ...

    async def pod_logs(self, name: str, tail: int) -> str: ...

    async def create_secret(
        self, name: str, data: dict[str, str], labels: dict[str, str]
    ) -> None: ...

    async def delete(self, label_selector: str) -> list[str]:
        """Delete the pods and Secrets with these labels, and name them."""
        ...

    async def config_map(self, name: str) -> dict[str, str] | None: ...

    async def set_config_map(self, name: str, data: dict[str, str]) -> None: ...


class RealKubernetes:
    """The client is built on first use, so an unreachable cluster is not a startup crash."""

    def __init__(self, namespace: str) -> None:
        self._namespace = namespace
        self._core_api: Any = None
        self._apps_api: Any = None

    def _load(self) -> None:
        if self._core_api is not None:
            return
        from kubernetes import client, config
        from kubernetes.config.config_exception import ConfigException

        try:
            config.load_incluster_config()
        except ConfigException:
            config.load_kube_config()
        self._core_api = client.CoreV1Api()
        self._apps_api = client.AppsV1Api()

    async def _call(self, method: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        """One call, logged at DEBUG by name and timing. Never the body: it can be a Secret,
        base64 with no field name for redaction to recognise."""
        started = time.monotonic()
        try:
            return await run_in_threadpool(method, *args, **kwargs)
        finally:
            elapsed = round((time.monotonic() - started) * 1000)
            logger.debug("kubernetes: %s in %dms", method.__name__, elapsed)

    def _core(self) -> Any:
        self._load()
        return self._core_api

    async def _missing_is_none(self, method: Callable[..., Any], *args: Any) -> Any:
        from kubernetes.client.exceptions import ApiException

        try:
            return await self._call(method, *args)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

    async def pod_spec(self, cluster: str) -> dict[str, Any]:
        """Found by the official chart's labels, since its names depend on the release."""
        from kubernetes import client

        self._load()
        found = await self._call(
            self._apps_api.list_namespaced_deployment,
            self._namespace,
            label_selector=f"app.kubernetes.io/instance={cluster},"
            "app.kubernetes.io/component=coordinator",
        )
        if not found.items:
            raise LookupError(f"cluster {cluster!r} has no coordinator Deployment here")
        spec = found.items[0].spec.template.spec
        return dict(client.ApiClient().sanitize_for_serialization(spec))

    async def create_pod(self, manifest: dict[str, Any]) -> None:
        await self._call(self._core().create_namespaced_pod, self._namespace, manifest)

    async def pod_state(self, name: str) -> PodState:
        pod = await self._missing_is_none(self._core().read_namespaced_pod, name, self._namespace)
        if pod is None:
            return PodState(phase="Missing", problem="the pod no longer exists")
        status = pod.status
        state = PodState(phase=str(status.phase or "Pending"), host=status.pod_ip or None)
        if state.phase == "Failed":
            state.problem = str(status.reason or "the pod failed")
        for container in status.container_statuses or []:
            waiting = container.state.waiting if container.state else None
            if waiting and waiting.reason in _HOPELESS:
                state.problem = f"{waiting.reason}: {waiting.message or 'no detail'}"
        return state

    async def pod_logs(self, name: str, tail: int) -> str:
        # Raw, because the client's own decoding returns a `b'...'` repr on one line.
        response = await self._missing_is_none(
            lambda: self._core().read_namespaced_pod_log(
                name, self._namespace, tail_lines=tail, _preload_content=False
            )
        )
        return "" if response is None else response.data.decode(errors="replace")

    async def create_secret(self, name: str, data: dict[str, str], labels: dict[str, str]) -> None:
        body = {"metadata": {"name": name, "labels": labels}, "stringData": data}
        await self._call(self._core().create_namespaced_secret, self._namespace, body)

    async def delete(self, label_selector: str) -> list[str]:
        core = self._core()
        deleted: list[str] = []
        for listing, remove in (
            (core.list_namespaced_pod, core.delete_namespaced_pod),
            (core.list_namespaced_secret, core.delete_namespaced_secret),
        ):
            found = await self._call(listing, self._namespace, label_selector=label_selector)
            for item in found.items:
                await self._missing_is_none(remove, item.metadata.name, self._namespace)
                deleted.append(item.metadata.name)
        return deleted

    async def config_map(self, name: str) -> dict[str, str] | None:
        found = await self._missing_is_none(
            self._core().read_namespaced_config_map, name, self._namespace
        )
        return None if found is None else dict(found.data or {})

    async def set_config_map(self, name: str, data: dict[str, str]) -> None:
        body = {"metadata": {"name": name}, "data": data}
        if await self.config_map(name) is None:
            await self._call(self._core().create_namespaced_config_map, self._namespace, body)
        else:
            await self._call(
                self._core().replace_namespaced_config_map, name, self._namespace, body
            )
