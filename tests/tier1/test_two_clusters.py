"""Two clusters, one configuration: the real engine, rolling each in its turn.

Both clusters are the same Trino container here. What is under test is what Apchi decides per
cluster -- which Deployments it restarts, in what order, and what it does when the second
fails -- not that two Trinos can run.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from httpx import ASGITransport, AsyncClient
from testcontainers.core.container import DockerContainer

from app.adapters.trino import Trino
from app.config import Settings, TrinoCluster
from app.main import create_app
from app.pipeline.applies import TERMINAL
from app.pipeline.checksum import VERIFIED_SNAPSHOT
from tests.conftest import FakeKubernetes, change_the_restart, container_url, stage_a_restart

A, B = "trino-a", "trino-b"


def _two(settings: Settings, url: str) -> Settings:
    return settings.model_copy(
        update={
            "clusters": [
                TrinoCluster(
                    name=name,
                    url=url,
                    coordinator_deployment_name=f"{name}-coordinator",
                    worker_deployment_name=f"{name}-worker",
                )
                for name in (A, B)
            ]
        }
    )


@asynccontextmanager
async def _running(
    settings: Settings,
    kubernetes: FakeKubernetes,
    cluster: DockerContainer,
    validation: DockerContainer,
) -> AsyncIterator[AsyncClient]:
    kubernetes.attach_validation(validation)
    two = _two(settings, container_url(cluster))
    app = create_app(two)
    app.state.kubernetes = kubernetes
    app.state.trinos = [Trino(url=member.url, user=two.trino_user) for member in two.clusters]
    baseline = await app.state.trinos[0].catalogs()
    try:
        async with (
            AsyncClient(transport=ASGITransport(app=app), base_url="https://apchi") as client,
            app.router.lifespan_context(app),
        ):
            yield client
    finally:
        for name in await app.state.trinos[0].catalogs() - baseline:
            await app.state.trinos[0].drop_catalog(name)


async def _apply(client: AsyncClient) -> dict:
    started = await client.post("/api/v1/applies")
    assert started.status_code == 202, started.json()
    deadline = asyncio.get_running_loop().time() + 120
    while asyncio.get_running_loop().time() < deadline:
        record = (await client.get(f"/api/v1/applies/{started.json()['id']}")).json()
        if record["stage"] in TERMINAL:
            return record
        await asyncio.sleep(0.05)
    raise AssertionError("the apply never settled")


def _turns(record: dict) -> list[tuple[str, str]]:
    return [(e["stage"], e["detail"]) for e in record["history"] if e["detail"] in (A, B)]


async def test_each_cluster_restarts_and_verifies_in_its_turn(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    async with _running(settings, fake_kubernetes, trino_cluster, trino_validation) as client:
        await stage_a_restart(client)
        record = await _apply(client)

        assert record["stage"] == "succeeded", record.get("failure_reason")
        assert fake_kubernetes.restarted == [f"{A}-coordinator", f"{B}-coordinator"]
        assert _turns(record) == [
            ("applying", A),
            ("rolling_out", A),
            ("verifying", A),
            ("applying", B),
            ("rolling_out", B),
            ("verifying", B),
        ]
        # Both started from the same files, and both say which Snapshot they were verified on.
        checksums = fake_kubernetes.checksums
        assert checksums[f"{A}-coordinator"] == checksums[f"{B}-coordinator"]
        for name in (A, B):
            annotations = fake_kubernetes.deployment_annotations[f"{name}-coordinator"]
            assert annotations[VERIFIED_SNAPSHOT] == str(record["snapshot"])


async def test_an_apply_with_nothing_staged_restarts_only_the_cluster_behind(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    """How a cluster an earlier Apply never reached is brought forward."""
    async with _running(settings, fake_kubernetes, trino_cluster, trino_validation) as client:
        await stage_a_restart(client)
        assert (await _apply(client))["stage"] == "succeeded"
        fake_kubernetes.checksums[f"{B}-coordinator"] = "started from something else"
        fake_kubernetes.restarted.clear()

        record = await _apply(client)

        assert record["stage"] == "succeeded", record.get("failure_reason")
        assert fake_kubernetes.restarted == [f"{B}-coordinator"]
        assert ("rolling_out", A) not in _turns(record)


async def test_the_second_cluster_failing_keeps_the_first_on_the_new_configuration(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    async with _running(settings, fake_kubernetes, trino_cluster, trino_validation) as client:
        await stage_a_restart(client)
        assert (await _apply(client))["stage"] == "succeeded"
        restarts_before = len(fake_kubernetes.restarted)
        # More workers ready than the coordinator sees: trino-b fails Verification.
        fake_kubernetes.replicas[f"{B}-worker"] = 5
        await change_the_restart(client)

        failed = await _apply(client)

        assert failed["stage"] == "failed"
        assert failed["failure_reason"].startswith(f"on cluster {B}:")
        assert failed["behind"] == [B]
        assert failed["rollback"] is None
        # Nothing was put back: trino-a was restarted once and only once, onto the new files,
        # and the Snapshot it runs was committed.
        assert fake_kubernetes.restarted[restarts_before:] == [
            f"{A}-coordinator",
            f"{B}-coordinator",
        ]
        assert failed["snapshot"] is not None
        verified = fake_kubernetes.deployment_annotations
        assert verified[f"{A}-coordinator"][VERIFIED_SNAPSHOT] == str(failed["snapshot"])
        assert verified[f"{B}-coordinator"][VERIFIED_SNAPSHOT] != str(failed["snapshot"])
        review = (await client.get("/api/v1/review")).json()
        assert review["has_changes"] is False

        # Fixed, another Apply with nothing staged verifies trino-b; it already started from
        # these files, so nothing restarts.
        fake_kubernetes.replicas.pop(f"{B}-worker")
        retried = await _apply(client)

        assert retried["stage"] == "succeeded", retried.get("failure_reason")
        assert fake_kubernetes.restarted[restarts_before + 2 :] == []
        assert verified[f"{B}-coordinator"][VERIFIED_SNAPSHOT] == str(retried["snapshot"])
