"""What Apchi commits for Argo CD, rendered through the official Trino chart it is written for."""

import subprocess
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.config import Settings
from app.delivery import dump, render
from app.sections.admin import AdminValues

#: The official chart the values are written for, and tested against.
CHART = "trino"
CHART_REPOSITORY = "https://trinodb.github.io/charts"
CHART_VERSION = "1.45.0"

SECRET_PATH = "catalogs/finance/properties/connection-password"
HEADER_PATH = (
    "admin/server_configuration/event_listener_properties/http-event-listener.connect-http-headers"
)


def ref(path: str, version: int) -> dict[str, Any]:
    return {"vault": path, "version": version}


def placeholder(path: str, version: int) -> str:
    return f"<path:kv/data/trino/{path}#value#{version}>"


def _stored(header_version: int = 2) -> dict[str, Any]:
    admin = AdminValues().model_dump(mode="json")
    admin["server_configuration"]["log_properties"] = {"io.trino": "INFO"}
    admin["server_configuration"]["event_listener_properties"] = {
        "event-listener.name": "http",
        "http-event-listener.connect-ingest-uri": "http://audit:8080",
        "http-event-listener.connect-http-headers": ref(HEADER_PATH, header_version),
    }
    admin["raw_files"] = {"extra.json": ref("admin/raw_files/extra.json", 1)}
    return {
        "catalogs": {
            "finance": {
                "connector": "postgresql",
                "properties": {
                    "connection-url": "jdbc:postgresql://db:5432/finance",
                    "connection-user": "trino",
                    "connection-password": ref(SECRET_PATH, 3),
                },
            }
        },
        "client_certificates": {
            "finance-client": {
                "certificate": "-----BEGIN CERTIFICATE-----\nx\n-----END CERTIFICATE-----\n",
                "private_key": ref("client_certificates/finance-client/private_key", 1),
            }
        },
        "certificate_mapping": {},
        "permissions": {},
        "resource_groups": {"global": {"hard_concurrency_limit": 10, "max_queued": 100}},
        "admin": admin,
    }


SETTINGS = Settings(gateway_url="http://trino-gateway:8080", certificate_authentication=True)


@pytest.fixture(scope="module")
def chart(tmp_path_factory: pytest.TempPathFactory) -> Path:
    where = tmp_path_factory.mktemp("chart")
    subprocess.run(
        ["helm", "pull", CHART, "--repo", CHART_REPOSITORY, "--version", CHART_VERSION,
         "--untar", "--destination", str(where)],
        check=True, capture_output=True,
    )  # fmt: skip
    return where / CHART


def _template(chart: Path, release: str, values: dict[str, Any], tmp: Path) -> list[dict[str, Any]]:
    file = tmp / f"{release}.yaml"
    file.write_text(dump(values))
    out = subprocess.run(
        ["helm", "template", release, str(chart), "-f", str(file)],
        check=True, capture_output=True, text=True,
    ).stdout  # fmt: skip
    return [doc for doc in yaml.safe_load_all(out) if doc]


def _by(documents: list[dict[str, Any]]) -> dict[tuple[str, str], dict[str, Any]]:
    return {(doc["kind"], doc["metadata"]["name"]): doc for doc in documents}


@pytest.fixture(scope="module")
def rendered(chart: Path, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Any]:
    values = render(_stored(), SETTINGS, placeholder)
    yield _by(_template(chart, "trino-a", values, tmp_path_factory.mktemp("a")))


def test_no_secret_value_is_rendered_only_placeholders(rendered: Any) -> None:
    catalogs = rendered[("Secret", "trino-a-apchi-catalogs")]["stringData"]
    assert f"connection-password={placeholder(SECRET_PATH, 3)}" in catalogs["finance.properties"]
    keys = rendered[("Secret", "trino-a-apchi-certificates")]["stringData"]
    assert keys["finance-client.key"].startswith("<path:")


def test_a_secret_in_a_property_is_a_versioned_variable(chart: Path, tmp_path: Path) -> None:
    """The chart renders properties into ConfigMaps, so they name a variable an env Secret
    supplies. A rotation changes the name, so the chart's checksum restarts the pods onto it."""

    def listener(version: int) -> tuple[str, dict[str, str]]:
        values = render(_stored(version), SETTINGS, placeholder)
        documents = _by(_template(chart, "trino-a", values, tmp_path))
        text = documents[("ConfigMap", "trino-a-trino-coordinator")]["data"][
            "event-listener.properties"
        ]
        return text, documents[("Secret", "trino-a-apchi-env")]["stringData"]

    first, env = listener(2)
    second, _ = listener(3)
    (name,) = env
    assert f"connect-http-headers=${{ENV:{name}}}" in first
    assert env[name] == placeholder(HEADER_PATH, 2)
    assert first != second


