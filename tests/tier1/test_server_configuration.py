"""Trino's own files: the Admin's properties, rendered with the chart's wiring (ADR-0010).

What tier 1 can prove, against a faked Kubernetes and a real MongoDB and Trino:

* **the contract** -- what is stored, what is refused before anything is stored, and who may
  touch it at all
* **the rendering** -- wiring first and exactly as the settings say, then the Admin's keys
* **the pipeline** -- delivered on every Apply, a restart exactly when the rendered files
  differ from the coordinator's, the probe given the Admin's properties and never sizing, and
  the previous properties restored -- with a restart -- when an Admin Apply fails
* **the first write** -- written when absent, never rewritten when present

What it cannot prove is that Trino reads any of it, or refuses a bad property: the probe here
is a container started before the test. That is tier 2's, against a real cluster.
"""

from collections.abc import AsyncIterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from app.adapters.trino import Trino
from app.api.deps import caller
from app.auth.identity import Identity
from app.config import AuthMode, Settings
from app.main import create_app
from app.sections.server_configuration import (
    ACCESS_CONTROL_PATH,
    CATALOG_STORE_PROPERTIES,
    CONFIG_PROPERTIES,
    JVM_CONFIG,
    LOG_PROPERTIES,
    NODE_PROPERTIES,
    REFRESH_PERIOD,
    RULES_PATH,
    USER_MAPPING_PATH,
    WIRING,
    ServerConfiguration,
    render_coordinator,
)
from tests.conftest import FakeKubernetes
from tests.conftest import apply_record as _apply

SERVER_CONFIGURATION = "/api/v1/admin/server-configuration"
RENDERED = f"{SERVER_CONFIGURATION}/files"
ADMIN_APPLIES = "/api/v1/admin/applies"
APPLIES = "/api/v1/applies"
FILES = "/api/v1/admin/files"

ADMIN = Identity(subject="root", role="admin", via="password")
OPERATOR = Identity(subject="jo", role="operator", via="password")

SHARED_SECRET = "s3cret-web-ui-sessions"
PROPERTIES = {
    "config.properties": {
        "query.max-execution-time": "2h",
        "web-ui.shared-secret": SHARED_SECRET,
    },
    "log.properties": {"io.trino.plugin.postgresql": "DEBUG"},
}


def _body(coordinator: dict[str, dict[str, str]]) -> dict[str, Any]:
    return {"coordinator": coordinator}


async def _put(http: AsyncClient, coordinator: dict[str, dict[str, str]]) -> Any:
    return await http.put(SERVER_CONFIGURATION, json=_body(coordinator))


async def _serving(
    settings: Settings, fake: FakeKubernetes, who: Identity
) -> AsyncIterator[AsyncClient]:
    app = create_app(settings.model_copy(update={"auth_mode": AuthMode.PASSWORD}))
    app.dependency_overrides[caller] = lambda: who
    app.state.kubernetes = fake
    app.state.trinos = [Trino(url="http://127.0.0.1:1")]
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="https://apchi") as http,
        app.router.lifespan_context(app),
    ):
        yield http


@pytest.fixture
async def as_admin(
    settings: Settings, fake_kubernetes: FakeKubernetes
) -> AsyncIterator[AsyncClient]:
    async for http in _serving(settings, fake_kubernetes, ADMIN):
        yield http


@pytest.fixture
async def as_operator(
    settings: Settings, fake_kubernetes: FakeKubernetes
) -> AsyncIterator[AsyncClient]:
    async for http in _serving(settings, fake_kubernetes, OPERATOR):
        yield http


# --- the contract -----------------------------------------------------------------------------


async def test_nothing_is_set_until_an_admin_sets_it(as_admin: AsyncClient) -> None:
    response = await as_admin.get(SERVER_CONFIGURATION)

    assert response.status_code == 200, response.text
    empty = {"config.properties": {}, "node.properties": {}, "log.properties": {}}
    # The coordinator's Event Listener is one more file, and empty is no listener (#269).
    coordinator = {**empty, "event-listener.properties": {}}
    assert response.json() == {"coordinator": coordinator, "worker": empty}


