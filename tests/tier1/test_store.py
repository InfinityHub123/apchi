"""The configuration in Git, its secrets in Vault (ADR-0012)."""

from typing import Any

import pytest
from httpx import AsyncClient

from app.config import Settings
from app.store import path_of
from tests.conftest import store_for

PASSWORD = "s3cret-value-never-in-git"


def _catalog(password: str = PASSWORD) -> dict[str, Any]:
    return {
        "name": "finance",
        "connector": "postgresql",
        "properties": {
            "connection-url": "jdbc:postgresql://db.example.invalid:5432/ledger",
            "connection-user": "trino",
            "connection-password": password,
        },
    }


async def _committed(settings: Settings, ref: str, name: str) -> str:
    store = store_for(settings)
    found = await store.git.read(ref, path_of(name))
    await store.git.aclose()
    await store.vault.aclose()
    assert found is not None
    return found[0]


async def test_an_edit_is_a_commit_on_one_merge_request(
    client: AsyncClient, settings: Settings
) -> None:
    assert (await client.post("/api/v1/catalogs", json=_catalog())).status_code == 201
    assert (
        await client.post("/api/v1/catalogs", json={**_catalog(), "name": "sales"})
    ).status_code == 201

    review = (await client.get("/api/v1/review")).json()
    assert review["merge_request"]
    assert {(c["file"], c["resource"], c["action"]) for c in review["changes"]} == {
        ("catalogs", "finance", "created"),
        ("catalogs", "sales", "created"),
    }
    store = store_for(settings)
    history = await store.git.history(store.branch, 5)
    assert [c.message for c in history[:2]] == ["catalogs: +sales", "catalogs: +finance"]
    assert history[0].author == "anonymous"


async def test_a_secret_goes_to_vault_and_never_to_git(
    client: AsyncClient, settings: Settings
) -> None:
    await client.post("/api/v1/catalogs", json=_catalog())

    committed = await _committed(settings, "apchi-candidate", "catalogs")
    assert PASSWORD not in committed
    assert "vault:" in committed and "version: 1" in committed
    # And it reads back as the value, which is what a Section works with.
    catalog = (await client.get("/api/v1/catalogs/finance")).json()
    assert catalog["properties"]["connection-password"] == PASSWORD


async def test_an_unchanged_secret_keeps_its_version(
    client: AsyncClient, settings: Settings
) -> None:
    await client.post("/api/v1/catalogs", json=_catalog())
    edited = _catalog()
    edited["properties"]["connection-user"] = "trino_reader"
    del edited["name"]
    assert (await client.patch("/api/v1/catalogs/finance", json=edited)).status_code == 200
    assert "version: 1" in await _committed(settings, "apchi-candidate", "catalogs")

    edited["properties"]["connection-password"] = "rotated"
    await client.patch("/api/v1/catalogs/finance", json=edited)
    assert "version: 2" in await _committed(settings, "apchi-candidate", "catalogs")


async def test_reset_discards_every_change(client: AsyncClient) -> None:
    await client.post("/api/v1/catalogs", json=_catalog())

    assert (await client.post("/api/v1/candidate/reset")).status_code == 204

    assert (await client.get("/api/v1/catalogs")).json() == []
    assert (await client.get("/api/v1/review")).json() == {"merge_request": None, "changes": []}


async def test_an_edit_on_a_stale_read_is_refused(client: AsyncClient, settings: Settings) -> None:
    """Two people editing the same file: the second write names what it read, and Git has
    moved since, so it is refused rather than silently undoing the first."""
    await client.post("/api/v1/catalogs", json=_catalog())
    store = store_for(settings)
    stale = await store.load()
    await client.delete("/api/v1/catalogs/finance")

    stale.resources("catalogs")["sales"] = stale.resources("catalogs").pop("finance")
    with pytest.raises(Exception) as refused:
        await store.save(stale)
    assert "changed this part of the configuration" in str(refused.value)


async def test_every_change_commits_what_argo_cd_delivers(
    client: AsyncClient, settings: Settings
) -> None:
    """In the same commit, so a revision always carries its own delivery -- and a revert
    restores both."""
    await client.post("/api/v1/catalogs", json=_catalog())

    values = await _committed_file(settings, "apchi-candidate", "delivery/values.yaml")
    assert "finance.properties" in values
    assert PASSWORD not in values
    assert "<path:secret/data/" in values
    store = store_for(settings)
    latest = (await store.git.history(store.branch, 1))[0]
    assert latest.message == "catalogs: +finance"


async def _committed_file(settings: Settings, ref: str, path: str) -> str:
    store = store_for(settings)
    found = await store.git.read(ref, path)
    await store.git.aclose()
    await store.vault.aclose()
    assert found is not None, path
    return found[0]
