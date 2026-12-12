"""Each Section through the API: what an edit writes to the repository, in Trino's own format."""

import io
import json
import zipfile
from datetime import UTC, datetime, timedelta

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from httpx import AsyncClient

from app.config import Settings
from app.repo import Repo
from tests.conftest import repo_for

API = "/api/v1"
PG = {
    "connector": "postgresql",
    "properties": {
        "connection-url": "jdbc:postgresql://db:5432/x",
        "connection-user": "trino",
        "connection-password": "s3cret",
    },
}


@pytest.fixture
def repo(settings: Settings) -> Repo:
    return repo_for(settings)


async def _stored(repo: Repo, path: str) -> str | None:
    request = await repo.merge_request()
    found = None if request is None else (await repo.git.files(request.branch)).get(path)
    return None if found is None else found[0]


async def test_a_catalog_is_a_properties_file_with_its_secret_in_vault(
    client: AsyncClient, repo: Repo
) -> None:
    created = await client.put(f"{API}/catalogs/finance", json=PG)
    assert created.status_code == 200, created.text

    stored = await _stored(repo, "catalogs/finance.properties")
    assert stored is not None
    assert stored.startswith("connector.name=postgresql\n")
    assert "s3cret" not in stored
    listed = (await client.get(f"{API}/catalogs")).json()
    assert listed == [{"name": "finance", **PG}]

    assert (await client.delete(f"{API}/catalogs/finance")).status_code == 204
    assert await _stored(repo, "catalogs/finance.properties") is None


async def test_the_first_change_brings_the_access_rules_with_it(
    client: AsyncClient, repo: Repo
) -> None:
    """They are what let only delivery create and drop catalogs."""
    await client.put(f"{API}/catalogs/finance", json=PG)

    rules = json.loads(await _stored(repo, "access-control/rules.json") or "{}")
    assert rules["catalogs"][0] == {"user": "^apchi$", "allow": "owner"}


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("system", PG),
        ("finance", {"connector": "memory", "properties": {"connector.name": "x"}}),
        ("finance", {"connector": "memory", "properties": {"a": "line\nbreak"}}),
    ],
)
async def test_a_catalog_that_cannot_be_written_is_refused(
    client: AsyncClient, name: str, body: dict[str, object]
) -> None:
    assert (await client.put(f"{API}/catalogs/{name}", json=body)).status_code == 422


async def test_grants_are_anchored_rules_read_back_as_grants(
    client: AsyncClient, repo: Repo
) -> None:
    grant = {"identity": "a.b", "catalog": "finance", "schema": "s", "privileges": ["SELECT"]}
    assert (await client.put(f"{API}/permissions/grants", json=[grant])).status_code == 200

    rules = json.loads(await _stored(repo, "access-control/rules.json") or "{}")
    assert {
        "user": "^a\\.b$",
        "catalog": "^finance$",
        "schema": "^s$",
        "privileges": ["SELECT"],
    } in rules["tables"]
    read = (await client.get(f"{API}/permissions")).json()
    assert read == {"grants": [{**grant, "table": None}], "enforced": False}

    await client.put(f"{API}/admin/permissions/enforced", params={"enforced": True})
    rules = json.loads(await _stored(repo, "access-control/rules.json") or "{}")
    assert {
        "privileges": ["SELECT", "INSERT", "UPDATE", "DELETE", "OWNERSHIP", "GRANT_SELECT"]
    } not in rules["tables"]
    assert (await client.get(f"{API}/permissions")).json()["enforced"] is True


async def test_resource_groups_are_trinos_own_json(client: AsyncClient, repo: Repo) -> None:
    groups = {
        "rootGroups": [
            {
                "name": "global",
                "hardConcurrencyLimit": 10,
                "maxQueued": 100,
                "subGroups": [{"name": "etl", "hardConcurrencyLimit": 2, "maxQueued": 10}],
            }
        ],
        "selectors": [{"user": "etl_.*", "group": "global.etl"}, {"group": "global"}],
    }
    assert (await client.put(f"{API}/resource-groups", json=groups)).status_code == 200

    assert json.loads(await _stored(repo, "resource-groups/resource-groups.json") or "") == groups
    assert (await client.get(f"{API}/resource-groups")).json() == groups