async def test_properties_are_stored_by_the_file_trino_reads_them_from(
    as_admin: AsyncClient,
) -> None:
    """Keyed by the file name, dots and all, because that is what an Admin knows the property
    by -- the name of the file it goes in."""
    assert (await _put(as_admin, PROPERTIES)).status_code == 200

    stored = (await as_admin.get(SERVER_CONFIGURATION)).json()["coordinator"]

    assert stored["config.properties"] == PROPERTIES["config.properties"]
    assert stored["log.properties"] == PROPERTIES["log.properties"]
    assert stored["node.properties"] == {}


async def test_a_put_replaces_every_property_rather_than_merging(as_admin: AsyncClient) -> None:
    await _put(as_admin, PROPERTIES)
    await _put(as_admin, {"config.properties": {"query.max-run-time": "4h"}})

    stored = (await as_admin.get(SERVER_CONFIGURATION)).json()["coordinator"]

    assert stored["config.properties"] == {"query.max-run-time": "4h"}
    assert stored["log.properties"] == {}


@pytest.mark.parametrize(
    ("file", "key"),
    [(file, key) for file, keys in WIRING.items() for key in keys],
)
async def test_wiring_is_refused_and_names_what_owns_it(
    as_admin: AsyncClient, file: str, key: str
) -> None:
    """Every key the chart owns, one by one: a list checked only by example is a list one entry
    of which nobody has ever seen refused."""
    response = await _put(as_admin, {file: {key: "anything"}})

    assert response.status_code == 422, response.text
    assert f"{key} is wiring" in response.text
    assert WIRING[file][key] in response.text
    assert (await as_admin.get(SERVER_CONFIGURATION)).json()["coordinator"][file] == {}


@pytest.mark.parametrize(
    ("key", "value", "why"),
    [
        ("query.max-execution-time", "2h\ncoordinator=false", "line break"),
        ("query.max-execution-time", "2h\rcoordinator=false", "line break"),
        ("query.max-execution-time", "2h\\", "joins the next line"),
        ("query.max-execution-time", "2h\\\\\\", "joins the next line"),
        ("query.max\nexecution", "2h", "not a property name"),
        ("query.max-execution-time=3h", "2h", "not a property name"),
        ("query:max", "2h", "not a property name"),
        ("query max", "2h", "not a property name"),
        ("#query.max-execution-time", "2h", "not a property name"),
        ("!query.max-execution-time", "2h", "not a property name"),
        ("query\\max", "2h", "not a property name"),
        ("", "2h", "cannot be empty"),
        ("query.max-execution-time", "x" * (16 * 1024 + 1), "longer than"),
    ],
)
async def test_what_trino_would_read_differently_from_how_it_is_written_is_refused(
    as_admin: AsyncClient, key: str, value: str, why: str
) -> None:
    """Each of these would make the file Trino reads differ from the map the Admin wrote. The
    line break matters most: it adds a line of its own, and that line can be wiring."""
    response = await _put(as_admin, {"config.properties": {key: value}})

    assert response.status_code == 422, response.text
    assert why in response.text
    assert (await as_admin.get(SERVER_CONFIGURATION)).json()["coordinator"][
        "config.properties"
    ] == {}


@pytest.mark.parametrize(
    "value",
    [
        "jdbc:postgresql://db:5432/x?a=b",  # '=' and ':' are fine in a value
        "C:\\\\path",  # an escaped backslash, not a continuation
        "",
        "${ENV:SOME_VARIABLE}",
    ],
)
async def test_values_with_properties_syntax_in_them_are_accepted(
    as_admin: AsyncClient, value: str
) -> None:
    response = await _put(as_admin, {"config.properties": {"some.property": value}})

    assert response.status_code == 200, response.text


@pytest.mark.parametrize(
    "file",
    ["jvm.config", "catalog-store.properties", "access-control.properties", "extra.properties"],
)
async def test_files_that_are_not_the_admins_are_refused(as_admin: AsyncClient, file: str) -> None:
    """jvm.config is the chart's -- sizing travels in JDK_JAVA_OPTIONS -- and the catalog store
    and access-control files are wiring through and through. Anything else is a Raw File."""
    response = await _put(as_admin, {file: {"x": "y"}})

    assert response.status_code == 422, response.text


