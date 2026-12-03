"""Two Trino clusters from one chart, one configuration, one Apply rolling both in turn.

Tier 1 proves what Apchi decides per cluster, against one Trino standing in for both. This is
the part only real clusters show: each cluster's workers join their own coordinator from a
file every cluster shares, and an Apply restarts and verifies one cluster before it touches
the next. `tests/clusters/setup.sh` builds the system; the tests are one story, in order.
"""

import base64
import contextlib
import json
import subprocess
import time
import uuid
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import httpx
import pytest
import trino.dbapi

NAMESPACE = "clusters"
CLUSTERS = {"trino-a": 18081, "trino-b": 18082}


def _installed() -> bool:
    found = subprocess.run(
        ["kubectl", "-n", NAMESPACE, "get", "deploy/trino-b-coordinator"], capture_output=True
    )
    return found.returncode == 0


pytestmark = pytest.mark.skipif(not _installed(), reason="run tests/clusters/setup.sh first")


@contextlib.contextmanager
def _forward(target: str, ports: str) -> Iterator[None]:
    process = subprocess.Popen(
        ["kubectl", "-n", NAMESPACE, "port-forward", target, ports],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    time.sleep(3)
    try:
        yield
    finally:
        process.terminate()


@pytest.fixture(scope="module")
def api() -> Iterator[httpx.Client]:
    with (
        _forward("svc/apchi", "18000:8000"),
        httpx.Client(base_url="http://127.0.0.1:18000/api/v1", timeout=60) as client,
    ):
        yield client


def _ok(response: httpx.Response) -> Any:
    assert response.status_code < 300, (response.status_code, response.text)
    return response.json() if response.content else None


def _query(cluster: str, sql: str) -> list[list[Any]]:
    """Through the cluster's own Service, re-attached per use: a restart ends a port-forward."""
    port = CLUSTERS[cluster]
    with _forward(f"svc/{cluster}", f"{port}:8080"):
        cursor = trino.dbapi.connect(host=f"http://127.0.0.1:{port}", user="apchi").cursor()
        cursor.execute(sql)
        return [list(row) for row in cursor.fetchall()]


def _deployment(name: str) -> dict[str, Any]:
    out = subprocess.run(
        ["kubectl", "-n", NAMESPACE, "get", "deploy", name, "-o", "json"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return dict(json.loads(out))


def _wait(api: httpx.Client, record: dict[str, Any]) -> dict[str, Any]:
    deadline = time.monotonic() + 900
    while record["stage"] not in ("succeeded", "failed", "incident"):
        assert time.monotonic() < deadline, "the Apply never settled"
        time.sleep(2)
        record = _ok(api.get(f"/applies/{record['id']}"))
    return record


def _apply_and_wait(api: httpx.Client) -> dict[str, Any]:
    return _wait(api, _ok(api.post("/applies")))


def _config_map_exists(name: str) -> bool:
    found = subprocess.run(
        ["kubectl", "-n", NAMESPACE, "get", "configmap", name], capture_output=True
    )
    return found.returncode == 0


def test_each_clusters_workers_join_their_own_coordinator() -> None:
    """The workers' config.properties is one file for both clusters; discovery.uri in it is
    resolved from each pod's environment."""
    nodes = {
        cluster: _query(cluster, "SELECT node_id, coordinator FROM system.runtime.nodes")
        for cluster in CLUSTERS
    }

    for cluster, rows in nodes.items():
        assert sorted(coordinator for _, coordinator in rows) == [False, True], (cluster, rows)
    ids = {cluster: {node for node, _ in rows} for cluster, rows in nodes.items()}
    assert not ids["trino-a"] & ids["trino-b"], ids
    # Each node is named after its pod, which since Trino 484 only node.properties can do.
    pods = subprocess.run(
        ["kubectl", "-n", NAMESPACE, "get", "pods", "-o", "jsonpath={.items[*].metadata.name}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.split()
    assert ids["trino-a"] | ids["trino-b"] <= set(pods), (ids, pods)


def test_one_apply_restarts_and_verifies_each_cluster_in_turn(api: httpx.Client) -> None:
    _ok(api.post("/catalogs", json={"name": "scratch", "connector": "memory", "properties": {}}))
    _ok(api.post("/resource-groups", json={"path": "global", "hard_concurrency_limit": 10}))
    _ok(api.put("/resource-groups/selectors", json={"selectors": [{"group": "global"}]}))

    record = _apply_and_wait(api)

    assert record["stage"] == "succeeded", record.get("failure_reason")
    turns = [(e["stage"], e["detail"]) for e in record["history"] if e["detail"] in CLUSTERS]
    assert turns == [
        (stage, cluster)
        for cluster in CLUSTERS
        for stage in ("applying", "rolling_out", "verifying")
    ]

    # Restarted onto the same files, and each says which Snapshot it was verified on.
    coordinators = {cluster: _deployment(f"{cluster}-coordinator") for cluster in CLUSTERS}
    checksums = {
        cluster: d["spec"]["template"]["metadata"]["annotations"]["apchi/rolled-out-checksum"]
        for cluster, d in coordinators.items()
    }
    assert len(set(checksums.values())) == 1, checksums
    for d in coordinators.values():
        assert d["metadata"]["annotations"]["apchi/verified-snapshot"] == str(record["snapshot"])

    # The catalog is on both, and each routes queries to the resource group from the shared
    # Secret.
    for cluster in CLUSTERS:
        catalogs = {row[0] for row in _query(cluster, "SHOW CATALOGS")}
        assert "scratch" in catalogs, (cluster, catalogs)


def test_review_reports_nothing_left_to_do_on_either_cluster(api: httpx.Client) -> None:
    review = _ok(api.get("/review"))

    assert review["has_changes"] is False
    assert review["cost"]["restarts_coordinator"] is False, review["cost"]


# Trino Gateway, from here on: tests/clusters/gateway.yaml.

GATEWAY_PORT = 18090


def _secret(name: str, key: str) -> str:
    out = subprocess.run(
        ["kubectl", "-n", NAMESPACE, "get", "secret", name, "-o", f"jsonpath={{.data.{key}}}"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return base64.b64decode(out).decode()


@pytest.fixture(scope="module")
def gateway() -> Iterator[httpx.Client]:
    """The Gateway's API, signed in as Apchi is."""
    with (
        _forward("svc/trino-gateway", f"{GATEWAY_PORT}:8080"),
        httpx.Client(
            base_url=f"http://127.0.0.1:{GATEWAY_PORT}",
            auth=("apchi", _secret("trino-gateway", "password")),
            timeout=30,
        ) as client,
    ):
        yield client


def _backends(gateway: httpx.Client) -> dict[str, dict[str, Any]]:
    return {b["name"]: b for b in _ok(gateway.get("/gateway/backend/all"))}


def _queries(cluster: str) -> list[dict[str, Any]]:
    port = CLUSTERS[cluster]
    with _forward(f"svc/{cluster}", f"{port}:8080"):
        response = httpx.get(
            f"http://127.0.0.1:{port}/v1/query", headers={"X-Trino-User": "apchi"}, timeout=30
        )
    return list(response.json())


def _running_on(marker: str) -> str | None:
    for cluster in CLUSTERS:
        for query in _queries(cluster):
            if marker in query.get("query", "") and query["state"] not in ("FINISHED", "FAILED"):
                return cluster
    return None


def _created(pod_selector: str) -> float:
    out = subprocess.run(
        ["kubectl", "-n", NAMESPACE, "get", "pods", "-l", pod_selector, "-o", "json"],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    stamps = [p["metadata"]["creationTimestamp"] for p in json.loads(out)["items"]]
    return max(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() for s in stamps)


def test_apchi_registered_each_cluster_with_the_gateway(gateway: httpx.Client) -> None:
    backends = _backends(gateway)

    for cluster in CLUSTERS:
        assert backends[cluster]["routingGroup"] == "trino", backends
        assert backends[cluster]["proxyTo"] == f"http://{cluster}:8080", backends
        assert backends[cluster]["active"] is True, backends


def _client() -> Any:
    """A Trino client outside the namespace, going through the Gateway's port-forward. It can
    follow nextUri only because Trino builds it from the Gateway's forwarded headers."""
    return trino.dbapi.connect(host=f"http://127.0.0.1:{GATEWAY_PORT}", user="client").cursor()


def test_a_query_through_the_gateway_finishes_before_its_cluster_restarts(
    api: httpx.Client, gateway: httpx.Client
) -> None:
    """The cluster running it leaves the Gateway's routing, new queries go to the other one,
    and its coordinator restarts only once the query has ended -- successfully.

    The query is held open by not reading its results: more than Trino buffers for a client,
    so it cannot finish until they are read, and the test decides when that is.
    """
    created = api.post("/catalogs", json={"name": "tpch", "connector": "tpch", "properties": {}})
    assert created.status_code in (201, 409), created.text  # 409: a rerun, already there
    assert _apply_and_wait(api)["stage"] == "succeeded"
    # Checked every 5s by the Gateway, and routed to only once healthy.
    time.sleep(15)

    marker = f"drain_{uuid.uuid4().hex[:8]}"
    held = _client()
    held.execute(f"SELECT comment, '{marker}' FROM tpch.sf1.orders")
    first = held.fetchone()
    busy = _running_on(marker)
    assert busy is not None, "the held query is not running anywhere"
    other = next(c for c in CLUSTERS if c != busy)
    coordinator = f"apchi/cluster={busy[-1]},app.kubernetes.io/component=coordinator"
    before = _created(coordinator)

    # A change only a restart makes live, so the Apply restarts both coordinators.
    current = _ok(api.get("/resource-groups/global"))["hard_concurrency_limit"]
    _ok(api.put("/resource-groups/global", json={"hard_concurrency_limit": current + 1}))
    assert _ok(api.get("/review"))["cost"]["restarts_coordinator"] is True
    started = _ok(api.post("/applies"))

    # While its cluster is out of routing, a new query lands on the other one.
    deadline = time.monotonic() + 300
    while _backends(gateway)[busy]["active"]:
        assert time.monotonic() < deadline, "the busy cluster never left the Gateway's routing"
        time.sleep(1)
    probe = f"probe_{uuid.uuid4().hex[:8]}"
    cursor = _client()
    cursor.execute(f"SELECT 1 AS {probe}")
    assert cursor.fetchall() == [[1]]
    assert any(probe in q.get("query", "") for q in _queries(other))
    assert not any(probe in q.get("query", "") for q in _queries(busy))

    # And the busy one waits for the held query, however long that takes.
    time.sleep(20)
    assert _created(coordinator) == before, "restarted with a query still running"
    assert _running_on(marker) == busy

    reading = time.time()
    rows = [first, *held.fetchall()]
    assert len(rows) == 1_500_000
    record = _wait(api, started)
    assert record["stage"] == "succeeded", record.get("failure_reason")
    assert _created(coordinator) > reading
    # And the Apply said what it was waiting on, by the query's id.
    said = [e["detail"] or "" for e in record["history"]]
    waiting = [d for d in said if d.startswith(f"{busy}: out of gateway routing")]
    assert waiting and held.query_id in waiting[0], said
    assert any(d.startswith(f"{busy}: every query finished after") for d in said), said

    assert all(b["active"] for b in _backends(gateway).values())
    assert not _config_map_exists("apchi-gateway-drain")


def test_a_query_through_the_gateway_is_followed_through_the_gateway() -> None:
    """Trino builds nextUri from the Gateway's forwarded headers, so a client outside the
    namespace -- which cannot reach a cluster directly -- keeps going through the Gateway."""
    out = subprocess.run(
        [
            "kubectl", "-n", NAMESPACE, "run", f"curl-{uuid.uuid4().hex[:8]}", "--rm", "-i",
            "--restart=Never", "--image=trinodb/trino:484", "--command", "--",
            "curl", "-s", "-X", "POST", "-H", "X-Trino-User: client", "--data", "SELECT 1",
            "http://trino-gateway:8080/v1/statement",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout  # fmt: skip
    statement = json.loads(out[out.index("{") : out.rindex("}") + 1])

    assert statement["nextUri"].startswith("http://trino-gateway:8080/v1/statement/"), statement
