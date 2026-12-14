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
from app.config import Settings
from app.git.forgejo import Forgejo
from app.main import create_app
from app.repo import Repo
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
#: A file Apchi writes as given, for tests about the repository rather than about a file.
DOC = "resource-groups/resource-groups.json"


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
        # Nothing runs a pipeline here unless a test posts its check.
        pipeline_start_seconds=2,
    )


def repo_for(settings: Settings, folder: str = "", values_file: str = "values.yaml") -> Repo:
    assert settings.git_url and settings.git_repository and settings.git_token
    assert settings.vault_url
    return Repo(
        Forgejo(settings.git_url, settings.git_repository, settings.git_token),
        Vault(
            settings.vault_url,
            settings.vault_mount,
            settings.vault_prefix,
            token=settings.vault_token,
        ),
        folder=folder,
        values_file=values_file,
    )


def trino_rows(container: DockerContainer, sql: str) -> list[str]:
    import trino

    connection = trino.dbapi.connect(host=container_url(container, 8080), user="test")
    try:
        cursor = connection.cursor()
        cursor.execute(sql)
        return [str(row[0]) for row in cursor.fetchall()]
    finally:
        connection.close()


class FakeKubernetes:
    """Stands in for the Kubernetes adapter. The validation probe is a Trino container: a pod
    "created" here hands back that container's address, and deleting it drops every catalog
    created since, as a real pod takes them with it. ConfigMaps are a dict."""

    def __init__(self, validation: DockerContainer | None = None) -> None:
        self.pods: dict[str, dict[str, Any]] = {}
        self.secrets: dict[str, dict[str, str]] = {}
        self.labels: dict[str, dict[str, str]] = {}
        self.config_maps: dict[str, dict[str, str]] = {}
        #: Set by a test to make the pod report a condition waiting cannot fix.
        self.pod_problem: str | None = None
        #: What a failed probe's log says.
        self.pod_log = ""
        self._validation = validation
        self._baselines: dict[str, set[str]] = {}

    def attach_validation(self, container: DockerContainer) -> None:
        self._validation = container

    async def create_pod(self, manifest: dict[str, Any]) -> None:
        name = manifest["metadata"]["name"]
        self.pods[name] = manifest
        self.labels[name] = manifest["metadata"]["labels"]
        if self._validation is not None:
            self._baselines[name] = set(trino_rows(self._validation, "SHOW CATALOGS"))

    async def pod_state(self, name: str) -> PodState:
        if name not in self.pods:
            return PodState(phase="Missing", problem="the pod no longer exists")
        if self.pod_problem is not None:
            return PodState(phase="Pending", problem=self.pod_problem)
        if self._validation is None:
            return PodState(phase="Pending")
        return PodState(
            phase="Running",
            host=self._validation.get_container_host_ip(),
            port=int(self._validation.get_exposed_port(8080)),
        )

    async def pod_logs(self, name: str, tail: int) -> str:
        return self.pod_log

    async def create_secret(self, name: str, data: dict[str, str], labels: dict[str, str]) -> None:
        self.secrets[name] = dict(data)
        self.labels[name] = dict(labels)

    async def delete(self, label_selector: str) -> list[str]:
        wanted = dict(part.split("=") for part in label_selector.split(","))
        names = [n for n, labels in self.labels.items() if wanted.items() <= labels.items()]
        for name in names:
            self.labels.pop(name)
            self.secrets.pop(name, None)
            if self.pods.pop(name, None) is not None and self._validation is not None:
                for catalog in set(
                    trino_rows(self._validation, "SHOW CATALOGS")
                ) - self._baselines.pop(name):
                    trino_rows(self._validation, f'DROP CATALOG "{catalog}"')
        return names

    async def config_map(self, name: str) -> dict[str, str] | None:
        found = self.config_maps.get(name)
        return None if found is None else dict(found)

    async def set_config_map(self, name: str, data: dict[str, str]) -> None:
        self.config_maps[name] = dict(data)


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


def check(settings: Settings, sha: str, state: str) -> None:
    """Post a commit's check, as the merge request's pipeline does."""
    response = httpx.post(
        f"{settings.git_url}/api/v1/repos/{settings.git_repository}/statuses/{sha}",
        headers={"Authorization": f"token {settings.git_token}"},
        json={"state": state, "context": "validate", "target_url": "https://ci.invalid/1"},
    )
    response.raise_for_status()


async def merged(settings: Settings, repo: Repo, files: dict[str, str | None]) -> str | None:
    """Commit `files`, pass the pipeline and auto-merge them, as an Apply does; return the change
    id the client's values carry on `main` afterwards."""
    await repo.save(await repo.load(), files)
    request = await repo.submit()
    assert request is not None
    (before,) = await repo.git.history(repo.main, 1)
    await repo.git.auto_merge(request, "Apply")
    check(settings, request.head, "success")
    await until_moved(repo, before.sha)
    return await repo.change_at(repo.main)


async def until_moved(repo: Repo, before: str | None, timeout: float = 30.0) -> None:
    """Wait for the provider to merge in the background. Read from the commit history, which
    the tests read next: Forgejo's branch record can move before it."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while (await repo.git.history(repo.main, 1))[0].sha == before:
        if loop.time() > deadline:
            raise AssertionError("the merge request was not merged")
        await asyncio.sleep(0.5)
