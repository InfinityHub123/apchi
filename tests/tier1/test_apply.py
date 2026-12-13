"""Apply: the Git provider merges the Candidate once its pipeline passes, and never before."""

import asyncio

from httpx import AsyncClient

from app.config import Settings
from app.pipeline.watch import CONTROL
from tests.conftest import FakeKubernetes, check, repo_for, until_moved

API = "/api/v1"


async def test_a_passing_pipeline_merges_the_candidate(
    client: AsyncClient, settings: Settings
) -> None:
    repo = repo_for(settings)
    await client.put(f"{API}/catalogs/scratch", json={"connector": "memory"})
    (before,) = await repo.git.history(repo.main, 1)

    check(settings, (await client.get(f"{API}/apply")).json()["head"], "success")
    assert (await client.post(f"{API}/apply")).status_code == 202

    await until_moved(repo, before.sha)
    main = (await repo.load(repo.main)).files
    assert main["catalogs/scratch.properties"] == "connector.name=memory\n"
    assert (await client.get(f"{API}/apply")).json()["state"] == "none"
    assert (await client.get(f"{API}/review")).json()["changes"] == []


async def test_a_failed_pipeline_leaves_main_as_it_was(
    client: AsyncClient, settings: Settings
) -> None:
    repo = repo_for(settings)
    await client.put(f"{API}/catalogs/scratch", json={"connector": "memory"})
    (before,) = await repo.git.history(repo.main, 1)

    check(settings, (await client.get(f"{API}/apply")).json()["head"], "failure")

    status = (await client.get(f"{API}/apply")).json()
    assert status["state"] == "failure"
    assert status["pipeline"] == "https://ci.invalid/1"
    response = await client.post(f"{API}/apply")
    assert response.status_code == 409 and "pipeline failed" in response.text
    await asyncio.sleep(3)
    assert (await repo.git.history(repo.main, 1))[0].sha == before.sha


async def test_nothing_merges_before_its_pipeline_finishes(
    client: AsyncClient, settings: Settings
) -> None:
    repo = repo_for(settings)
    await client.put(f"{API}/catalogs/scratch", json={"connector": "memory"})
    (before,) = await repo.git.history(repo.main, 1)

    check(settings, (await client.get(f"{API}/apply")).json()["head"], "pending")
    assert (await client.post(f"{API}/apply")).status_code == 202
    await asyncio.sleep(3)

    assert (await client.get(f"{API}/apply")).json()["state"] == "pending"
    assert (await repo.git.history(repo.main, 1))[0].sha == before.sha


async def test_apply_waits_for_the_pipeline_to_start(client: AsyncClient) -> None:
    """With no pipeline on the head, GitLab's auto-merge would merge unvalidated."""
    await client.put(f"{API}/catalogs/scratch", json={"connector": "memory"})

    response = await client.post(f"{API}/apply")

    assert response.status_code == 409
    assert "pipeline has not started" in response.text


async def test_apply_is_refused_with_nothing_to_apply_or_while_halted(
    client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    assert (await client.post(f"{API}/apply")).status_code == 409

    await client.put(f"{API}/catalogs/scratch", json={"connector": "memory"})
    fake_kubernetes.config_maps[CONTROL] = {"halted": "the revert failed too"}

    response = await client.post(f"{API}/apply")
    assert response.status_code == 409
    assert "the revert failed too" in response.text
