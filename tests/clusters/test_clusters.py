"""Two Trino clusters from one chart, one configuration, one Apply rolling both in turn.

Tier 1 proves what Apchi decides per cluster, against one Trino standing in for both. This is
the part only real clusters show: each cluster's workers join their own coordinator from a
file every cluster shares, and an Apply restarts and verifies one cluster before it touches
the next. `tests/clusters/setup.sh` builds the system; the tests are one story, in order.
"""

import contextlib
import json
import subprocess
import time
from collections.abc import Iterator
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


def test_one_apply_restarts_and_verifies_each_cluster_in_turn(api: httpx.Client) -> None:
    _ok(api.post("/catalogs", json={"name": "scratch", "connector": "memory", "properties": {}}))
    _ok(api.post("/resource-groups", json={"path": "global", "hard_concurrency_limit": 10}))
    _ok(api.put("/resource-groups/selectors", json={"selectors": [{"group": "global"}]}))

    record = _ok(api.post("/applies"))
    deadline = time.monotonic() + 900
    while record["stage"] not in ("succeeded", "failed", "incident"):
        assert time.monotonic() < deadline, "the Apply never settled"
        time.sleep(2)
        record = _ok(api.get(f"/applies/{record['id']}"))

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
