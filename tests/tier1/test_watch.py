"""A failed sync of `main`'s head is reverted, once."""

import logging
from typing import Any

import pytest
from httpx import AsyncClient

from app.config import Settings
from tests.conftest import FakeKubernetes, applied, store_for

GOOD = {"name": "tiny", "connector": "tpch", "properties": {"tpch.splits-per-node": "1"}}


def _synced(revision: str, phase: str, message: str = "") -> dict[str, Any]:
    return {
        "status": {
            "operationState": {
                "phase": phase,
                "message": message,
                "syncResult": {"revisions": ["1.45.0", revision]},
            }
        }
    }


async def _merged(client: AsyncClient, settings: Settings) -> str:
    await client.post("/api/v1/catalogs", json=GOOD)
    assert (await applied(client))["state"] == "success"
    store = store_for(settings)
    return (await store.git.history(store.main, 1))[0].sha


async def test_a_failed_sync_of_the_head_is_reverted(
    applying_client: AsyncClient, settings: Settings, fake_kubernetes: FakeKubernetes
) -> None:
    """The configuration and its delivery both go back to the commit before."""
    await _merged(applying_client, settings)
    await applying_client.post("/api/v1/catalogs", json={**GOOD, "name": "second"})
    assert (await applied(applying_client))["state"] == "success"
    store = store_for(settings)
    head = (await store.git.history(store.main, 1))[0].sha
    fake_kubernetes.applications["trino"] = _synced(head, "Failed", "verify: 0 of 1 workers")

    await applying_client._transport.app.state.watcher.once()  # type: ignore[attr-defined]

    reverted = (await store.git.history(store.main, 1))[0]
    assert reverted.message.startswith(f"Revert {head[:12]}: trino: verify: 0 of 1 workers")
    assert reverted.author == "apchi"
    assert set((await store.load(store.main)).resources("catalogs")) == {"tiny"}
    values = await store.git.read(store.main, "delivery/values.yaml")
    assert values is not None
    assert "tiny.properties" in values[0] and "second.properties" not in values[0]


async def test_a_failed_revert_is_not_reverted_again(
    applying_client: AsyncClient,
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    head = await _merged(applying_client, settings)
    watcher = applying_client._transport.app.state.watcher  # type: ignore[attr-defined]
    fake_kubernetes.applications["trino"] = _synced(head, "Failed", "first")
    await watcher.once()
    store = store_for(settings)
    revert = (await store.git.history(store.main, 1))[0]
    fake_kubernetes.applications["trino"] = _synced(revert.sha, "Failed", "second")

    with caplog.at_level(logging.ERROR):
        await watcher.once()

    assert (await store.git.history(store.main, 1))[0].sha == revert.sha
    assert "failed to sync too, so Apchi stops" in caplog.text


@pytest.mark.parametrize("phase", ["Succeeded", "Running"])
async def test_a_sync_that_has_not_failed_is_left_alone(
    applying_client: AsyncClient,
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    phase: str,
) -> None:
    head = await _merged(applying_client, settings)
    fake_kubernetes.applications["trino"] = _synced(head, phase)

    await applying_client._transport.app.state.watcher.once()  # type: ignore[attr-defined]

    store = store_for(settings)
    assert (await store.git.history(store.main, 1))[0].sha == head


async def test_a_failure_of_an_older_revision_is_left_alone(
    applying_client: AsyncClient, settings: Settings, fake_kubernetes: FakeKubernetes
) -> None:
    """Argo CD has moved on to the head, or will: the old failure is not the head's."""
    head = await _merged(applying_client, settings)
    fake_kubernetes.applications["trino"] = _synced("0" * 40, "Failed")

    await applying_client._transport.app.state.watcher.once()  # type: ignore[attr-defined]

    store = store_for(settings)
    assert (await store.git.history(store.main, 1))[0].sha == head


async def test_each_clusters_last_sync_is_reported(
    client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    fake_kubernetes.applications["trino"] = _synced("abc", "Succeeded", "successfully synced")

    reported = (await client.get("/api/v1/delivery")).json()

    assert reported == [
        {
            "cluster": "trino",
            "revisions": ["1.45.0", "abc"],
            "phase": "Succeeded",
            "message": "successfully synced",
        }
    ]