async def test_a_value_that_is_not_a_string_is_refused(as_admin: AsyncClient) -> None:
    response = await _put(as_admin, {"config.properties": {"query.max-queued-queries": 500}})  # type: ignore[dict-item]

    assert response.status_code == 422, response.text


async def test_a_file_with_too_many_properties_is_refused(as_admin: AsyncClient) -> None:
    response = await _put(
        as_admin, {"log.properties": {f"io.trino.x{i}": "DEBUG" for i in range(501)}}
    )

    assert response.status_code == 422, response.text
    assert "more than 500" in response.text


@pytest.mark.parametrize(
    ("method", "path"),
    [("GET", SERVER_CONFIGURATION), ("PUT", SERVER_CONFIGURATION), ("GET", RENDERED)],
)
async def test_an_operator_cannot_read_or_write_it(
    as_operator: AsyncClient, method: str, path: str
) -> None:
    """The properties can be credentials, and sizing a platform is the Admin's decision."""
    response = await as_operator.request(method, path, json=_body({}))

    assert response.status_code == 403, response.text


async def test_a_value_is_never_logged(
    as_admin: AsyncClient, caplog: pytest.LogCaptureFixture
) -> None:
    await _put(as_admin, PROPERTIES)

    assert SHARED_SECRET not in caplog.text
    assert "server_configuration" in caplog.text


# --- the rendering ----------------------------------------------------------------------------


async def test_the_rendered_files_are_wiring_then_the_admins_keys(as_admin: AsyncClient) -> None:
    """Exactly, line for line: a rendered file is what Trino reads, and a line in the wrong
    place -- an Admin key before the wiring it may not override -- is the bug this guards."""
    await _put(as_admin, PROPERTIES)

    files = (await as_admin.get(RENDERED)).json()["coordinator"]

    assert files[CONFIG_PROPERTIES] == (
        "coordinator=true\n"
        "http-server.http.port=8080\n"
        "discovery.uri=${ENV:TRINO_DISCOVERY_URI}\n"
        "catalog.management=dynamic\n"
        "catalog.store=file\n"
        f"http-server.authentication.insecure.user-mapping.file={USER_MAPPING_PATH}\n"
        "internal-communication.shared-secret=${ENV:TRINO_INTERNAL_SHARED_SECRET}\n"
        "query.max-memory=${ENV:TRINO_QUERY_MAX_MEMORY}\n"
        "query.max-memory-per-node=${ENV:TRINO_QUERY_MAX_MEMORY_PER_NODE}\n"
        "memory.heap-headroom-per-node=${ENV:TRINO_MEMORY_HEAP_HEADROOM_PER_NODE}\n"
        "node-scheduler.include-coordinator=false\n"
        "query.max-execution-time=2h\n"
        f"web-ui.shared-secret={SHARED_SECRET}\n"
    )
    assert files[LOG_PROPERTIES] == "io.trino.plugin.postgresql=DEBUG\n"
    assert (
        files[NODE_PROPERTIES]
        == "node.environment=production\nnode.data-dir=/data/trino\nnode.id=${ENV:HOSTNAME}\n"
    )
    assert files[JVM_CONFIG] == "-Djdk.attach.allowAttachSelf=true\n"
    assert files[CATALOG_STORE_PROPERTIES] == "catalog.config-dir=/data/trino/catalogs\n"
    assert files[ACCESS_CONTROL_PATH] == (
        f"access-control.name=file\nsecurity.config-file={RULES_PATH}\n{REFRESH_PERIOD}=30s\n"
    )
    assert set(files) == {
        CONFIG_PROPERTIES,
        LOG_PROPERTIES,
        NODE_PROPERTIES,
        JVM_CONFIG,
        CATALOG_STORE_PROPERTIES,
        ACCESS_CONTROL_PATH,
    }


async def test_an_admin_overrides_a_default_but_never_wiring(as_admin: AsyncClient) -> None:
    """`node-scheduler.include-coordinator` is a default, not wiring: a small Cluster may want
    its coordinator to work too."""
    await _put(as_admin, {"config.properties": {"node-scheduler.include-coordinator": "true"}})

    rendered = (await as_admin.get(RENDERED)).json()["coordinator"][CONFIG_PROPERTIES]

    assert "node-scheduler.include-coordinator=true\n" in rendered
    assert "node-scheduler.include-coordinator=false" not in rendered


