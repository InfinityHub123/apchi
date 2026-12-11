"""A Catalog that cannot connect is reported, and does not fail the Apply (#171).

`CREATE CATALOG` proves nothing about reachability. Verified against Trino 483: a catalog
pointed at a host that does not resolve is created without complaint and fails only when
something reads from it. §6 has always said so; this is the check that closes it.

The default is advisory, and the reason is in §6 too, one paragraph away: the probe pod's
network is not the coordinator's, so an unreachable catalog is not reliable evidence that
the configuration is wrong. Both halves are tested here, because the setting is the whole
design and a feature whose default path is untested is a feature with one tested path.
"""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from testcontainers.core.container import DockerContainer

from app.config import Settings
from app.main import create_app
from tests.conftest import FakeKubernetes
from tests.conftest import apply_record as _apply
from tests.conftest import validated as _validation

CATALOGS = "/api/v1/catalogs"

#: A real connector, accepted at request time and by `CREATE CATALOG`, pointed at a host
#: that does not exist. `postgresql` is curated, so this also proves the properties are fine
#: -- what fails is the connection and nothing else.
UNREACHABLE: dict[str, Any] = {
    "name": "finance_pg",
    "connector": "postgresql",
    "properties": {
        "connection-url": "jdbc:postgresql://nosuchhost.invalid:5432/ledger",
        "connection-user": "trino_reader",
        "connection-password": "irrelevant",
    },
}

#: Reachable by construction: `memory` holds its data in the coordinator, so there is no
#: network between the probe and it.
REACHABLE: dict[str, Any] = {"name": "scratch", "connector": "memory", "properties": {}}


@pytest.fixture
async def blocking_client(
    settings: Settings,
    fake_kubernetes: FakeKubernetes,
    trino_validation: DockerContainer,
) -> AsyncIterator[AsyncClient]:
    """`applying_client`, with `catalog_connectivity_blocks_apply` on."""
    fake_kubernetes.attach_validation(trino_validation)
    app = create_app(settings.model_copy(update={"catalog_connectivity_blocks_apply": True}))
    app.state.kubernetes = fake_kubernetes
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="https://apchi") as client,
        app.router.lifespan_context(app),
    ):
        yield client


async def test_an_unreachable_catalog_is_a_warning_not_a_failure(
    applying_client: AsyncClient,
) -> None:
    """The default. The Candidate is fine, so the Validation passes -- and says why anyway."""
    await applying_client.post(CATALOGS, json=UNREACHABLE)

    verdict = await _validation(applying_client)

    assert verdict["outcome"] == "passed", verdict
    assert verdict["failures"] == []
    assert [(w["section"], w["resource"]) for w in verdict["warnings"]] == [
        ("catalogs", "finance_pg")
    ]


async def test_the_warning_carries_trinos_own_words(applying_client: AsyncClient) -> None:
    """Not a paraphrase. "The connection attempt failed" tells whoever has to fix this more
    than anything Apchi could write about it, and the distinction between a refused
    connection and a bad password lives entirely in that string."""
    await applying_client.post(CATALOGS, json=UNREACHABLE)

    verdict = await _validation(applying_client)

    assert "Error listing schemas for catalog finance_pg" in verdict["warnings"][0]["reason"]


async def test_a_reachable_catalog_warns_about_nothing(applying_client: AsyncClient) -> None:
    """The other half: a check that always fires is a check nobody reads."""
    await applying_client.post(CATALOGS, json=REACHABLE)

    verdict = await _validation(applying_client)

    assert verdict["outcome"] == "passed", verdict
    assert verdict["warnings"] == []


async def test_an_apply_succeeds_and_keeps_the_warning(applying_client: AsyncClient) -> None:
    """An Apply is what this must not break. The catalog is created on the Cluster, the
    Snapshot is committed, and the warning rides on the Apply record so an Operator sees it
    without having to run a separate Validation."""
    await applying_client.post(CATALOGS, json=UNREACHABLE)

    record = await _apply(applying_client)

    assert record["stage"] == "succeeded", record.get("failure_reason")
    assert [w["resource"] for w in record["warnings"]] == ["finance_pg"]


async def test_the_setting_makes_it_block(blocking_client: AsyncClient) -> None:
    """`catalog_connectivity_blocks_apply` moves the same finding into `failures`.

    For a deployment where the probe and the coordinator are known to share a network, so
    an unreachable catalog really is a broken configuration.
    """
    await blocking_client.post(CATALOGS, json=UNREACHABLE)

    verdict = await _validation(blocking_client)

    assert verdict["outcome"] == "failed", verdict
    assert verdict["warnings"] == []
    assert [(f["section"], f["resource"]) for f in verdict["failures"]] == [
        ("catalogs", "finance_pg")
    ]
