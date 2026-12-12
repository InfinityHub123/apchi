"""The configuration in Git and its secrets in Vault: what a commit holds, and what goes back."""

import httpx
import pytest

from app.api.errors import Conflict, UnprocessablePayload
from app.config import Settings
from app.repo import REVERT_PREFIX, Repo
from tests.conftest import VAULT_TOKEN, repo_for

CATALOG = "catalogs/pg.properties"
PG = (
    "connector.name=postgresql\nconnection-password=s3cret\nconnection-url=jdbc:postgresql://db/x\n"
)


@pytest.fixture
async def repo(settings: Settings) -> Repo:
    return repo_for(settings)


async def _stored(repo: Repo) -> dict[str, str]:
    """The Candidate's files, as Git holds them."""
    request = await repo.merge_request()
    assert request is not None
    return {path: content for path, (content, _) in (await repo.git.files(request.branch)).items()}


async def test_git_holds_a_placeholder_and_never_the_secret(repo: Repo) -> None:
    await repo.save(await repo.load(), {CATALOG: PG})

    stored = (await _stored(repo))[CATALOG]
    assert "s3cret" not in stored
    assert "connection-password=<path:secret/data/" in stored
    assert stored.endswith("connection-url=jdbc:postgresql://db/x\n")
    assert (await repo.load()).files[CATALOG] == PG


async def test_an_unchanged_secret_keeps_its_version(repo: Repo) -> None:
    await repo.save(await repo.load(), {CATALOG: PG})
    first = (await _stored(repo))[CATALOG]

    await repo.save(await repo.load(), {CATALOG: PG + "case-insensitive-name-matching=true\n"})
    assert (await _stored(repo))[CATALOG].splitlines()[1] == first.splitlines()[1]

    await repo.save(await repo.load(), {CATALOG: PG.replace("s3cret", "rotated")})
    rotated = (await _stored(repo))[CATALOG].splitlines()[1]
    assert rotated.endswith("#value#2>")


async def test_a_raw_file_and_a_key_are_secret_whole(repo: Repo) -> None:
    await repo.save(await repo.load(), {"raw/rules.json": "{}", "certificates/c.key": "KEY"})

    stored = await _stored(repo)
    assert stored["raw/rules.json"].startswith("<path:")
    assert stored["certificates/c.key"].startswith("<path:")
    files = (await repo.load()).files
    assert (files["raw/rules.json"], files["certificates/c.key"]) == ("{}", "KEY")


@pytest.mark.parametrize("content", ["x=<path:secret/data/other#value#1>\n", "x={{ .Values }}\n"])
async def test_what_delivery_would_interpret_is_refused(repo: Repo, content: str) -> None:
    with pytest.raises(UnprocessablePayload):
        await repo.save(await repo.load(), {"server/config.properties": content})


async def test_a_stale_read_cannot_overwrite_a_newer_change(repo: Repo) -> None:
    await repo.save(await repo.load(), {CATALOG: PG})
    first, second = await repo.load(), await repo.load()
    await repo.save(first, {CATALOG: PG + "a=1\n"})

    with pytest.raises(Conflict):
        await repo.save(second, {CATALOG: PG + "b=2\n"})


async def test_review_names_each_file_and_reset_discards_them(repo: Repo) -> None:
    await repo.save(await repo.load(), {CATALOG: PG, "raw/x": "y"})

    assert [str(change) for change in await repo.review()] == [f"+{CATALOG}", "+raw/x"]
    assert (await repo.merge_request()) is not None

    await repo.reset()
    assert await repo.review() == []
    assert (await repo.load()).files.keys() == {"README.md"}


async def _merged(repo: Repo, files: dict[str, str | None]) -> None:
    await repo.save(await repo.load(), files)
    request = await repo.merge_request()
    assert request is not None
    await repo.merge(request, "Apply")


async def test_a_revert_restores_the_files_and_secrets_before_a_commit(repo: Repo) -> None:
    await _merged(repo, {CATALOG: PG})
    await _merged(repo, {CATALOG: PG.replace("s3cret", "rotated"), "raw/x": "y"})
    head = (await repo.git.history(repo.main, 1))[0]

    await repo.revert(head, "trino: verify failed")

    reverted = (await repo.git.history(repo.main, 1))[0]
    assert reverted.message.startswith(f"{REVERT_PREFIX}{head.sha[:12]}: trino: verify failed")
    files = (await repo.load(repo.main)).files
    assert files[CATALOG] == PG
    assert "raw/x" not in files


async def test_a_revert_to_a_secret_vault_no_longer_has_is_refused(
    repo: Repo, settings: Settings
) -> None:
    """Argo CD could not render it, so it is not committed."""
    await _merged(repo, {CATALOG: PG})
    await _merged(repo, {CATALOG: PG.replace("s3cret", "rotated")})
    head = (await repo.git.history(repo.main, 1))[0]
    path = f"{settings.vault_prefix}/catalogs/pg/connection-password"
    httpx.post(
        f"{settings.vault_url}/v1/secret/destroy/{path}",
        headers={"X-Vault-Token": VAULT_TOKEN},
        json={"versions": [1]},
    ).raise_for_status()

    with pytest.raises(httpx.HTTPStatusError):
        await repo.revert(head, "trino: verify failed")
    assert (await repo.git.history(repo.main, 1))[0].sha == head.sha


async def test_two_first_edits_at_once_leave_one_candidate(repo: Repo) -> None:
    first, second = await repo.load(), await repo.load()
    await repo.save(first, {"raw/a": "1"})

    with pytest.raises(Conflict):
        await repo.save(second, {"raw/b": "2"})
    assert [str(change) for change in await repo.review()] == ["+raw/a"]
