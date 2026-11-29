"""Several Trino clusters from one chart, as charts/apchi renders them.

Each cluster gets its own Deployments, Service and disruption budget, selecting only its own
pods; every cluster mounts the same Secrets; and Apchi is told about each, by the names the
render gives them. They are identical replicas, so the chart names, exposes and spreads them
itself. One cluster is today's install, name for name.
"""

import json
import subprocess
from pathlib import Path
from typing import Any

import yaml

from app.config import TrinoCluster

CHART = Path(__file__).resolve().parents[2] / "charts" / "apchi"
BASE = ("--values", str(CHART / "ci" / "https.yaml"))
TWO = ("--set", "trino.clusters=2")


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
            gateway_name="trino",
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


def test_each_clusters_pods_stay_together_and_the_clusters_apart() -> None:
    """Preferred, so a cluster with fewer zones than Trino clusters still schedules them."""
    deployments = _named(_render(*TWO), "Deployment")

    for cluster in ("a", "b"):
        for role in ("coordinator", "worker"):
            affinity = deployments[f"trino-{cluster}-{role}"]["spec"]["template"]["spec"][
                "affinity"
            ]
            (together,) = affinity["podAffinity"]["preferredDuringSchedulingIgnoredDuringExecution"]
            (apart,) = affinity["podAntiAffinity"][
                "preferredDuringSchedulingIgnoredDuringExecution"
            ]
            for term in (together, apart):
                assert term["podAffinityTerm"]["topologyKey"] == "topology.kubernetes.io/zone"
            assert (
                together["podAffinityTerm"]["labelSelector"]["matchLabels"]["apchi/cluster"]
                == cluster
            )
            assert apart["podAffinityTerm"]["labelSelector"]["matchExpressions"] == [
                {"key": "apchi/cluster", "operator": "NotIn", "values": [cluster]}
            ]


def test_a_roles_own_affinity_replaces_the_spreading() -> None:
    own = ("--set", "trino.worker.affinity.nodeAffinity.x=y")
    deployments = _named(_render(*TWO, *own), "Deployment")

    assert deployments["trino-a-worker"]["spec"]["template"]["spec"]["affinity"] == {
        "nodeAffinity": {"x": "y"}
    }
    assert (
        "podAntiAffinity"
        in deployments["trino-a-coordinator"]["spec"]["template"]["spec"]["affinity"]
    )


def test_one_cluster_is_scheduled_as_before() -> None:
    deployments = _named(_render(), "Deployment")

    assert "affinity" not in deployments["trino-coordinator"]["spec"]["template"]["spec"]


def test_each_cluster_has_its_own_disruption_budget() -> None:
    budgets = _named(_render(*TWO), "PodDisruptionBudget")

    assert {
        name: b["spec"]["selector"]["matchLabels"]["apchi/cluster"] for name, b in budgets.items()
    } == {"trino-a-worker": "a", "trino-b-worker": "b"}


def test_the_count_is_bounded() -> None:
    for count in ("0", "27"):
        finished = _helm("--set", f"trino.clusters={count}")
        assert finished.returncode != 0 and "between 1 and 26" in finished.stderr


def test_each_cluster_is_exposed_at_a_host_derived_from_the_one_given() -> None:
    """And Apchi is told that address: it is the one Trino Gateway knows the cluster by."""
    documents = _render(
        "--set",
        "trino.clusters=3",
        "--set",
        "expose.trino.host=trino.example.com",
        "--set",
        "expose.kind=ingress",
        "--set",
        "expose.trino.termination=passthrough",
        "--set",
        "networkPolicy.ingressControllerNamespaceSelector.name=ingress",
    )
    ingresses = _named(documents, "Ingress")

    for name in ("trino-a", "trino-b", "trino-c"):
        rule = ingresses[name]["spec"]["rules"][0]
        assert rule["host"] == f"{name}.example.com"
        assert rule["http"]["paths"][0]["backend"]["service"]["name"] == name
    assert [c.external_url for c in _clusters(documents)] == [
        "https://trino-a.example.com",
        "https://trino-b.example.com",
        "https://trino-c.example.com",
    ]


def test_routes_too_when_the_api_serves_them() -> None:
    documents = _render(
        "--set",
        "trino.clusters=2",
        "--set",
        "expose.trino.host=trino.example.com",
        "--set",
        "expose.trino.termination=passthrough",
        "--api-versions",
        "route.openshift.io/v1/Route",
    )

    assert {name: r["spec"]["host"] for name, r in _named(documents, "Route").items()} == {
        "trino-a": "trino-a.example.com",
        "trino-b": "trino-b.example.com",
    }


def test_a_single_cluster_is_exposed_as_before() -> None:
    documents = _render(
        "--set",
        "expose.trino.host=trino.example.com",
        "--set",
        "expose.kind=ingress",
        "--set",
        "expose.trino.termination=passthrough",
        "--set",
        "networkPolicy.ingressControllerNamespaceSelector.name=ingress",
    )

    assert _named(documents, "Ingress")["trino"]["spec"]["rules"][0]["host"] == (
        "trino.example.com"
    )
    assert _clusters(documents)[0].external_url == "https://trino.example.com"


