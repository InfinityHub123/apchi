"""Apply: the merge request's files on a probe, then merged only if Trino accepts them."""

from httpx import AsyncClient

from app.config import Settings
from app.pipeline.validation import layout, missing
from tests.conftest import FakeKubernetes, applied, finished, repo_for

API = "/api/v1"


async def test_a_configuration_trino_accepts_merges(
    applying_client: AsyncClient, settings: Settings
) -> None:
    await applying_client.put(f"{API}/catalogs/scratch", json={"connector": "memory"})

    verdict = await applied(applying_client)

    assert verdict["state"] == "success", verdict
    files = (await repo_for(settings).load(settings.git_main_branch)).files
    assert files["catalogs/scratch.properties"] == "connector.name=memory\n"
    assert (await applying_client.get(f"{API}/review")).json()["changes"] == []


async def test_a_catalog_trino_refuses_fails_and_nothing_merges(
    applying_client: AsyncClient, settings: Settings, fake_kubernetes: FakeKubernetes
) -> None:
    body = {"connector": "memory", "properties": {"memory.max-data-per-nodee": "1GB"}}
    await applying_client.put(f"{API}/catalogs/scratch", json=body)

    verdict = await applied(applying_client)

    assert verdict["state"] == "failure"
    (failure,) = verdict["failures"]
    assert failure["file"] == "catalogs/scratch.properties"
    assert "memory.max-data-per-nodee" in failure["reason"]
    main = (await repo_for(settings).load(settings.git_main_branch)).files
    assert "catalogs/scratch.properties" not in main
    # The probe and its Secret are gone.
    assert fake_kubernetes.pods == {} and fake_kubernetes.secrets == {}


async def test_a_catalog_the_probe_cannot_reach_is_a_warning(
    applying_client: AsyncClient,
) -> None:
    body = {
        "connector": "postgresql",
        "properties": {
            "connection-url": "jdbc:postgresql://nowhere.invalid:5432/x",
            "connection-user": "u",
            "connection-password": "p",
        },
    }
    await applying_client.put(f"{API}/catalogs/finance", json=body)

    verdict = await applied(applying_client)

    assert verdict["state"] == "success", verdict
    assert [w["file"] for w in verdict["warnings"]] == ["catalogs/finance.properties"]


async def test_a_probe_that_will_not_start_names_the_file_trino_refused(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    await applying_client.put(f"{API}/admin/server/log", json={"properties": {"io.trino": "LOUD"}})
    fake_kubernetes.pod_problem = "CrashLoopBackOff: back-off"
    fake_kubernetes.pod_log = (
        "ERROR main io.trino.server.Server Invalid log level in /etc/trino/log.properties\n"
    )

    verdict = await applied(applying_client)

    (failure,) = verdict["failures"]
    assert failure["file"] == "server/log.properties"
    assert "Invalid log level" in failure["reason"]


def test_a_file_naming_a_certificate_the_configuration_lacks_fails_before_the_probe() -> None:
    files = {"catalogs/pg.properties": "sslcert=/etc/trino/certificates/gone.pem\n"}
    (failure,) = missing(files)
    assert failure.file == "catalogs/pg.properties"
    assert "/etc/trino/certificates/gone.pem" in failure.reason


def test_the_probe_reads_every_file_where_delivery_puts_it() -> None:
    placed = layout(
        {
            "server/config.properties": "a=1\nb=1\n",
            "server/worker.properties": "b=2\n",
            "server/coordinator.properties": "c=3\n",
            "server/log.properties": "io.trino=INFO\n",
            "access-control/rules.json": "{}",
            "certificate-mapping/user-mapping.json": "{}",
            "raw/x": "y",
            "catalogs/pg.properties": "connector.name=postgresql\n",
        }
    )

    config = placed["/etc/trino/config.properties"]
    assert "a=1\nb=2\nc=3\n" in config
    assert "catalog.management=dynamic\n" in config
    assert "insecure.user-mapping.file=/etc/trino/certificate-mapping/user-mapping.json" in config
    assert (
        "security.config-file=/etc/trino/access-control/rules.json"
        in (placed["/etc/trino/access-control.properties"])
    )
    assert placed["/etc/trino/raw/x"] == "y"
    assert placed["/etc/trino/log.properties"] == "io.trino=INFO\n"
    assert not any("catalogs" in path for path in placed)


async def test_edits_wait_while_an_apply_runs(applying_client: AsyncClient) -> None:
    """What merges is what was validated."""
    await applying_client.put(f"{API}/catalogs/scratch", json={"connector": "memory"})
    await applying_client.post(f"{API}/apply")

    response = await applying_client.put(f"{API}/catalogs/other", json={"connector": "memory"})

    assert response.status_code == 409
    await finished(applying_client)
