"""Raw files: a name and its content, delivered into /etc/trino/raw, never listed or logged."""

import logging
from collections.abc import AsyncIterator

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.deps import caller
from app.auth.identity import Identity
from app.config import AuthMode, Settings
from app.main import create_app
from app.sections.raw_files import MAX_FILES, SECRET_MAX_BYTES
from tests.conftest import FakeKubernetes, apply_record, store_for

FILES = "/api/v1/admin/files"
CONTENT = '{"rules": []}\n'


async def _write(http: AsyncClient, name: str, content: str = CONTENT) -> object:
    return await http.put(f"{FILES}/{name}", json={"content": content})


@pytest.fixture
async def as_operator(
    settings: Settings, fake_kubernetes: FakeKubernetes
) -> AsyncIterator[AsyncClient]:
    app = create_app(
        settings.model_copy(
            update={"auth_mode": AuthMode.PASSWORD, "auth_password": "x", "auth_session_key": "k"}
        )
    )
    app.dependency_overrides[caller] = lambda: Identity(
        subject="otto", role="operator", via="password"
    )
    app.state.kubernetes = fake_kubernetes
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="https://apchi") as http,
        app.router.lifespan_context(app),
    ):
        yield http


async def test_a_file_is_written_listed_and_removed(client: AsyncClient) -> None:
    written = await _write(client, "rules.json")

    assert written.status_code == 200, written.text  # type: ignore[attr-defined]
    assert (await client.get(FILES)).json() == [
        {"name": "rules.json", "path": "/etc/trino/raw/rules.json", "bytes": len(CONTENT)}
    ]
    assert (await client.delete(f"{FILES}/rules.json")).status_code == 204
    assert (await client.get(FILES)).json() == []


async def test_writing_a_name_twice_replaces(client: AsyncClient) -> None:
    await _write(client, "rules.json", "first\n")
    await _write(client, "rules.json", "second\n")

    assert [f["bytes"] for f in (await client.get(FILES)).json()] == [len("second\n")]


async def test_removing_what_is_not_there_is_a_404(client: AsyncClient) -> None:
    assert (await client.delete(f"{FILES}/missing.json")).status_code == 404


async def test_the_content_is_a_secret_in_vault_and_never_logged(
    client: AsyncClient, settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    secret = "password=never-anywhere-but-vault\n"
    with caplog.at_level(logging.DEBUG):
        await _write(client, "auth.properties", secret)

    assert "never-anywhere-but-vault" not in caplog.text
    assert "never-anywhere-but-vault" not in (await client.get(FILES)).text
    store = store_for(settings)
    committed = await store.git.read("apchi-candidate", "apchi/admin.yaml")
    assert committed is not None and "never-anywhere-but-vault" not in committed[0]


@pytest.mark.parametrize("name", [".hidden", "a b", "a/b", "-x", "x" * 254])
async def test_a_name_that_is_not_one_file_is_refused(client: AsyncClient, name: str) -> None:
    refused = await _write(client, name)

    assert refused.status_code in (404, 422), refused.text  # type: ignore[attr-defined]


async def test_template_syntax_is_refused(client: AsyncClient) -> None:
    """Helm renders the Secret holding raw files as a template."""
    refused = await _write(client, "x.json", "{{ .Release.Name }}")

    assert refused.status_code == 422  # type: ignore[attr-defined]


async def test_the_number_of_files_is_bounded(client: AsyncClient) -> None:
    for i in range(MAX_FILES):
        assert (await _write(client, f"f{i}.json", "x")).status_code == 200  # type: ignore[attr-defined]

    refused = await _write(client, "one-more.json", "x")

    assert refused.status_code == 422  # type: ignore[attr-defined]
    assert str(MAX_FILES) in refused.json()["message"]  # type: ignore[attr-defined]


async def test_files_that_would_outgrow_their_secret_are_refused(client: AsyncClient) -> None:
    chunk = "x" * (200 * 1024)
    for i in range(SECRET_MAX_BYTES // len(chunk)):
        await _write(client, f"big{i}.json", chunk)

    refused = await _write(client, "one-byte-more.json", chunk)

    assert refused.status_code == 422  # type: ignore[attr-defined]


async def test_an_operator_cannot_reach_these_routes(as_operator: AsyncClient) -> None:
    assert (await as_operator.get(FILES)).status_code == 403
    assert (await _write(as_operator, "x.json")).status_code == 403  # type: ignore[attr-defined]


async def test_a_raw_file_is_proved_on_the_probe_where_the_cluster_reads_it(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    """A raw file alone can stop Trino starting, so it starts a probe of its own."""
    await _write(applying_client, "rules.json")

    record = await apply_record(applying_client)

    assert record["stage"] == "succeeded", record
    probe = fake_kubernetes.pod_manifests[fake_kubernetes.pod_history[-1]]
    mounts = probe["spec"]["containers"][0]["volumeMounts"]
    assert any(m["mountPath"] == "/etc/trino/raw/rules.json" for m in mounts)
    secret = fake_kubernetes.secret_history[fake_kubernetes.pod_history[-1]]
    assert secret["rules.json"] == CONTENT
