"""Trino Gateway: each cluster out of routing while its coordinator restarts, and back after.

Two clusters on the real engine, as `test_two_clusters` runs them, with Trino Gateway faked.
What is under test is what Apchi tells the Gateway and when -- that a cluster's backends are
off before its restart and on after its Verification, that what it turned off is on record
from before the first one is touched until the last is back, and that it never turns on a
backend it did not turn off. The real Gateway is in the `tests/clusters` job.
"""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from testcontainers.core.container import DockerContainer

from app.adapters.gateway import Backend
from app.adapters.trino import QueryProgress, Trino
from app.config import Settings, TrinoCluster
from app.main import create_app
from app.pipeline.drain import register
from tests.conftest import (
    FakeGateway,
    FakeKubernetes,
    change_the_restart,
    container_url,
    stage_a_restart,
)
from tests.tier1.test_two_clusters import _apply, _breaks_on_new_files

A, B = "trino-a", "trino-b"
RECORD = "apchi-gateway-drain"


def _host(name: str) -> str:
    return f"https://{name}.example.com"


def _backend(name: str, points_at: str, group: str = "trino", active: bool = True) -> Backend:
    return Backend(name=name, proxy_to=_host(points_at), active=active, routing_group=group)


def _two(settings: Settings, url: str) -> Settings:
    """Both clusters are the one container, told apart by the addresses clients reach them at."""
    return settings.model_copy(
        update={
            "clusters": [
                TrinoCluster(
                    name=name,
                    url=url,
                    coordinator_deployment_name=f"{name}-coordinator",
                    worker_deployment_name=f"{name}-worker",
                    external_url=_host(name),
                )
                for name in (A, B)
            ],
            "gateway_url": "https://gateway.example.com",
            "gateway_drain_poll_seconds": 0.01,
        }
    )


@asynccontextmanager
async def _running(
    settings: Settings,
    kubernetes: FakeKubernetes,
    gateway: FakeGateway,
    cluster: DockerContainer,
    validation: DockerContainer,
    **overrides: object,
) -> AsyncIterator[AsyncClient]:
    kubernetes.attach_validation(validation)
    two = _two(settings, container_url(cluster)).model_copy(update=overrides)
    app = create_app(two)
    app.state.kubernetes = kubernetes
    app.state.gateway = gateway
    app.state.trinos = [Trino(url=member.url, user=two.trino_user) for member in two.clusters]
    baseline = await app.state.trinos[0].catalogs()
    # Restarts land in the Gateway's own sequence, so the two are ordered against each other.
    restart = kubernetes.restart_deployment

    async def restart_deployment(deployment: str, reason: str, checksum: str) -> None:
        gateway.events.append(("restart", deployment))
        await restart(deployment, reason, checksum)

    kubernetes.restart_deployment = restart_deployment  # type: ignore[method-assign]
    try:
        async with (
            AsyncClient(transport=ASGITransport(app=app), base_url="https://apchi") as client,
            app.router.lifespan_context(app),
        ):
            await app.state.gateway_registration
            gateway.events.clear()
            yield client
    finally:
        for name in await app.state.trinos[0].catalogs() - baseline:
            await app.state.trinos[0].drop_catalog(name)


def _off_and_on(gateway: FakeGateway) -> list[tuple[str, str]]:
    """The Gateway's calls and the restarts, without the reads in between."""
    return [e for e in gateway.events if e[0] in ("deactivate", "activate", "healthy", "restart")]


