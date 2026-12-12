"""Reverting a failed sync, from delivery's status, and halting when the revert fails too."""

import pytest
from httpx import AsyncClient

from app.config import Settings
from app.pipeline.watch import CONTROL, Watcher
from app.repo import REVERT_PREFIX, Repo
from tests.conftest import FakeKubernetes, repo_for

API = "/api/v1"


@pytest.fixture
def repo(settings: Settings) -> Repo:
    return repo_for(settings)


@pytest.fixture
def watcher(repo: Repo, fake_kubernetes: FakeKubernetes, settings: Settings) -> Watcher:
    return Watcher(repo, fake_kubernetes, settings.model_copy(update={"clusters": ["a", "b"]}))


async def _merged(repo: Repo, files: dict[str, str | None]) -> str:
    await repo.save(await repo.load(), files)
    request = await repo.merge_request()
    if request is None:
        pulls = await repo.git._get("/pulls", state="all")  # type: ignore[attr-defined]
        branch = await repo.git.head(repo.branch)
        raise AssertionError(
            [
                (p["number"], p["state"], p.get("merged"), p["head"]["ref"], p["head"]["sha"])
                for p in pulls
            ]
            + [branch]
        )
    await repo.merge(request, "Apply")
    return (await repo.git.history(repo.main, 1))[0].sha


def _report(kubernetes: FakeKubernetes, cluster: str, revision: str, phase: str) -> None:
    kubernetes.config_maps[f"apchi-delivery-{cluster}"] = {
        "revision": revision,
        "phase": phase,
        "step": "verify",
        "message": "failed at verify: 1 of 2 workers joined",
        "logs": "connection-password=hunter2",
    }


async def test_a_failed_sync_of_mains_head_is_reverted_and_abandoned(
    repo: Repo, watcher: Watcher, fake_kubernetes: FakeKubernetes
) -> None:
    await _merged(repo, {"raw/a": "1"})
    head = await _merged(repo, {"raw/a": "2"})
    _report(fake_kubernetes, "a", head, "failed")
    _report(fake_kubernetes, "b", head, "waiting")

    await watcher.once()

    reverted = (await repo.git.history(repo.main, 1))[0]
    assert reverted.message.startswith(f"{REVERT_PREFIX}{head[:12]}")
    assert "a: failed at verify" in reverted.message
    assert (await repo.load(repo.main)).files["raw/a"] == "1"
    # A sync of the reverted commit still waiting for the lock must not roll it out.
    assert fake_kubernetes.config_maps[CONTROL]["abandoned"].split() == [head]


async def test_a_failure_of_an_older_revision_changes_nothing(
    repo: Repo, watcher: Watcher, fake_kubernetes: FakeKubernetes
) -> None:
    older = await _merged(repo, {"raw/a": "1"})
    head = await _merged(repo, {"raw/a": "2"})
    _report(fake_kubernetes, "a", older, "failed")

    await watcher.once()

    assert (await repo.git.history(repo.main, 1))[0].sha == head


async def test_a_failed_revert_halts_until_an_admin_clears_it(
    client: AsyncClient, repo: Repo, watcher: Watcher, fake_kubernetes: FakeKubernetes
) -> None:
    await _merged(repo, {"raw/a": "1"})
    head = await _merged(repo, {"raw/a": "2"})
    _report(fake_kubernetes, "a", head, "failed")
    await watcher.once()
    revert = (await repo.git.history(repo.main, 1))[0].sha
    _report(fake_kubernetes, "a", revert, "failed")

    await watcher.once()

    assert (await repo.git.history(repo.main, 1))[0].sha == revert
    assert "failed to sync too" in (await watcher.halted() or "")
    await client.put(f"{API}/catalogs/x", json={"connector": "memory"})
    refused = await client.post(f"{API}/apply")
    assert refused.status_code == 409 and "halted" in refused.text

    assert (await client.delete(f"{API}/admin/halt")).status_code == 204
    assert await watcher.halted() is None


async def test_delivery_shows_each_cluster_with_its_logs_redacted(
    client: AsyncClient, repo: Repo, fake_kubernetes: FakeKubernetes
) -> None:
    head = await _merged(repo, {"raw/a": "1"})
    _report(fake_kubernetes, "trino", head, "failed")

    delivery = (await client.get(f"{API}/delivery")).json()

    assert delivery["main"] == head
    (cluster,) = delivery["clusters"]
    assert cluster["phase"] == "failed" and cluster["revision"] == head
    assert "hunter2" not in cluster["logs"]
