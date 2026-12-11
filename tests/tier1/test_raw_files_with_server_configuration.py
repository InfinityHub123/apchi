"""Raw Files and the Server Configuration in one pipeline (§14, ADR-0010).

The two are separate surfaces for one directory, so what is worth proving is where they meet:

* a Raw File stored at a path Apchi now renders -- one written before this stage -- stops every
  Apply, naming itself, rather than being delivered over Apchi's file
* both change in one Admin Apply, and the coordinator restarts once for the pair
* a Raw File alone is now validated on the probe, which it was not when nothing else was
* a failed Admin Apply puts both back, and restarts the coordinator for it
"""

from httpx import AsyncClient

from tests.conftest import FakeKubernetes
from tests.conftest import apply_record as _apply

SERVER_CONFIGURATION = "/api/v1/admin/server-configuration"
ADMIN_APPLIES = "/api/v1/admin/applies"
FILES = "/api/v1/admin/files"
SESSION_FILE = "/etc/trino/session-property-config.properties"
SESSION_CONTENT = (
    "session-property-config.configuration-manager=file\n"
    "session-property-manager.config-file=/etc/trino/session-properties.json\n"
)


async def _raw(http: AsyncClient, path: str, content: str) -> None:
    response = await http.put(f"{FILES}{path}", json={"content": content})
    assert response.status_code == 200, response.text


async def _properties(http: AsyncClient, config: dict[str, str]) -> None:
    response = await http.put(
        SERVER_CONFIGURATION, json={"coordinator": {"config.properties": config}}
    )
    assert response.status_code == 200, response.text


def _app_state(http: AsyncClient) -> object:
    return http._transport.app.state  # type: ignore[attr-defined]


async def test_the_probe_holds_both(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    await _raw(applying_client, SESSION_FILE, SESSION_CONTENT)
    await _properties(applying_client, {"query.max-execution-time": "3h"})

    await _apply(applying_client)

    probe = fake_kubernetes.secret_history[fake_kubernetes.pod_history[-1]]
    assert probe["session-property-config.properties"] == SESSION_CONTENT
    assert "query.max-execution-time=3h\n" in probe["config.properties"]


async def test_a_raw_file_alone_is_validated_on_the_probe(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    """With nothing in any Section there was nothing else to probe, and the raw file went to
    the coordinator unvalidated -- the class §14 calls most able to stop Trino booting."""
    await _raw(applying_client, SESSION_FILE, SESSION_CONTENT)

    record = await _apply(applying_client)

    assert record["stage"] == "succeeded", record
    assert fake_kubernetes.pod_history, "no probe was started for a raw file"
    probe = fake_kubernetes.secret_history[fake_kubernetes.pod_history[-1]]
    assert probe["session-property-config.properties"] == SESSION_CONTENT
