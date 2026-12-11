"""Test harness.

Tier 1 drives the HTTP API against a real Forgejo, a real Vault and a real Trino standing in for
the validation probe. Only Kubernetes is faked.
"""

import asyncio
import re
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import HttpWaitStrategy, LogMessageWaitStrategy

from app.adapters.kubernetes import PodState
from app.adapters.trino import Trino
from app.config import Settings
from app.git.forgejo import Forgejo
from app.main import create_app
from app.store import Store
from app.vault import Vault

# Pinned to the image the official chart runs, so a Trino upgrade breaks CI rather than production.
TRINO_IMAGE = "trinodb/trino:484"
FORGEJO_IMAGE = "codeberg.org/forgejo/forgejo:11.0.6"
VAULT_IMAGE = "hashicorp/vault:1.19.5"

#: The image's own command, after removing its example catalogs, so the probe holds exactly
#: what the configuration declares -- as the validation pod does with an empty volume.
_VALIDATION_PROBE = (
    "rm -f /etc/trino/catalog/*.properties && exec /usr/lib/trino/bin/launcher run "
    "--etc-dir /etc/trino"
)

FORGEJO_USER = "apchi"
FORGEJO_PASSWORD = "apchi-tier-1"
VAULT_TOKEN = "tier-1"


def container_url(container: DockerContainer, port: int) -> str:
    return f"http://{container.get_container_host_ip()}:{int(container.get_exposed_port(port))}"


@pytest.fixture(scope="session")
def trino_validation() -> Iterator[DockerContainer]:
    """A Trino standing in for the ephemeral validation coordinator."""
    container = (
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
    with container:
        yield container


@pytest.fixture(scope="session")
def forgejo() -> Iterator[tuple[str, str]]:
    """A Forgejo with one user, and that user's API token."""
    container = (
        DockerContainer(FORGEJO_IMAGE)
        .with_exposed_ports(3000)
        .with_env("FORGEJO__security__INSTALL_LOCK", "true")
        .with_env("FORGEJO__database__DB_TYPE", "sqlite3")
        .waiting_for(HttpWaitStrategy(3000, "/api/v1/version").with_startup_timeout(120))
    )
    with container:
        created = container.get_wrapped_container().exec_run(
            [
                "forgejo", "admin", "user", "create", "--username", FORGEJO_USER,
                "--password", FORGEJO_PASSWORD, "--email", "apchi@example.invalid", "--admin",
                "--must-change-password=false",
            ],
            user="git",
        )  # fmt: skip
        assert created.exit_code == 0, created.output
        url = container_url(container, 3000)
        response = httpx.post(
            f"{url}/api/v1/users/{FORGEJO_USER}/tokens",
            auth=(FORGEJO_USER, FORGEJO_PASSWORD),
            json={"name": "tier-1", "scopes": ["all"]},
        )
        response.raise_for_status()
        yield url, response.json()["sha1"]


@pytest.fixture(scope="session")
def vault_url() -> Iterator[str]:
    """Vault in dev mode, whose `secret/` mount is KV version 2."""
    container = (
        DockerContainer(VAULT_IMAGE)
        .with_exposed_ports(8200)
        .with_env("VAULT_DEV_ROOT_TOKEN_ID", VAULT_TOKEN)
        .waiting_for(HttpWaitStrategy(8200, "/v1/sys/health").with_startup_timeout(60))
    )
    with container:
        yield container_url(container, 8200)


@pytest.fixture
def repository(forgejo: tuple[str, str]) -> str:
    """A fresh repository per test, so no test sees another's configuration."""
    url, token = forgejo
    name = f"config-{uuid.uuid4().hex[:12]}"
    response = httpx.post(
        f"{url}/api/v1/user/repos",
        headers={"Authorization": f"token {token}"},
        json={"name": name, "auto_init": True, "default_branch": "main"},
    )
    response.raise_for_status()
    return f"{FORGEJO_USER}/{name}"


@pytest.fixture
def settings(forgejo: tuple[str, str], vault_url: str, repository: str) -> Settings:
    url, token = forgejo
    return Settings(
        git_provider="forgejo",
        git_url=url,
        git_repository=repository,
        git_token=token,
        vault_url=vault_url,
        vault_mount="secret",
        # A Vault path per test, as the repository is per test.
        vault_prefix=f"tier-1/{repository}",
        vault_token=VAULT_TOKEN,
        # Tests drive the watcher themselves.
        watch_seconds=0,
    )


def store_for(settings: Settings) -> Store:
    assert settings.git_url and settings.git_repository and settings.git_token
    assert settings.vault_url
    return Store(
        Forgejo(settings.git_url, settings.git_repository, settings.git_token),
        Vault(
            settings.vault_url,
            settings.vault_mount,
            settings.vault_prefix,
            token=settings.vault_token,
        ),
    )


class FakeKubernetes:
    """Stands in for the Kubernetes adapter. The validation pod is a Trino container: a pod
    "created" here hands back that container's address, and deleting it drops every catalog
    created since, as a real pod takes them with it."""

    def __init__(self, validation: DockerContainer | None = None) -> None:
        self.image = TRINO_IMAGE
        self.pod_spec: dict[str, Any] = {"containers": [{"name": "trino", "image": TRINO_IMAGE}]}
        self.pods: dict[str, dict[str, Any]] = {}
        self.pod_history: list[str] = []
        self.pod_manifests: dict[str, dict[str, Any]] = {}
        self.secrets: dict[str, dict[str, str]] = {}
        self.secret_history: dict[str, dict[str, str]] = {}
        self.secret_labels: dict[str, dict[str, str]] = {}
        #: Set by a test to make the pod report a condition waiting cannot fix.
        self.pod_problem: str | None = None
        #: Set by a test to make the pod never reach serving, proving the timeout.
        self.pod_never_serves = False
        #: What a failed probe's log says.
        self.pod_log = ""
        self._validation = validation
        self._baselines: dict[str, set[str]] = {}
        #: Argo CD Applications by name, as a test describes them.
        self.applications: dict[str, dict[str, Any]] = {}

    def attach_validation(self, container: DockerContainer) -> None:
        self._validation = container

    def _probe(self) -> Trino:
        assert self._validation is not None
        return Trino(url=container_url(self._validation, 8080))

    async def deployment_image(self, deployment: str, container: str) -> str:
        return self.image

    async def deployment_pod_spec(self, deployment: str) -> dict[str, Any]:
        return self.pod_spec

    async def application(self, namespace: str, name: str) -> dict[str, Any] | None:
        return self.applications.get(name)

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
            await probe.run(f'DROP CATALOG "{catalog}"')

    async def delete_pods(self, label_selector: str) -> list[str]:
        names = [
            name
            for name, manifest in self.pods.items()
            if label_selector in {f"{k}={v}" for k, v in manifest["metadata"]["labels"].items()}
        ]
        for name in names:
            await self.delete_pod(name)
        return names


@pytest.fixture
def fake_kubernetes() -> FakeKubernetes:
    return FakeKubernetes()


@pytest.fixture
async def client(settings: Settings, fake_kubernetes: FakeKubernetes) -> AsyncIterator[AsyncClient]:
    """The API, with no validation target. For tests that never run an Apply."""
    app = create_app(settings)
    app.state.kubernetes = fake_kubernetes
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="https://apchi") as http_client,
        app.router.lifespan_context(app),
    ):
        yield http_client