def test_the_gateway_routing_group_is_the_host_without_the_replica_suffix() -> None:
    """greenlantern-a.public.com and greenlantern-b.public.com route as greenlantern."""
    documents = _render(
        *TWO,
        "--set",
        "expose.trino.host=greenlantern.public.com",
        "--set",
        "expose.trino.termination=passthrough",
        "--api-versions",
        "route.openshift.io/v1/Route",
    )
    apchi = next(
        d
        for d in documents
        if d["kind"] == "Deployment" and _env(d).get("APCHI_CLUSTERS") is not None
    )

    assert {r["spec"]["host"] for r in _named(documents, "Route").values()} == {
        "greenlantern-a.public.com",
        "greenlantern-b.public.com",
    }
    assert _env(apchi)["APCHI_GATEWAY_ROUTING_GROUP"] == "greenlantern"


def test_unexposed_clusters_route_under_their_own_name() -> None:
    apchi = next(
        d
        for d in _render(*TWO)
        if d["kind"] == "Deployment" and _env(d).get("APCHI_CLUSTERS") is not None
    )

    assert _env(apchi)["APCHI_GATEWAY_ROUTING_GROUP"] == "trino"


REGIONAL = (
    "--set",
    "trino.clusters=3",
    "--set",
    "expose.trino.host=datafactory.west.company.com",
    "--set",
    "expose.trino.termination=passthrough",
    "--api-versions",
    "route.openshift.io/v1/Route",
)


def test_by_default_each_backend_is_named_by_its_host() -> None:
    """Unique across every install one Gateway fronts, where trino-a is in each of them."""
    assert [c.gateway_name for c in _clusters(_render(*REGIONAL))] == [
        "datafactory-a.west.company.com",
        "datafactory-b.west.company.com",
        "datafactory-c.west.company.com",
    ]


def test_regions_share_a_routing_group_with_backends_and_hosts_named_by_templates() -> None:
    """datafactory-a.west and datafactory-a.east, both routing as datafactory."""
    documents = _render(
        *REGIONAL,
        "--set",
        "expose.trino.host=datafactory-{cluster}.west.company.com",
        "--set",
        "gateway.backendName=datafactory-{cluster}.west",
    )
    clusters = _clusters(documents)
    apchi = next(
        d
        for d in documents
        if d["kind"] == "Deployment" and _env(d).get("APCHI_CLUSTERS") is not None
    )

    assert [c.gateway_name for c in clusters] == [
        "datafactory-a.west",
        "datafactory-b.west",
        "datafactory-c.west",
    ]
    assert [c.external_url for c in clusters] == [
        "https://datafactory-a.west.company.com",
        "https://datafactory-b.west.company.com",
        "https://datafactory-c.west.company.com",
    ]
    assert {r["spec"]["host"] for r in _named(documents, "Route").values()} == {
        "datafactory-a.west.company.com",
        "datafactory-b.west.company.com",
        "datafactory-c.west.company.com",
    }
    assert _env(apchi)["APCHI_GATEWAY_ROUTING_GROUP"] == "datafactory"


def test_the_routing_group_can_be_named_outright() -> None:
    apchi = next(
        d
        for d in _render(*REGIONAL, "--set", "gateway.routingGroup=analytics")
        if d["kind"] == "Deployment" and _env(d).get("APCHI_CLUSTERS") is not None
    )

    assert _env(apchi)["APCHI_GATEWAY_ROUTING_GROUP"] == "analytics"


def test_a_backend_name_without_the_cluster_is_refused_for_several_clusters() -> None:
    finished = _helm(*REGIONAL, "--set", "gateway.backendName=datafactory.west")

    assert finished.returncode != 0
    assert "needs {cluster}" in finished.stderr, finished.stderr


def test_one_cluster_takes_a_templated_host_as_cluster_a() -> None:
    documents = _render(
        "--set",
        "expose.trino.host=datafactory-{cluster}.west.company.com",
        "--set",
        "expose.trino.termination=passthrough",
        "--api-versions",
        "route.openshift.io/v1/Route",
    )

    assert [c.external_url for c in _clusters(documents)] == [
        "https://datafactory-a.west.company.com"
    ]


def test_each_roles_strategy_is_the_installers() -> None:
    deployments = _named(
        _render(
            *TWO,
            "--set",
            "trino.coordinator.strategy.type=Recreate",
            "--set",
            "trino.worker.strategy.type=Recreate",
        ),
        "Deployment",
    )
    for name in ("trino-a-coordinator", "trino-a-worker", "trino-b-coordinator", "trino-b-worker"):
        assert deployments[name]["spec"]["strategy"] == {"type": "Recreate"}, name


def test_unset_the_strategy_is_kubernetes_own() -> None:
    deployments = _named(_render(*TWO), "Deployment")

    assert "strategy" not in deployments["trino-a-coordinator"]["spec"]
    assert "strategy" not in deployments["trino-a-worker"]["spec"]
