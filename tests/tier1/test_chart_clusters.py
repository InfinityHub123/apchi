"""Several Trino clusters from one chart, as charts/apchi renders them.

Each cluster gets its own Deployments, Service and disruption budget, selecting only its own
pods; every cluster mounts the same Secrets; and Apchi is told about each, by the names the
render gives them. One cluster is today's install, name for name.
"""

import json
import subprocess
from pathlib import Path
from typing import Any

import yaml

from app.config import TrinoCluster

CHART = Path(__file__).resolve().parents[2] / "charts" / "apchi"
BASE = ("--values", str(CHART / "ci" / "https.yaml"))
TWO = (
    "--set",
    "trino.clusters[0].name=a",
    "--set",
    "trino.clusters[0].nodeSelector.zone=z1",
    "--set",
    "trino.clusters[1].name=b",
)


def _helm(*values: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["helm", "template", "rel", str(CHART), *BASE, *values], capture_output=True, text=True
    )


def _render(*values: str) -> list[dict[str, Any]]:
    finished = _helm(*values)
    assert finished.returncode == 0, finished.stderr
    return [d for d in yaml.safe_load_all(finished.stdout) if d]


def _named(documents: list[dict[str, Any]], kind: str) -> dict[str, dict[str, Any]]:
    return {d["metadata"]["name"]: d for d in documents if d["kind"] == kind}


def _env(deployment: dict[str, Any]) -> dict[str, str]:
    container = deployment["spec"]["template"]["spec"]["containers"][0]
    return {e["name"]: e.get("value", "") for e in container.get("env", [])}


def _clusters(documents: list[dict[str, Any]]) -> list[TrinoCluster]:
    apchi = next(
        d
        for d in documents
        if d["kind"] == "Deployment" and _env(d).get("APCHI_CLUSTERS") is not None
    )
    return [TrinoCluster.model_validate(c) for c in json.loads(_env(apchi)["APCHI_CLUSTERS"])]


def test_one_cluster_keeps_todays_names() -> None:
    documents = _render()

    assert _clusters(documents) == [
        TrinoCluster(
            name="trino",
            url="http://trino:8080",
            coordinator_deployment_name="trino-coordinator",
            worker_deployment_name="trino-worker",
        )
    ]
    assert set(_named(documents, "Service")) >= {"trino"}
    for deployment in ("trino-coordinator", "trino-worker"):
        pod = _named(documents, "Deployment")[deployment]
        assert "apchi/cluster" not in pod["spec"]["selector"]["matchLabels"]
        assert _env(pod)["TRINO_DISCOVERY_URI"] == "http://trino:8080"


def test_two_clusters_render_two_of_everything_from_one_set_of_secrets() -> None:
    documents = _render(*TWO)
    deployments = _named(documents, "Deployment")
    services = _named(documents, "Service")

    clusters = _clusters(documents)
    assert [c.name for c in clusters] == ["trino-a", "trino-b"]
    for cluster in clusters:
        coordinator = deployments[cluster.coordinator_deployment_name]
        worker = deployments[cluster.worker_deployment_name]
        assert cluster.url == f"http://{cluster.name}:8080"
        # Each worker announces itself to its own cluster's coordinator Service.
        assert _env(worker)["TRINO_DISCOVERY_URI"] == cluster.url
        assert _env(coordinator)["TRINO_DISCOVERY_URI"] == cluster.url
        # And that Service selects this cluster's coordinator and no other.
        selector = services[cluster.name]["spec"]["selector"]
        assert selector["apchi/cluster"] == cluster.name.removeprefix("trino-")
        for name, deployment in deployments.items():
            labels = deployment["spec"]["template"]["metadata"]["labels"]
            selected = all(labels.get(k) == v for k, v in selector.items())
            assert selected == (name == cluster.coordinator_deployment_name), name

    def secrets(deployment: dict[str, Any]) -> set[str]:
        volumes = deployment["spec"]["template"]["spec"]["volumes"]
        return {v["secret"]["secretName"] for v in volumes if "secret" in v}

    assert secrets(deployments["trino-a-coordinator"]) == secrets(
        deployments["trino-b-coordinator"]
    )
    assert secrets(deployments["trino-a-worker"]) == secrets(deployments["trino-b-worker"])


def test_a_cluster_is_scheduled_where_it_says() -> None:
    deployments = _named(_render(*TWO), "Deployment")

    for role in ("coordinator", "worker"):
        assert deployments[f"trino-a-{role}"]["spec"]["template"]["spec"]["nodeSelector"] == {
            "zone": "z1"
        }
        assert "nodeSelector" not in deployments[f"trino-b-{role}"]["spec"]["template"]["spec"]


def test_each_cluster_has_its_own_disruption_budget() -> None:
    budgets = _named(_render(*TWO), "PodDisruptionBudget")

    assert {
        name: b["spec"]["selector"]["matchLabels"]["apchi/cluster"] for name, b in budgets.items()
    } == {"trino-a-worker": "a", "trino-b-worker": "b"}


def test_several_clusters_need_distinct_names() -> None:
    unnamed = _helm("--set", "trino.clusters[0].name=a", "--set", "trino.clusters[1].zone=x")
    assert unnamed.returncode != 0 and "needs a name" in unnamed.stderr

    twice = _helm("--set", "trino.clusters[0].name=a", "--set", "trino.clusters[1].name=a")
    assert twice.returncode != 0 and "listed twice" in twice.stderr

    bad = _helm("--set", "trino.clusters[0].name=A_1", "--set", "trino.clusters[1].name=b")
    assert bad.returncode != 0 and "not a name Kubernetes accepts" in bad.stderr


def test_each_cluster_is_exposed_at_its_own_host() -> None:
    """And Apchi is told that address: it is the one Trino Gateway knows the cluster by."""
    documents = _render(
        *TWO,
        "--set",
        "trino.clusters[0].host=trino-a.example.com",
        "--set",
        "trino.clusters[1].host=trino-b.example.com",
        "--set",
        "expose.kind=ingress",
        "--set",
        "expose.trino.termination=passthrough",
    )
    ingresses = _named(documents, "Ingress")

    for name in ("trino-a", "trino-b"):
        rule = ingresses[name]["spec"]["rules"][0]
        assert rule["host"] == f"{name}.example.com"
        backend = rule["http"]["paths"][0]["backend"]["service"]
        assert backend["name"] == name
    assert [c.external_url for c in _clusters(documents)] == [
        "https://trino-a.example.com",
        "https://trino-b.example.com",
    ]


def test_one_host_cannot_serve_several_clusters() -> None:
    finished = _helm(*TWO, "--set", "expose.trino.host=trino.example.com")

    assert finished.returncode != 0 and "trino.clusters[].host" in finished.stderr


def test_a_single_cluster_is_exposed_as_before() -> None:
    documents = _render(
        "--set",
        "expose.trino.host=trino.example.com",
        "--set",
        "expose.kind=ingress",
        "--set",
        "expose.trino.termination=passthrough",
    )

    assert _named(documents, "Ingress")["trino"]["spec"]["rules"][0]["host"] == (
        "trino.example.com"
    )
    assert _clusters(documents)[0].external_url == "https://trino.example.com"