def test_the_heap_is_never_in_jvm_config() -> None:
    """Measured on Trino 483: jvm.config is read after JDK_JAVA_OPTIONS and its last -Xmx wins,
    so a heap flag here would silently override the chart's sizing."""
    rendered = render_coordinator(ServerConfiguration(), Settings(_env_file=None))  # type: ignore[call-arg]

    assert "Xmx" not in rendered[JVM_CONFIG]
    assert "RAMPercentage" not in rendered[JVM_CONFIG]


@pytest.mark.parametrize(
    ("update", "expected", "absent"),
    [
        (
            {"trino_https_port": 8443},
            [
                "http-server.https.enabled=true",
                "http-server.https.port=8443",
                "http-server.https.keystore.path=/data/trino-https/keystore.pem",
                "http-server.authentication.allow-insecure-over-http=true",
                f"http-server.authentication.certificate.user-mapping.file={USER_MAPPING_PATH}",
                "http-server.authentication.type=CERTIFICATE",
            ],
            ["insecure.user-mapping"],
        ),
        ({"trino_process_forwarded": True}, ["http-server.process-forwarded=true"], []),
        # A Gateway alone decides nothing: whether it forwards headers is its installer's choice.
        ({"gateway_url": "http://gateway:8080"}, [], ["process-forwarded"]),
        (
            {
                "trino_https_port": 8443,
                "trino_https_truststore_path": "/data/trino-https/client-ca.pem",
            },
            ["http-server.https.truststore.path=/data/trino-https/client-ca.pem"],
            [],
        ),
        (
            {"trino_http_port": 9090},
            ["http-server.http.port=9090", "discovery.uri=${ENV:TRINO_DISCOVERY_URI}"],
            ["8080"],
        ),
        (
            {},
            [f"http-server.authentication.insecure.user-mapping.file={USER_MAPPING_PATH}"],
            ["https", "process-forwarded", "http-server.authentication.type", "truststore"],
        ),
    ],
)
def test_wiring_follows_the_settings_the_chart_passes(
    update: dict[str, Any], expected: list[str], absent: list[str]
) -> None:
    settings = Settings(_env_file=None).model_copy(update=update)  # type: ignore[call-arg]

    rendered = render_coordinator(ServerConfiguration(), settings)[CONFIG_PROPERTIES]

    for line in expected:
        assert f"{line}\n" in rendered
    for fragment in absent:
        assert fragment not in rendered


def test_a_truststore_reaches_the_jvm_and_nothing_else_does() -> None:
    settings = Settings(_env_file=None).model_copy(  # type: ignore[call-arg]
        update={"trino_java_truststore_path": "/etc/pki/java/truststore/cacerts"}
    )

    jvm = render_coordinator(ServerConfiguration(), settings)[JVM_CONFIG]

    assert jvm == (
        "-Djdk.attach.allowAttachSelf=true\n"
        "-Djavax.net.ssl.trustStore=/etc/pki/java/truststore/cacerts\n"
    )


def test_the_environment_and_refresh_period_come_from_the_settings() -> None:
    settings = Settings(_env_file=None).model_copy(  # type: ignore[call-arg]
        update={"trino_environment": "apchidev", "trino_security_refresh_period": "1s"}
    )

    rendered = render_coordinator(ServerConfiguration(), settings)

    assert "node.environment=apchidev\n" in rendered[NODE_PROPERTIES]
    assert f"{REFRESH_PERIOD}=1s\n" in rendered[ACCESS_CONTROL_PATH]


@pytest.mark.parametrize(
    ("variable", "value", "why"),
    [
        ("APCHI_TRINO_SECURITY_REFRESH_PERIOD", " ", "trino_security_refresh_period is required"),
        ("APCHI_TRINO_ENVIRONMENT", "Prod-1", "lowercase letters, digits and underscores"),
    ],
)
def test_wiring_trino_would_refuse_stops_apchi_starting(
    monkeypatch: pytest.MonkeyPatch, variable: str, value: str, why: str
) -> None:
    """Refused where the setting is named, rather than in a coordinator that will not start
    after the next Apply."""
    monkeypatch.setenv(variable, value)

    with pytest.raises(ValueError, match=why):
        Settings(_env_file=None)  # type: ignore[call-arg]