async def test_each_cluster_is_out_of_routing_only_for_its_own_restart(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    """Every backend pointing at the cluster, in any routing group, and only that cluster's."""
    gateway = FakeGateway([_backend("adhoc-a", A, group="adhoc")])
    async with _running(
        settings, fake_kubernetes, gateway, trino_cluster, trino_validation
    ) as client:
        await stage_a_restart(client)
        record = await _apply(client)

        assert record["stage"] == "succeeded", record.get("failure_reason")
        assert _off_and_on(gateway) == [
            ("deactivate", "adhoc-a"),
            ("deactivate", A),
            ("restart", f"{A}-coordinator"),
            ("activate", "adhoc-a"),
            ("activate", A),
            # Not until the Gateway routes to trino-a again is trino-b taken out.
            ("healthy", "adhoc-a"),
            ("healthy", A),
            ("deactivate", B),
            ("restart", f"{B}-coordinator"),
            ("activate", B),
            ("healthy", B),
            # And once more at the end, every recorded backend, before the record goes.
            ("activate", "adhoc-a"),
            ("activate", A),
            ("healthy", "adhoc-a"),
            ("healthy", A),
            ("activate", B),
            ("healthy", B),
        ]
        assert gateway.active() == {"adhoc-a": True, A: True, B: True}
        assert RECORD not in fake_kubernetes.config_maps


async def test_the_record_is_written_before_any_backend_is_turned_off(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    gateway = FakeGateway()
    seen: list[dict[str, list[str]]] = []
    deactivate = gateway.deactivate

    async def recorded_first(name: str) -> bool:
        seen.append(json.loads(fake_kubernetes.config_maps[RECORD]["backends.json"]))
        return await deactivate(name)

    gateway.deactivate = recorded_first  # type: ignore[method-assign]
    async with _running(
        settings, fake_kubernetes, gateway, trino_cluster, trino_validation
    ) as client:
        await stage_a_restart(client)
        assert (await _apply(client))["stage"] == "succeeded"

    # Both clusters, from before the first one was touched.
    assert seen[0] == {A: [A], B: [B]}


async def test_a_backend_somebody_turned_off_stays_off_and_a_deleted_one_is_skipped(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    gateway = FakeGateway(
        [_backend("off-a", A, group="etl", active=False), _backend("gone-a", A, group="etl")]
    )
    restart = fake_kubernetes.restart_deployment

    async def deleted_meanwhile(deployment: str, reason: str, checksum: str) -> None:
        gateway.rows.pop("gone-a", None)
        await restart(deployment, reason, checksum)

    fake_kubernetes.restart_deployment = deleted_meanwhile  # type: ignore[method-assign]
    async with _running(
        settings, fake_kubernetes, gateway, trino_cluster, trino_validation
    ) as client:
        await stage_a_restart(client)
        assert (await _apply(client))["stage"] == "succeeded"

    assert ("activate", "off-a") not in gateway.events
    assert ("deactivate", "off-a") not in gateway.events
    assert ("activate", "gone-a") not in gateway.events
    assert gateway.active() == {"off-a": False, A: True, B: True}


async def test_an_apply_that_restarts_no_coordinator_leaves_the_gateway_alone(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    gateway = FakeGateway()
    async with _running(
        settings, fake_kubernetes, gateway, trino_cluster, trino_validation
    ) as client:
        created = await client.post(
            "/api/v1/catalogs", json={"name": "drainless", "connector": "memory", "properties": {}}
        )
        assert created.status_code == 201, created.text
        assert (await _apply(client))["stage"] == "succeeded"

    assert _off_and_on(gateway) == []
    assert RECORD not in fake_kubernetes.config_maps


async def test_the_coordinator_restarts_once_its_queries_have_finished(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    gateway = FakeGateway()
    async with _running(
        settings, fake_kubernetes, gateway, trino_cluster, trino_validation
    ) as client:
        trino_b = client._transport.app.state.trinos[1]  # type: ignore[attr-defined]
        left = [3, 2, 1, 0]

        async def finishing() -> list[QueryProgress]:
            count = left.pop(0) if left else 0
            gateway.events.append(("unfinished", str(count)))
            return [_running_query(f"q{i}") for i in range(count)]

        trino_b.unfinished = finishing
        await stage_a_restart(client)
        record = await _apply(client)
        assert record["stage"] == "succeeded"

    b = gateway.events[gateway.events.index(("deactivate", B)) :]
    assert b[: b.index(("restart", f"{B}-coordinator")) + 1] == [
        ("deactivate", B),
        ("unfinished", "3"),
        ("unfinished", "2"),
        ("unfinished", "1"),
        ("unfinished", "0"),
        ("restart", f"{B}-coordinator"),
    ]
    # Said in the Apply's history, at the start and once it is over.
    said = [e["detail"] for e in record["history"] if (e["detail"] or "").startswith(f"{B}: ")]
    assert said[0].startswith(f"{B}: out of gateway routing for 0s, waiting on 3 unfinished")
    assert said[-1].startswith(f"{B}: every query finished after")


async def test_a_query_that_never_finishes_holds_the_restart_only_until_the_timeout(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    gateway = FakeGateway()
    async with _running(
        settings,
        fake_kubernetes,
        gateway,
        trino_cluster,
        trino_validation,
        gateway_drain_timeout_seconds=0.2,
    ) as client:
        trino_a = client._transport.app.state.trinos[0]  # type: ignore[attr-defined]

        async def forever() -> list[QueryProgress]:
            return [_running_query("stuck")]

        trino_a.unfinished = forever
        await stage_a_restart(client)
        record = await _apply(client)

    assert record["stage"] == "succeeded", record.get("failure_reason")
    assert ("restart", f"{A}-coordinator") in gateway.events
    said = [e["detail"] or "" for e in record["history"]]
    assert any(d.startswith(f"{A}: restarting with 1 unfinished query after") for d in said)


def _running_query(
    query_id: str,
    state: str = "RUNNING",
    progress: float | None = 50.0,
    read_ago: float | None = 1.0,
) -> QueryProgress:
    return QueryProgress(
        query_id=query_id,
        state=state,
        progress=progress,
        last_read=None if read_ago is None else datetime.now(UTC) - timedelta(seconds=read_ago),
    )


async def test_the_history_says_what_each_query_is_waiting_on(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    """Computing, with a rough time left from how fast its progress moves; computed, with only
    its client's reading left; or queued -- and for each, when Trino abandons it if its client
    never reads again, from the query.client.timeout Apchi rendered."""
    gateway = FakeGateway()
    async with _running(
        settings,
        fake_kubernetes,
        gateway,
        trino_cluster,
        trino_validation,
        gateway_drain_report_seconds=0.0,
    ) as client:
        trino_a = client._transport.app.state.trinos[0]  # type: ignore[attr-defined]
        polls = [20.0, 60.0]

        async def three() -> list[QueryProgress]:
            if not polls:
                return []
            progress = polls.pop(0)
            return [
                _running_query("computing", progress=progress, read_ago=10),
                _running_query("reading", progress=100.0, read_ago=200),
                _running_query("waiting", state="QUEUED", progress=0.0, read_ago=None),
            ]

        trino_a.unfinished = three
        await stage_a_restart(client)
        record = await _apply(client)

    said = [
        e["detail"] or "" for e in record["history"] if (e["detail"] or "").startswith(f"{A}: ")
    ]
    first, second = said[0], said[1]
    assert "waiting on 3 unfinished queries" in first
    assert "computing computing, 20% done, client last read 10s ago" in first
    assert "reading computed; its client is reading the results, client last read 3m 20s ago" in (
        first
    )
    assert "(abandoned by Trino in 1m 40s unless it reads again)" in first
    assert "waiting queued" in first
    # 20% to 60% over one poll: the rest at that pace.
    assert "computing computing, 60% done, roughly" in second


async def test_a_rollback_takes_each_cluster_out_while_it_restarts_and_brings_all_back(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    gateway = FakeGateway()
    async with _running(
        settings, fake_kubernetes, gateway, trino_cluster, trino_validation
    ) as client:
        await stage_a_restart(client)
        assert (await _apply(client))["stage"] == "succeeded"
        _breaks_on_new_files(fake_kubernetes, f"{B}-coordinator", f"{B}-worker")
        await change_the_restart(client)
        gateway.events.clear()

        failed = await _apply(client)

    assert failed["stage"] == "failed" and failed["rollback"] == "succeeded"
    # Never restarted while in routing.
    off: set[str] = set()
    for event, name in _off_and_on(gateway):
        if event == "deactivate":
            off.add(name)
        elif event == "activate":
            off.discard(name)
        elif event == "restart":
            assert name.removesuffix("-coordinator") in off, (name, gateway.events)
    assert gateway.active() == {A: True, B: True}
    assert RECORD not in fake_kubernetes.config_maps


async def test_a_cluster_that_cannot_come_back_stays_out_of_routing_on_record(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    """And the next Apply to finish brings it back, whether it restarts anything or not."""
    gateway = FakeGateway()
    async with _running(
        settings, fake_kubernetes, gateway, trino_cluster, trino_validation
    ) as client:
        await stage_a_restart(client)
        assert (await _apply(client))["stage"] == "succeeded"
        fake_kubernetes.replicas[f"{B}-worker"] = 5
        await change_the_restart(client)

        failed = await _apply(client)

        assert failed["stage"] == "incident", failed.get("failure_reason")
        assert gateway.active() == {A: True, B: False}
        record = json.loads(fake_kubernetes.config_maps[RECORD]["backends.json"])
        assert record[B] == [B]

        # Fixed, and Maintenance Mode released by an Admin.
        del fake_kubernetes.replicas[f"{B}-worker"]
        released = await client.put("/api/v1/admin/maintenance-mode", json={"engaged": False})
        assert released.status_code == 200, released.text
        created = await client.post(
            "/api/v1/catalogs", json={"name": "after", "connector": "memory", "properties": {}}
        )
        assert created.status_code == 201, created.text
        assert (await _apply(client))["stage"] == "succeeded"

    assert gateway.active() == {A: True, B: True}
    assert RECORD not in fake_kubernetes.config_maps


async def test_registration_adds_each_cluster_it_lacks_and_moves_nothing(
    settings: Settings, trino_cluster: DockerContainer
) -> None:
    two = _two(settings, container_url(trino_cluster))
    theirs = Backend(
        name=A, proxy_to="https://elsewhere.example.com", active=False, routing_group="etl"
    )
    gateway = FakeGateway([theirs])

    added = await register(gateway, two)

    assert added == [B]
    assert gateway.rows[A] == theirs
    assert gateway.rows[B] == Backend(
        name=B,
        proxy_to=_host(B),
        active=True,
        routing_group="trino",
        external_url=_host(B),
    )
    assert await register(gateway, two) == []


@pytest.mark.parametrize(
    ("given", "refused"),
    [
        ({"gateway_username": "u"}, "go together"),
        ({"gateway_token": "t", "gateway_username": "u", "gateway_password": "p"}, "not both"),
    ],
)
def test_one_gateway_credential(settings: Settings, given: dict[str, str], refused: str) -> None:
    with pytest.raises(ValueError, match=refused):
        Settings.model_validate(settings.model_dump() | {"gateway_url": "https://g"} | given)


def test_an_empty_secret_key_is_no_credential(settings: Settings) -> None:
    parsed = Settings.model_validate(
        settings.model_dump() | {"gateway_url": "https://g", "gateway_token": ""}
    )
    assert parsed.gateway_token is None


async def test_unfinished_reads_the_coordinator(trino_cluster: DockerContainer) -> None:
    """Idle, nothing: Apchi's own reads of /v1/query are not queries."""
    trino = Trino(url=container_url(trino_cluster))
    await trino.query("SELECT 1")

    assert await trino.unfinished() == []


async def test_a_running_query_is_unfinished_until_it_ends(
    trino_cluster: DockerContainer,
) -> None:
    trino = Trino(url=container_url(trino_cluster))
    await trino.query("CREATE CATALOG drain_tpch USING tpch")
    # Big enough to still be running when it is counted, and cancelled rather than waited on.
    running = asyncio.create_task(trino.query("SELECT count(*) FROM drain_tpch.sf1000.lineitem"))
    try:
        for _ in range(100):
            if found := await trino.unfinished():
                (query,) = found
                assert query.state == "RUNNING", query
                # When its client last read, which a stopped client stops moving.
                assert query.last_read is not None
                assert (datetime.now(UTC) - query.last_read).total_seconds() < 60
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("the running query was never counted")
    finally:
        async with httpx.AsyncClient() as client:
            listed = (
                await client.get(
                    f"{container_url(trino_cluster)}/v1/query", headers={"X-Trino-User": "apchi"}
                )
            ).json()
            for query in listed:
                if query["state"] not in ("FINISHED", "FAILED"):
                    await client.delete(
                        f"{container_url(trino_cluster)}/v1/query/{query['queryId']}",
                        headers={"X-Trino-User": "apchi"},
                    )
        with contextlib.suppress(Exception):
            await running
        await trino.drop_catalog("drain_tpch")

    for _ in range(100):
        if not await trino.unfinished():
            return
        await asyncio.sleep(0.1)
    raise AssertionError("a cancelled query was still counted")


async def test_a_cluster_the_gateway_never_passes_healthy_fails_its_turn(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
) -> None:
    """Rather than take the next cluster out and leave the Gateway nothing to route to."""
    gateway = FakeGateway()

    async def never(name: str) -> bool:
        return False

    gateway.healthy = never  # type: ignore[method-assign]
    async with _running(
        settings,
        fake_kubernetes,
        gateway,
        trino_cluster,
        trino_validation,
        gateway_healthy_timeout_seconds=0.1,
    ) as client:
        await stage_a_restart(client)
        record = await _apply(client)

    assert record["stage"] != "succeeded"
    assert "never passed backend trino-a healthy" in record["failure_reason"]
    assert ("deactivate", B) not in gateway.events


async def _worker_only_change(client: AsyncClient) -> dict[str, Any]:
    """An Admin Apply that changes only the workers' files, so only the workers restart."""
    changed = await client.put(
        "/api/v1/admin/server-configuration",
        json={"worker": {"config.properties": {"task.concurrency": "16"}}},
    )
    assert changed.status_code == 200, changed.text
    started = await client.post("/api/v1/admin/applies", json={})
    assert started.status_code == 202, started.text
    for _ in range(2400):
        record: dict[str, Any] = (
            await client.get(f"/api/v1/applies/{started.json()['id']}")
        ).json()
        if record["stage"] in ("succeeded", "failed", "incident"):
            return record
        await asyncio.sleep(0.05)
    raise AssertionError("the Admin Apply never settled")


@pytest.mark.parametrize("strategy", ["RollingUpdate", "Recreate"])
async def test_a_worker_only_restart_leaves_routing_only_when_every_worker_stops_at_once(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_cluster: DockerContainer,
    trino_validation: DockerContainer,
    strategy: str,
) -> None:
    """A rolling worker restart starts a new worker before an old one drains, so the cluster
    goes on serving. One the installer made Recreate stops every worker at once."""
    for name in (A, B):
        fake_kubernetes.strategies[f"{name}-worker"] = strategy
    gateway = FakeGateway()
    async with _running(
        settings, fake_kubernetes, gateway, trino_cluster, trino_validation
    ) as client:
        record = await _worker_only_change(client)

    assert record["stage"] == "succeeded", record.get("failure_reason")
    assert fake_kubernetes.restarted == [f"{A}-worker", f"{B}-worker"]
    if strategy == "Recreate":
        assert [e for e in _off_and_on(gateway) if e[0] in ("deactivate", "restart")] == [
            ("deactivate", A),
            ("restart", f"{A}-worker"),
            ("deactivate", B),
            ("restart", f"{B}-worker"),
        ]
    else:
        assert not any(e[0] == "deactivate" for e in gateway.events)


async def test_registration_names_each_backend_as_the_chart_does(
    settings: Settings, trino_cluster: DockerContainer
) -> None:
    """The Gateway's key, unique across every install it fronts: not trino-a, which every
    install has."""
    two = _two(settings, container_url(trino_cluster))
    two = two.model_copy(
        update={
            "clusters": [
                member.model_copy(update={"gateway_name": f"datafactory-{member.name[-1]}.west"})
                for member in two.clusters
            ]
        }
    )
    east = Backend(
        name="datafactory-a.east",
        proxy_to="https://datafactory-a.east.company.com",
        active=True,
        routing_group="trino",
    )
    gateway = FakeGateway([east])

    assert await register(gateway, two) == ["datafactory-a.west", "datafactory-b.west"]
    assert gateway.rows["datafactory-a.east"] == east
    assert gateway.rows["datafactory-a.west"].proxy_to == _host(A)
