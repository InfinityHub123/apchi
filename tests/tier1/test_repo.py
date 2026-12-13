"""The configuration in Git and its secrets in Vault: what a commit holds, and what goes back."""

import httpx
import pytest

from app.api.errors import Conflict, UnprocessablePayload
from app.config import Settings
from app.repo import REVERT_PREFIX, Repo
from tests.conftest import VAULT_TOKEN, merged, repo_for

CATALOG = "catalogs/pg.properties"
PG = (
    "connector.name=postgresql\nconnection-password=s3cret\nconnection-url=jdbc:postgresql://db/x\n"
)


@pytest.fixture
async def repo(settings: Settings) -> Repo:
    return repo_for(settings)


async def _stored(repo: Repo) -> dict[str, str]:
    """The Candidate's files, as Git holds them."""
    branch = await repo.branch()
    assert branch is not None
    files, _, _ = await repo._stored(branch)
    return files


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
    await repo.save(
        await repo.load(),
        {"raw/rules.json": "{}", "certificates/c.pem": "PEM", "certificates/c.key": "KEY"},
    )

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
    # Edits open no merge request: Apply does.
    assert await repo.branch() is not None and await repo.merge_request() is None

    await repo.reset()
    assert await repo.review() == []
    assert (await repo.load()).files == {}


async def test_a_revert_restores_the_files_and_secrets_before_a_commit(
    settings: Settings, repo: Repo
) -> None:
    await merged(settings, repo, {CATALOG: PG})
    await merged(settings, repo, {CATALOG: PG.replace("s3cret", "rotated"), "raw/x": "y"})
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
    await merged(settings, repo, {CATALOG: PG})
    await merged(settings, repo, {CATALOG: PG.replace("s3cret", "rotated")})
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


async def test_apchi_edits_only_its_keys_in_the_values_file(repo: Repo) -> None:
    """The platform's automation and admins write the rest of the file, comments included."""
    written = """\
# Written by the platform's setup automation.
trino:
  server:
    workers: 3  # three per cluster
  additionalConfigProperties:
    - catalog.management=dynamic
apchi:
  trinoUser: apchi
"""
    await repo.git.commit(repo.main, {"values.yaml": (written, None)}, "setup", "platform")
    candidate = await repo.load()
    await repo.save(
        candidate,
        {
            "server/config.properties": "query.max-run-time=1h\nsome.password=s3cret\n",
            CATALOG: PG,
        },
    )

    branch = await repo.branch()
    assert branch is not None
    found = await repo.git.read(branch, "values.yaml")
    assert found is not None
    text = found[0]
    assert text.startswith("# Written by the platform's setup automation.\n")
    assert "workers: 3  # three per cluster" in text
    assert "trinoUser: apchi" in text
    # The platform's own line stays, and Apchi's join it.
    assert "- catalog.management=dynamic\n    - query.max-run-time=1h" in text
    # A secret in a server file reaches Trino through the environment, never a ConfigMap.
    assert "s3cret" not in text
    assert "- some.password=${ENV:APCHI_" in text
    assert "connector: postgresql" in text
    assert "checksum/apchi:" in text
    # The platform's line is not Apchi's to show or change.
    assert "catalog.management" not in (await repo.load()).files["server/config.properties"]


async def test_a_merged_branch_the_provider_has_not_deleted_yet_is_no_candidate(
    repo: Repo, settings: Settings
) -> None:
    """The provider deletes a merged branch a moment after the merge: an edit made there in
    between would be deleted with it."""
    httpx.post(
        f"{settings.git_url}/api/v1/repos/{settings.git_repository}/branches",
        headers={"Authorization": f"token {settings.git_token}"},
        json={"new_branch_name": f"{repo.prefix}-0badc0de", "old_branch_name": repo.main},
    ).raise_for_status()

    assert await repo.branch() is None
    await repo.save(await repo.load(), {"raw/x": "y"})
    assert await repo.branch() != f"{repo.prefix}-0badc0de"