def test_catalogs_are_dynamic_and_none_comes_from_the_chart(rendered: Any) -> None:
    coordinator = rendered[("ConfigMap", "trino-a-trino-coordinator")]["data"]
    assert "catalog.management=dynamic" in coordinator["config.properties"]
    assert "catalog.store=file" in coordinator["config.properties"]
    assert coordinator["catalog-store.properties"] == "catalog.config-dir=/data/trino/catalogs\n"
    assert ("ConfigMap", "trino-a-trino-catalog") not in rendered


def test_the_coordinator_drains_before_it_stops(rendered: Any) -> None:
    deployment = rendered[("Deployment", "trino-a-trino-coordinator")]["spec"]
    pod = deployment["template"]["spec"]
    container = pod["containers"][0]
    assert deployment["strategy"] == {"type": "Recreate"}
    assert pod["terminationGracePeriodSeconds"] == SETTINGS.drain_timeout_seconds
    assert deployment["progressDeadlineSeconds"] > SETTINGS.drain_timeout_seconds
    assert container["lifecycle"]["preStop"]["exec"]["command"][-1] == "/etc/trino/apchi-drain.sh"
    drain = rendered[("ConfigMap", "trino-a-trino-coordinator")]["data"]["apchi-drain.sh"]
    assert "backend='trino-a'" in drain and "gateway='http://trino-gateway:8080'" in drain


def test_workers_finish_their_tasks_before_they_stop(rendered: Any) -> None:
    worker = rendered[("Deployment", "trino-a-trino-worker")]["spec"]["template"]["spec"]
    assert "preStop" in worker["containers"][0]["lifecycle"]


def test_the_sync_takes_the_lock_first_and_releases_it_last(rendered: Any) -> None:
    def hook(name: str) -> tuple[str, int]:
        annotations = rendered[("Job", f"trino-a-apchi-{name}")]["metadata"]["annotations"]
        return annotations["argocd.argoproj.io/hook"], int(
            annotations["argocd.argoproj.io/sync-wave"]
        )

    assert hook("lock") == ("Sync", -1)
    assert [hook(name) for name in ("catalogs", "verify", "unlock")] == [
        ("PostSync", 0),
        ("PostSync", 1),
        ("PostSync", 2),
    ]


def test_two_clusters_share_no_object(chart: Path, tmp_path: Path) -> None:
    """Two Applications managing one object take it from each other forever."""
    values = render(_stored(), SETTINGS, placeholder)
    a = set(_by(_template(chart, "trino-a", values, tmp_path)))
    b = set(_by(_template(chart, "trino-b", values, tmp_path)))
    assert a.isdisjoint(b), sorted(a & b)


def test_the_mapping_is_delivered_only_under_certificate_authentication(
    chart: Path, tmp_path: Path
) -> None:
    without = render(_stored(), Settings(), placeholder)
    coordinator = _by(_template(chart, "trino-a", without, tmp_path))[
        ("ConfigMap", "trino-a-trino-coordinator")
    ]["data"]
    assert "user-mapping.json" not in coordinator
    assert "user-mapping" not in coordinator["config.properties"]


def test_every_script_parses(rendered: Any) -> None:
    scripts = [
        job["spec"]["template"]["spec"]["containers"][0]["command"][-1]
        for (kind, _), job in rendered.items()
        if kind == "Job" and "apchi" in job["metadata"]["name"]
    ]
    coordinator = rendered[("ConfigMap", "trino-a-trino-coordinator")]["data"]
    scripts += [coordinator["apchi-drain.sh"], coordinator["apchi-rejoin.sh"]]
    for script in scripts:
        subprocess.run(["bash", "-n"], input=script, text=True, check=True)


def test_every_container_apchi_adds_to_the_cluster_is_restricted(rendered: Any) -> None:
    """The Jobs and the coordinator's init container run in Trino's namespace, which may enforce
    Kubernetes' restricted Pod Security level."""
    restricted = {
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    coordinator = rendered[("Deployment", "trino-a-trino-coordinator")]["spec"]["template"]["spec"]
    containers = [c for c in coordinator["initContainers"] if c["name"].startswith("apchi")]
    for (kind, name), job in rendered.items():
        if kind == "Job" and "-apchi-" in name:
            pod = job["spec"]["template"]["spec"]
            assert pod["securityContext"]["runAsNonRoot"], name
            containers += pod["containers"]
    assert containers
    for container in containers:
        context = container["securityContext"]
        assert {key: context[key] for key in restricted} == restricted, container["name"]
