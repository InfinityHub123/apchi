"""One repository holding every client's folder: each client's Candidate, history and revert
are its own, whatever the other clients merge in between."""

from app.config import Settings
from app.pipeline.watch import Watcher
from app.repo import REVERT_PREFIX, Repo
from tests.conftest import FakeKubernetes, repo_for


async def _merged(repo: Repo, files: dict[str, str | None]) -> str:
    """Merge `files`, and return the change id the client's values now carry."""
    await repo.save(await repo.load(), files)
    request = await repo.merge_request()
    assert request is not None
    await repo.merge(request, "Apply")
    change = await repo.change_at(repo.main)
    assert change is not None
    return change


async def test_two_clients_have_a_candidate_each_and_apply_independently(
    settings: Settings,
) -> None:
    # "a-b" starts like "a": its branches must still not read as a's.
    a, b = repo_for(settings, "a"), repo_for(settings, "a-b")
    await a.save(await a.load(), {"raw/x": "a"})
    await b.save(await b.load(), {"raw/x": "b"})

    first, second = await a.merge_request(), await b.merge_request()
    assert first is not None and second is not None and first.number != second.number
    await a.merge(first, "Apply")
    await b.merge(second, "Apply")

    assert (await a.load(a.main)).files["raw/x"] == "a"
    assert (await b.load(b.main)).files["raw/x"] == "b"


async def test_a_client_sees_only_its_own_history(settings: Settings) -> None:
    a, b = repo_for(settings, "a"), repo_for(settings, "b")
    await _merged(a, {"raw/x": "1"})
    await _merged(b, {"raw/x": "2"})

    assert [c.message for c in await a.history(10)] == ["+raw/x"]


async def test_a_failure_is_reverted_for_its_client_after_another_client_merged(
    settings: Settings, fake_kubernetes: FakeKubernetes
) -> None:
    a, b = repo_for(settings, "a"), repo_for(settings, "b")
    await _merged(a, {"raw/x": "1"})
    change = await _merged(a, {"raw/x": "2"})
    merge = await a.last_change()
    assert merge is not None
    await _merged(b, {"raw/x": "b"})
    fake_kubernetes.config_maps["apchi-delivery-trino"] = {"change": change, "phase": "failed"}

    await Watcher(a, fake_kubernetes, settings).once()

    reverted = await a.last_change()
    assert reverted is not None
    assert reverted.message.startswith(f"{REVERT_PREFIX}{merge.sha[:12]}")
    assert (await a.load(a.main)).files["raw/x"] == "1"
    assert (await b.load(b.main)).files["raw/x"] == "b"