def test_the_paths_agree_with_the_sections_that_own_them() -> None:
    """Spelled out in the module to avoid an import cycle, so held equal here instead."""
    from app.sections.certificate_mapping.generator import MOUNT_PATH as mapping
    from app.sections.permissions.generator import MOUNT_PATH as rules
    from app.sections.permissions.generator import PROPERTIES_PATH
    from app.sections.permissions.generator import REFRESH_PERIOD as refresh

    assert (
        mapping,
        rules,
        PROPERTIES_PATH,
        refresh,
    ) == (USER_MAPPING_PATH, RULES_PATH, ACCESS_CONTROL_PATH, REFRESH_PERIOD)


# --- the pipeline -----------------------------------------------------------------------------


# --- the probe --------------------------------------------------------------------------------


def _probe_files(fake: FakeKubernetes) -> dict[str, str]:
    """What the most recent validation probe was given, by file name."""
    assert fake.pod_history, "no validation probe was started"
    return fake.secret_history[fake.pod_history[-1]]


async def test_an_admin_change_alone_is_validated_on_the_probe(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    """With nothing in any Section there is nothing else to probe -- and before this stage, an
    Admin Apply on such a Cluster went to the coordinator unvalidated."""
    await _put(applying_client, PROPERTIES)

    record = await _apply(applying_client)

    assert record["stage"] == "succeeded", record
    files = _probe_files(fake_kubernetes)
    assert "query.max-execution-time=2h\n" in files["config.properties"]
    assert files["log.properties"] == "io.trino.plugin.postgresql=DEBUG\n"


async def test_the_probe_is_given_no_sizing(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    """The probe has none of the sizing variables, and a reference to one stops Trino with
    "Environment variable is not set" (measured). Sizing is proved on the Cluster."""
    await _put(applying_client, PROPERTIES)

    await _apply(applying_client)

    assert "${ENV:TRINO_" not in str(_probe_files(fake_kubernetes))


async def test_the_probes_own_wiring_wins_over_the_admins(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    """The probe has no workers: a coordinator told not to schedule work would still boot, but
    the probe's wiring is what lets it read the files under test, so it is laid over the top."""
    await _put(
        applying_client,
        {
            "config.properties": {"node-scheduler.include-coordinator": "false"},
            "node.properties": {"node.internal-address-source": "FQDN"},
        },
    )

    await _apply(applying_client)

    files = _probe_files(fake_kubernetes)
    assert "node-scheduler.include-coordinator=true\n" in files["config.properties"]
    assert "node-scheduler.include-coordinator=false" not in files["config.properties"]
    assert files["node.properties"] == (
        "node.internal-address-source=FQDN\nnode.environment=apchi_probe\nnode.data-dir=/data/trino\n"
        "node.id=${ENV:HOSTNAME}\n"
    )


# --- the first write --------------------------------------------------------------------------


# --- export and import ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("log", "reason"),
    [
        (
            "2026-11-25T07:25:11.539Z\tERROR\tmain\tio.trino.server.Server\tConfiguration is "
            "invalid\n==========\n\nErrors:\n\n1) Configuration property 'query.max-memroy' was "
            "not used. Did you mean to use 'query.max-memory'?\n\n==========\n"
            "2026-11-25T07:25:11.600Z\tINFO\tmain\tio.trino.bootstrap.engine\tquery.max-memory\n",
            "1) Configuration property 'query.max-memroy' was not used",
        ),
        (
            "ERROR\tmain\tio.trino.server.Server\tConfiguration is invalid\nErrors:\n\n1) Invalid "
            "value '2hours' for type io.airlift.units.Duration (property "
            "'query.max-execution-time')\n",
            "1) Invalid value '2hours'",
        ),
    ],
)
def test_the_probe_quotes_the_line_trino_gives_its_reason_on(log: str, reason: str) -> None:
    """Measured on Trino 483: the reason is on a numbered line carrying none of the markers the
    excerpt used to look for, so an Admin was told only "Configuration is invalid"."""
    from app.pipeline.validation import _why

    assert reason in _why(log)
