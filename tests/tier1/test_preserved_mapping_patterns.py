"""Preserving a Cluster's existing mapping patterns while it migrates onto Apchi.

The first Admin values: applied through the pipeline, never recorded in a Snapshot
(invariant 9, section 14). Two things follow from that and are what these tests are about --
the file is the Operator's pattern *merged with* the Admin's, and an Apply that carries only
an Admin change creates no Snapshot.
"""

from httpx import AsyncClient

PATTERN = {"pattern": "(.*)@example\\.com", "user": "$1"}
LEGACY = {"pattern": "CN=(.*?),.*", "user": "$1"}
OLDER = {"pattern": "(.*)\\.clients\\.internal", "user": "$1", "case": "lower"}
CATALOG = {"name": "scratch", "connector": "memory", "properties": {}}


async def test_no_patterns_are_preserved_to_begin_with(client: AsyncClient) -> None:
    listed = await client.get("/api/v1/admin/certificate-mapping/preserved")

    assert listed.status_code == 200
    assert listed.json() == {"patterns": []}


async def test_an_admin_replaces_the_whole_list(client: AsyncClient) -> None:
    saved = await client.put(
        "/api/v1/admin/certificate-mapping/preserved", json={"patterns": [LEGACY, OLDER]}
    )

    assert saved.status_code == 200
    assert [p["pattern"] for p in saved.json()["patterns"]] == [LEGACY["pattern"], OLDER["pattern"]]
    listed = (await client.get("/api/v1/admin/certificate-mapping/preserved")).json()
    assert listed["patterns"][1]["case"] == "lower"


async def test_a_malformed_preserved_pattern_is_refused_naming_which_one(
    client: AsyncClient,
) -> None:
    """With several of them, "the pattern is invalid" does not say which pattern."""
    refused = await client.put(
        "/api/v1/admin/certificate-mapping/preserved",
        json={"patterns": [LEGACY, {"pattern": "(unclosed"}]},
    )

    assert refused.status_code == 422
    assert [d["property"] for d in refused.json()["details"]] == ["patterns[1].pattern"]
