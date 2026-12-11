"""Apply validates the merge request's head on the probe, records the verdict as its commit
status, and merges only what passed."""

from httpx import AsyncClient

from app.config import Settings
from tests.certificates import bundle
from tests.conftest import FakeKubernetes, applied, finished, store_for

GOOD = {"name": "tiny", "connector": "tpch", "properties": {"tpch.splits-per-node": "1"}}


async def test_a_valid_candidate_is_merged(
    applying_client: AsyncClient, settings: Settings, fake_kubernetes: FakeKubernetes
) -> None:
    assert (await applying_client.post("/api/v1/catalogs", json=GOOD)).status_code == 201
    head = await store_for(settings).merge_request()
    assert head is not None

    verdict = await applied(applying_client)

    assert verdict["state"] == "success", verdict
    store = store_for(settings)
    assert await store.merge_request() is None
    assert (await store.git.status(head.head)).state == "success"  # type: ignore[union-attr]
    # What runs is what was merged, and the probe it ran on is gone.
    assert "tiny" in (await store.load(store.main)).resources("catalogs")
    assert fake_kubernetes.pod_history and not fake_kubernetes.pods
    assert (await store.git.history(store.main, 1))[0].message.startswith("Apply ")


async def test_an_invalid_candidate_is_not_merged_and_says_why(
    applying_client: AsyncClient, settings: Settings
) -> None:
    """Unknown properties of an uncurated connector pass the edit and fail on Trino."""
    await applying_client.post("/api/v1/catalogs", json=GOOD)
    await applying_client.post(
        "/api/v1/catalogs",
        json={"name": "broken", "connector": "memory", "properties": {"memory.nope": "1"}},
    )

    verdict = await applied(applying_client)

    assert verdict["state"] == "failure", verdict
    assert any(f["resource"] == "broken" for f in verdict["failures"]), verdict
    store = store_for(settings)
    request = await store.merge_request()
    assert request is not None, "a failed candidate stays open to be fixed"
    assert (await store.git.status(request.head)).state == "failure"  # type: ignore[union-attr]
    assert "tiny" not in (await store.load(store.main)).resources("catalogs")


async def test_there_is_nothing_to_apply_without_changes(applying_client: AsyncClient) -> None:
    refused = await applying_client.post("/api/v1/apply")
    assert refused.status_code == 409
    assert "nothing to apply" in refused.json()["message"]


async def test_edits_wait_while_an_apply_runs(applying_client: AsyncClient) -> None:
    await applying_client.post("/api/v1/catalogs", json=GOOD)
    assert (await applying_client.post("/api/v1/apply")).status_code == 202

    refused = await applying_client.post("/api/v1/catalogs", json={**GOOD, "name": "other"})

    assert refused.status_code == 409
    assert "frozen" in refused.json()["message"]
    await finished(applying_client)


async def test_a_change_no_coordinator_could_reject_starts_no_pod(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    """The pod is the expensive part. Trino reads a client certificate only when a connection
    opens it, so a certificate on its own has nothing for a probe to reject."""
    uploaded = await applying_client.post(
        "/api/v1/certificates",
        data={"name": "finance"},
        files={"archive": ("finance.zip", bundle(), "application/zip")},
    )
    assert uploaded.status_code == 201, uploaded.text

    verdict = await applied(applying_client)

    assert verdict["state"] == "success", verdict
    assert fake_kubernetes.pod_history == []
