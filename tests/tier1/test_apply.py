"""Apply: opening the Candidate's merge request starts its pipeline, and the Git provider merges
it once that passes, never before. A failed pipeline runs again at the next Apply."""

import asyncio

from httpx import AsyncClient

from app.config import Settings
from app.pipeline.watch import CONTROL
from tests.conftest import FakeKubernetes, check, repo_for, until_moved

API = "/api/v1"


async def _opened(client: AsyncClient) -> str:
    """Apply with no pipeline running here: the merge request opens, and Apply waits for a
    pipeline that never starts. Returns the head it opened on."""
    response = await client.post(f"{API}/apply")
    assert response.status_code == 409 and "has not started" in response.text, response.text
    head: str = (await client.get(f"{API}/apply")).json()["head"]
    return head


async def test_edits_open_no_merge_request_until_apply(client: AsyncClient) -> None:
    await client.put(f"{API}/catalogs/scratch", json={"connector": "memory"})
    assert (await client.get(f"{API}/apply")).json()["merge_request"] is None

    await _opened(client)

    assert (await client.get(f"{API}/apply")).json()["merge_request"] is not None


async def test_a_passing_pipeline_merges_the_candidate(
    client: AsyncClient, settings: Settings
) -> None:
    repo = repo_for(settings)
    await client.put(f"{API}/catalogs/scratch", json={"connector": "memory"})
    (before,) = await repo.git.history(repo.main, 1)
    head = await _opened(client)

    check(settings, head, "success")
    assert (await client.post(f"{API}/apply")).status_code == 202

    await until_moved(repo, before.sha)
    main = (await repo.load(repo.main)).files
    assert main["catalogs/scratch.properties"] == "connector.name=memory\n"
    assert (await client.get(f"{API}/apply")).json()["state"] == "none"
    assert (await client.get(f"{API}/review")).json()["changes"] == []


async def test_nothing_merges_before_its_pipeline_finishes(
    client: AsyncClient, settings: Settings
) -> None:
    repo = repo_for(settings)
    await client.put(f"{API}/catalogs/scratch", json={"connector": "memory"})
    (before,) = await repo.git.history(repo.main, 1)
    head = await _opened(client)

    check(settings, head, "pending")
    assert (await client.post(f"{API}/apply")).status_code == 202
    # Pressed again while it runs.
    assert (await client.post(f"{API}/apply")).status_code == 202
    await asyncio.sleep(3)

    assert (await client.get(f"{API}/apply")).json()["state"] == "pending"
    assert (await repo.git.history(repo.main, 1))[0].sha == before.sha


async def test_after_a_failed_pipeline_apply_runs_it_again(
    client: AsyncClient, settings: Settings
) -> None:
    """A database that was briefly down needs no change: Apply opens a new merge request,
    whose pipeline runs on the same commit."""
    repo = repo_for(settings)
    await client.put(f"{API}/catalogs/scratch", json={"connector": "memory"})
    (before,) = await repo.git.history(repo.main, 1)
    head = await _opened(client)
    # A pipeline posts its check as it starts, and again as it ends.
    check(settings, head, "pending")
    check(settings, head, "failure")
    failed = (await client.get(f"{API}/apply")).json()
    assert failed["state"] == "failure" and failed["pipeline"] == "https://ci.invalid/1"
    await asyncio.sleep(1)

    # The failure is the earlier request's: the new one waits for a pipeline of its own.
    assert await _opened(client) == head
    again = (await client.get(f"{API}/apply")).json()
    assert again["merge_request"] != failed["merge_request"]
    assert again["state"] == "none"
    assert (await repo.git.history(repo.main, 1))[0].sha == before.sha


async def test_apply_is_refused_with_nothing_to_apply_or_while_halted(
    client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    assert (await client.post(f"{API}/apply")).status_code == 409

    await client.put(f"{API}/catalogs/scratch", json={"connector": "memory"})
    fake_kubernetes.config_maps[CONTROL] = {"halted": "the revert failed too"}

    response = await client.post(f"{API}/apply")
    assert response.status_code == 409
    assert "the revert failed too" in response.text