async def test_resource_groups_trino_would_refuse_are_refused(client: AsyncClient) -> None:
    groups = {
        "rootGroups": [
            {"name": "g", "hardConcurrencyLimit": 1, "maxQueued": 1, "hardCpuLimit": "1h"}
        ],
        "selectors": [],
    }
    response = await client.put(f"{API}/resource-groups", json=groups)
    assert response.status_code == 422
    assert "cpuQuotaPeriod" in response.text


async def test_the_certificate_mapping_is_trinos_own_json(client: AsyncClient, repo: Repo) -> None:
    mapping = {"rules": [{"pattern": "CN=(.*),OU=x", "case": "lower"}]}
    assert (await client.put(f"{API}/certificate-mapping", json=mapping)).status_code == 200

    assert json.loads(await _stored(repo, "certificate-mapping/user-mapping.json") or "") == mapping
    assert (await client.delete(f"{API}/certificate-mapping")).status_code == 204
    assert (await client.get(f"{API}/certificate-mapping")).status_code == 404


def _bundle(common_name: str = "trino-reader") -> bytes:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])
    now = datetime.now(UTC)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now)
        .not_valid_after(now + timedelta(days=10))
        .sign(key, hashes.SHA256())
    )
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        zipped.writestr("client.crt", certificate.public_bytes(serialization.Encoding.PEM))
        zipped.writestr(
            "client.key",
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.TraditionalOpenSSL,
                serialization.NoEncryption(),
            ),
        )
    return archive.getvalue()


async def test_a_client_certificate_is_a_pem_and_a_key_kept_in_vault(
    client: AsyncClient, repo: Repo
) -> None:
    uploaded = await client.put(
        f"{API}/client-certificates/finance", files={"archive": ("b.zip", _bundle())}
    )
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["certificate_path"] == "/etc/trino/certificates/finance.pem"
    assert uploaded.json()["status"] == "expiring"

    assert (await _stored(repo, "certificates/finance.pem") or "").startswith(
        "-----BEGIN CERTIFICATE"
    )
    assert (await _stored(repo, "certificates/finance.key") or "").startswith("<path:")
    expiring = await client.get(f"{API}/client-certificates", params={"status": "expiring"})
    assert [c["name"] for c in expiring.json()] == ["finance"]


async def test_a_certificate_a_catalog_names_cannot_be_removed(client: AsyncClient) -> None:
    await client.put(f"{API}/client-certificates/finance", files={"archive": ("b.zip", _bundle())})
    properties = {**PG["properties"], "sslcert": "/etc/trino/certificates/finance.pem"}  # type: ignore[dict-item]
    await client.put(f"{API}/catalogs/finance", json={**PG, "properties": properties})

    refused = await client.delete(f"{API}/client-certificates/finance")
    assert refused.status_code == 409
    assert "catalogs/finance.properties" in refused.text


async def test_server_properties_the_platform_sets_are_refused(client: AsyncClient) -> None:
    for key in ("query.max-memory", "http-server.authentication.type", "catalog.management"):
        response = await client.put(f"{API}/admin/server/config", json={"properties": {key: "1"}})
        assert response.status_code == 422, key


async def test_server_properties_are_trinos_own_file(client: AsyncClient, repo: Repo) -> None:
    body = {"properties": {"query.max-run-time": "1h", "some.password": "x"}}
    assert (await client.put(f"{API}/admin/server/coordinator", json=body)).status_code == 200

    stored = await _stored(repo, "server/coordinator.properties") or ""
    assert stored.startswith("query.max-run-time=1h\nsome.password=<path:")
    assert (await client.get(f"{API}/admin/server/coordinator")).json() == body


async def test_a_raw_file_is_listed_without_its_content(client: AsyncClient, repo: Repo) -> None:
    put = await client.put(f"{API}/admin/files/rules.json", json={"content": '{"a": 1}'})
    assert put.status_code == 200

    assert (await client.get(f"{API}/admin/files")).json() == [
        {"name": "rules.json", "path": "/etc/trino/raw/rules.json", "bytes": 8}
    ]
    assert (await _stored(repo, "raw/rules.json") or "").startswith("<path:")
    assert (await client.delete(f"{API}/admin/files/rules.json")).status_code == 204
