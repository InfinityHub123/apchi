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
        # And the record carries how Verification's checks came out, on the cluster verified
        # last.
        assert record["verification"], record
        assert record["verification_cluster"] == B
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


def _breaks_on_new_files(fake: FakeKubernetes, deployment: str, worker: str) -> None:
    """`deployment` fails Verification while its pods carry a checksum other than the one they
    had when this was called: broken by the new configuration, healthy on the old."""
    healthy = fake.checksums[deployment]
    ready = fake.ready_replicas

    async def replicas(name: str) -> int:
        if name == worker and fake.checksums.get(deployment) != healthy:
            return 5  # more workers ready than the coordinator sees
        return await ready(name)

    fake.ready_replicas = replicas  # type: ignore[method-assign]


async def test_the_second_cluster_failing_twice_puts_both_back(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    async with _running(settings, fake_kubernetes, trino_cluster, trino_validation) as client:
        await stage_a_restart(client)
        assert (await _apply(client))["stage"] == "succeeded"
        before = dict(fake_kubernetes.checksums)
        restarts_before = len(fake_kubernetes.restarted)
        _breaks_on_new_files(fake_kubernetes, f"{B}-coordinator", f"{B}-worker")
        await change_the_restart(client)

        failed = await _apply(client)

        assert failed["stage"] == "failed", failed.get("failure_reason")
        assert failed["failure_reason"].startswith(f"on cluster {B}:")
        # The checks of the cluster that failed, which is what decided the rollback.
        assert any(c["outcome"] == "failed" for c in failed["verification"]), failed["verification"]
        assert failed["verification_cluster"] == B
        assert failed["rollback"] == "succeeded" and failed["snapshot"] is None
        # trino-a once, trino-b twice -- its retry -- then both back onto the old files,
        # trino-a first.
        assert fake_kubernetes.restarted[restarts_before:] == [
            f"{A}-coordinator",
            f"{B}-coordinator",
            f"{B}-coordinator",
            f"{A}-coordinator",
            f"{B}-coordinator",
        ]
        assert fake_kubernetes.checksums == before
        review = (await client.get("/api/v1/review")).json()
        assert review["has_changes"] is True, "the Candidate is still staged, to fix and retry"


async def test_a_cluster_that_cannot_come_back_at_all_is_an_incident(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    """Broken on the old configuration too, so the cluster is what is wrong. The clusters
    before it are back on the latest Snapshot first."""
    async with _running(settings, fake_kubernetes, trino_cluster, trino_validation) as client:
        await stage_a_restart(client)
        assert (await _apply(client))["stage"] == "succeeded"
        before = dict(fake_kubernetes.checksums)
        fake_kubernetes.replicas[f"{B}-worker"] = 5
        await change_the_restart(client)

        failed = await _apply(client)

        assert failed["stage"] == "incident", failed.get("failure_reason")
        assert failed["rollback"] == "failed"
        assert fake_kubernetes.checksums[f"{A}-coordinator"] == before[f"{A}-coordinator"]


async def test_a_cluster_failing_before_its_verification_leaves_the_last_verified_one_on_record(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    """trino-b never got to Verification, so the checks on record are trino-a's, which passed,
    and are labelled as trino-a's -- not shown under trino-b's failure as though they were."""
    async with _running(settings, fake_kubernetes, trino_cluster, trino_validation) as client:
        await stage_a_restart(client)
        restart = fake_kubernetes.restart_deployment

        async def b_will_not_restart(deployment: str, reason: str, checksum: str) -> None:
            if deployment == f"{B}-coordinator":
                raise RuntimeError("no room for trino-b's coordinator")
            await restart(deployment, reason, checksum)

        fake_kubernetes.restart_deployment = b_will_not_restart  # type: ignore[method-assign]
        failed = await _apply(client)

    assert failed["stage"] in ("failed", "incident"), failed
    assert failed["verification_cluster"] == A
    assert all(c["outcome"] == "passed" for c in failed["verification"]), failed["verification"]


async def test_a_catalog_taken_on_a_later_cluster_is_refused_before_any_is_touched(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    """Validation asks every cluster, so a collision on trino-b alone stops the Apply before
    trino-a has taken it -- and says which cluster has the catalog."""
    async with _running(settings, fake_kubernetes, trino_cluster, trino_validation) as client:
        trino_b = client._transport.app.state.trinos[1]  # type: ignore[attr-defined]
        catalogs = trino_b.catalogs

        async def with_one_nobody_manages() -> set[str]:
            return await catalogs() | {"clash"}

        trino_b.catalogs = with_one_nobody_manages
        created = await client.post(
            "/api/v1/catalogs", json={"name": "clash", "connector": "memory", "properties": {}}
        )
        assert created.status_code == 201, created.text

        failed = await _apply(client)

    assert failed["stage"] == "failed", failed
    assert "already exists on the Cluster" in failed["failure_reason"]
    assert f"(on {B})" in failed["failure_reason"], failed["failure_reason"]
    assert failed["rollback"] is None, "nothing was touched, so nothing was rolled back"
    assert fake_kubernetes.restarted == []
    assert not [e for e in failed["history"] if e["detail"] in (A, B)]
