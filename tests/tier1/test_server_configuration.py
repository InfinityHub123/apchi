"""The Admin's properties for Trino's own files: what is refused, who may set them, and what the
validation probe is given."""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.api.deps import caller
from app.auth.identity import Identity
from app.config import AuthMode, Settings
from app.main import create_app
from tests.conftest import FakeKubernetes, apply_record

PATH = "/api/v1/admin/server-configuration"
ADMIN = Identity(subject="ada", role="admin", via="password")
OPERATOR = Identity(subject="otto", role="operator", via="password")
LISTENER = {
    "event-listener.name": "http",
    "http-event-listener.connect-ingest-uri": "http://audit.example.invalid:8080/events",
}


async def _put(http: AsyncClient, **fields: dict[str, str]) -> Any:
    return await http.put(PATH, json=fields)


async def _serving(
    settings: Settings, fake: FakeKubernetes, who: Identity
) -> AsyncIterator[AsyncClient]:
    app = create_app(
        settings.model_copy(
            update={
                "auth_mode": AuthMode.PASSWORD,
                "auth_password": "x",
                "auth_session_key": "k",
            }
        )
    )
    app.dependency_overrides[caller] = lambda: who
    app.state.kubernetes = fake
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="https://apchi") as http,
        app.router.lifespan_context(app),
    ):
        yield http


@pytest.fixture
async def as_operator(
    settings: Settings, fake_kubernetes: FakeKubernetes
) -> AsyncIterator[AsyncClient]:
    async for http in _serving(settings, fake_kubernetes, OPERATOR):
        yield http


async def test_properties_are_stored_and_read_back(client: AsyncClient) -> None:
    put = await _put(
        client,
        config_properties={"query.max-execution-time": "2h"},
        log_properties={"io.trino.plugin.postgresql": "DEBUG"},
    )

    assert put.status_code == 200, put.text
    read = (await client.get(PATH)).json()
    assert read["config_properties"] == {"query.max-execution-time": "2h"}
    assert read["log_properties"] == {"io.trino.plugin.postgresql": "DEBUG"}
    assert read["worker_config_properties"] == {}


@pytest.mark.parametrize(
    "key",
    [
        "coordinator",
        "discovery.uri",
        "query.max-memory-per-node",
        "internal-communication.shared-secret",
        "catalog.management",
        "management.user",
        "http-server.authentication.type",
        "http-server.authentication.password.user-mapping.pattern",
    ],
)
async def test_what_the_chart_or_apchi_sets_is_refused(client: AsyncClient, key: str) -> None:
    refused = await _put(client, config_properties={key: "x"})

    assert refused.status_code == 422
    assert key in refused.text


@pytest.mark.parametrize(
    "value",
    ["2h\ncoordinator=false", "ends\\", "{{ .Release.Name }}"],
    ids=["line-break", "backslash", "template"],
)
async def test_a_value_trino_or_helm_would_read_differently_is_refused(
    client: AsyncClient, value: str
) -> None:
    refused = await _put(client, config_properties={"query.max-execution-time": value})

    assert refused.status_code == 422


async def test_a_key_trino_would_misread_is_refused(client: AsyncClient) -> None:
    refused = await _put(client, config_properties={"a key": "x"})

    assert refused.status_code == 422
    assert "a key" in refused.text


async def test_a_listener_needs_its_plugin_name(client: AsyncClient) -> None:
    refused = await _put(
        client, event_listener_properties={"http-event-listener.log-completed": "true"}
    )

    assert refused.status_code == 422
    assert "event-listener.name is required" in refused.text


async def test_a_curated_listener_missing_a_required_property_is_refused(
    client: AsyncClient,
) -> None:
    refused = await _put(client, event_listener_properties={"event-listener.name": "http"})

    assert refused.status_code == 422
    assert "connect-ingest-uri" in refused.text


async def test_a_listener_apchi_has_no_schema_for_is_left_to_trino(client: AsyncClient) -> None:
    accepted = await _put(
        client, event_listener_properties={"event-listener.name": "custom", "any.thing": "1"}
    )

    assert accepted.status_code == 200, accepted.text


async def test_an_operator_cannot_read_or_write_it(as_operator: AsyncClient) -> None:
    assert (await as_operator.get(PATH)).status_code == 403
    assert (await _put(as_operator, log_properties={"io.trino": "DEBUG"})).status_code == 403


async def test_the_probe_is_given_the_properties_and_the_listener(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    """A property Trino refuses, or a listener it will not load, is a coordinator that will not
    start, so both are proved on the probe."""
    await _put(
        applying_client,
        config_properties={"query.max-execution-time": "2h"},
        event_listener_properties=LISTENER,
    )

    record = await apply_record(applying_client)

    assert record["stage"] == "succeeded", record
    probe = fake_kubernetes.secret_history[fake_kubernetes.pod_history[-1]]
    assert "query.max-execution-time=2h\n" in probe["config.properties"]
    assert probe["event-listener.properties"].startswith("event-listener.name=http\n")


async def test_roles_that_disagree_are_proved_apart(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    """One probe cannot hold two values of one key, so the workers' get a probe of their own."""
    await _put(
        applying_client,
        coordinator_config_properties={"task.concurrency": "4"},
        worker_config_properties={"task.concurrency": "16"},
    )

    record = await apply_record(applying_client)

    assert record["stage"] == "succeeded", record
    assert any(name.endswith("-workers") for name in fake_kubernetes.pod_history)
