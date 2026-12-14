"""One repository holding every client's folder: each client's Candidate, history and revert
are its own, whatever the other clients merge in between."""

from app.config import Settings
from app.pipeline.watch import Watcher
from app.repo import REVERT_PREFIX
from tests.conftest import DOC, FakeKubernetes, check, merged, repo_for, until_moved


async def test_two_clients_have_a_candidate_each_and_apply_independently(
    settings: Settings,
) -> None:
    # "a-b" starts like "a": its branches must still not read as a's.
    a, b = repo_for(settings, "a"), repo_for(settings, "a-b")
    await a.save(await a.load(), {DOC: "a"})
    await b.save(await b.load(), {DOC: "b"})

    first, second = await a.submit(), await b.submit()
    assert first is not None and second is not None and first.number != second.number
    for repo, request in ((a, first), (b, second)):
        (before,) = await repo.git.history(repo.main, 1)
        await repo.git.auto_merge(request, "Apply")
        check(settings, request.head, "success")
        await until_moved(repo, before.sha)

    assert (await a.load(a.main)).files[DOC] == "a"
    assert (await b.load(b.main)).files[DOC] == "b"


async def test_a_client_edits_the_values_file_its_folder_names(settings: Settings) -> None:
    # Beside it, the layers an admin owns: the client's parameters and a size profile.
    repo = repo_for(settings, "trino/acme", "client_values.yaml")
    candidate = await repo.save(await repo.load(), {DOC: "a"})
    branch = await repo.branch()
    assert candidate and branch

    assert await repo.git.read(branch, "trino/acme/client_values.yaml")
    assert await repo.git.read(branch, "trino/acme/values.yaml") is None
    assert (await repo.load()).files[DOC] == "a"


async def test_a_client_sees_only_its_own_history(settings: Settings) -> None:
    a, b = repo_for(settings, "a"), repo_for(settings, "b")
    await merged(settings, a, {DOC: "1"})
    await merged(settings, b, {DOC: "2"})

    assert [c.message for c in await a.history(10)] == [f"+{DOC}"]


async def test_a_failure_is_reverted_for_its_client_after_another_client_merged(
    settings: Settings, fake_kubernetes: FakeKubernetes
) -> None:
    a, b = repo_for(settings, "a"), repo_for(settings, "b")
    await merged(settings, a, {DOC: "1"})
    change = await merged(settings, a, {DOC: "2"})
    merge = await a.last_change()
    assert merge is not None
    await merged(settings, b, {DOC: "b"})
    fake_kubernetes.config_maps["apchi-delivery-trino"] = {"change": change, "phase": "failed"}

    await Watcher(a, fake_kubernetes, settings).once()

    reverted = await a.last_change()
    assert reverted is not None
    assert reverted.message.startswith(f"{REVERT_PREFIX}{merge.sha[:12]}")
    assert (await a.load(a.main)).files[DOC] == "1"
    assert (await b.load(b.main)).files[DOC] == "b"