@pytest.fixture
async def applying_client(
    settings: Settings, fake_kubernetes: FakeKubernetes, trino_validation: DockerContainer
) -> AsyncIterator[AsyncClient]:
    """The API with a real Trino behind the validation pod, so an Apply validates."""
    fake_kubernetes.attach_validation(trino_validation)
    app = create_app(settings)
    app.state.kubernetes = fake_kubernetes
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="https://apchi") as http_client,
        app.router.lifespan_context(app),
    ):
        yield http_client


async def applied(client: AsyncClient, timeout: float = 240.0) -> dict[str, Any]:
    """Start an Apply and wait for its verdict."""
    started = await client.post("/api/v1/apply")
    assert started.status_code == 202, started.text
    return await finished(client, timeout)


async def finished(client: AsyncClient, timeout: float = 240.0) -> dict[str, Any]:
    """Wait for the running Apply's verdict."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        status = (await client.get("/api/v1/apply")).json()
        if status["state"] != "pending":
            return dict(status)
        await asyncio.sleep(1)
    raise AssertionError("the Apply did not finish")


async def validated(client: AsyncClient, timeout: float = 240.0) -> dict[str, Any]:
    """Apply, reported as a validation verdict: `passed` or `failed`, with what was found."""
    verdict = await applied(client, timeout)
    return {
        "outcome": "passed" if verdict["state"] == "success" else "failed",
        "failures": verdict["failures"],
        "warnings": verdict["warnings"],
    }


async def apply_record(client: AsyncClient, timeout: float = 240.0) -> dict[str, Any]:
    """Apply, reported as `succeeded` or `failed` with the reason in one line."""
    verdict = await applied(client, timeout)
    return {
        "stage": "succeeded" if verdict["state"] == "success" else "failed",
        "failure_reason": "; ".join(
            "/".join(p for p in (f.get("section"), f.get("resource")) if p) + ": " + f["reason"]
            for f in verdict["failures"]
        ),
        "warnings": verdict["warnings"],
    }
