"""Validating and applying the Certificate Mapping Pattern.

A rule list Trino will not parse is a pod that will not start, so Validation proves the
pattern against the ephemeral coordinator before the Cluster is touched. That only works if
the probe is configured to *read* the file, which the image is not: the probe's
config.properties is generated for exactly this reason.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from httpx import ASGITransport, AsyncClient
from testcontainers.core.container import DockerContainer

from app.adapters.trino import Trino
from app.config import Settings
from app.main import create_app
from app.sections.certificate_mapping.generator import FILE_KEY, MOUNT_PATH
from tests.conftest import FakeKubernetes, container_url
from tests.conftest import validated as _validation

PATTERN = {"pattern": "(.*)@example\\.com", "user": "$1", "case": "lower"}


@asynccontextmanager
async def _running(
    settings: Settings,
    kubernetes: FakeKubernetes,
    cluster: DockerContainer,
    validation: DockerContainer,
) -> AsyncIterator[AsyncClient]:
    kubernetes.attach_validation(validation)
    kubernetes.attach_cluster(cluster)
    app = create_app(settings)
    app.state.kubernetes = kubernetes
    app.state.trinos = [Trino(url=container_url(cluster), user=settings.trino_user)]
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="https://apchi") as client,
        app.router.lifespan_context(app),
    ):
        yield client


def _pod(kubernetes: FakeKubernetes) -> dict:
    return kubernetes.pod_manifests[kubernetes.pod_history[-1]]


def _probe_files(kubernetes: FakeKubernetes) -> dict[str, str]:
    return kubernetes.secret_history[kubernetes.pod_history[-1]]


async def test_the_probe_is_told_to_read_the_mapping_file(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    """The image sets no user-mapping property, so a file mounted into a stock probe would
    be a file nothing reads -- and every pattern would pass."""
    await applying_client.put("/api/v1/certificate-mapping", json=PATTERN)

    verdict = await _validation(applying_client)

    assert verdict["outcome"] == "passed", verdict["failures"]
    mounts = {
        m["mountPath"]: m.get("subPath")
        for m in _pod(fake_kubernetes)["spec"]["containers"][0]["volumeMounts"]
    }
    assert mounts[MOUNT_PATH] == FILE_KEY
    config = _probe_files(fake_kubernetes)["config.properties"]
    assert f"http-server.authentication.insecure.user-mapping.file={MOUNT_PATH}" in config


async def test_the_probe_keeps_the_configuration_the_image_ships(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    """Replacing config.properties means owning everything that was in it."""
    await applying_client.put("/api/v1/certificate-mapping", json=PATTERN)

    await _validation(applying_client)

    config = _probe_files(fake_kubernetes)["config.properties"]
    assert "coordinator=true" in config
    assert "node-scheduler.include-coordinator=true" in config
    assert "catalog.management=${ENV:CATALOG_MANAGEMENT}" in config


async def test_the_probe_file_puts_apchis_own_rule_first(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    """First match wins, so a pattern that would otherwise swallow Apchi's own principal
    cannot: the same protection §8 gives the verification identity."""
    await applying_client.put("/api/v1/certificate-mapping", json=PATTERN)

    await _validation(applying_client)

    delivered = _probe_files(fake_kubernetes)[FILE_KEY]
    assert delivered.index('"^apchi$"') < delivered.index('"(.*)@example')
    assert '"case": "lower"' in delivered
