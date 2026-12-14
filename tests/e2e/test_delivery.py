"""ADR-0012 end to end: Apchi edits, the pull request's pipeline validates and Forgejo merges
it, Argo CD delivers the chart with the client's values once a person refreshes and syncs, and
a failed sync is reverted. Two clusters behind a real Trino Gateway.

The scenarios share one environment and run in the order written.
"""

import threading
import time
from typing import Any

import httpx
import pytest

from tests.e2e.conftest import (
    CLUSTERS,
    apply,
    coordinator_pods,
    deliver,
    delivered,
    forwarded,
    job_log,
    kubectl,
    query,
    reverted,
    statuses,
    wait,
)

WAREHOUSE = {
    "connector": "postgresql",
    "properties": {
        "connection-url": "jdbc:postgresql://warehouse.e2e:5432/warehouse",
        "connection-user": "reader",
        "connection-password": "warehouse-password",
    },
}


class Observer:
    """Every cluster status seen while a change is delivered, sampled in the background."""

    def __init__(self, apchi: httpx.Client) -> None:
        self._apchi = apchi
        self.seen: list[dict[str, dict[str, Any]]] = []
        self._running = True
        self._thread = threading.Thread(target=self._sample, daemon=True)
        self._thread.start()

    def _sample(self) -> None:
        while self._running:
            clusters = statuses(self._apchi)["clusters"]
            self.seen.append({c["cluster"]: c for c in clusters})
            time.sleep(1)

    def stop(self) -> None:
        self._running = False
        self._thread.join()


@pytest.fixture(scope="module", autouse=True)
def settled(apchi: httpx.Client, kubeconfig: str) -> None:
    deliver(kubeconfig)
    delivered(apchi)


def test_a_wrong_password_fails_validation_and_main_does_not_change(
    apchi: httpx.Client, kubeconfig: str
) -> None:
    before = statuses(apchi)["main"]
    wrong = {**WAREHOUSE, "properties": {**WAREHOUSE["properties"], "connection-password": "no"}}
    assert apchi.put("/catalogs/warehouse", json=wrong).status_code == 200

    verdict = apply(apchi)

    assert verdict["state"] == "failure"
    log = job_log(kubeconfig, verdict["pipeline"])
    assert "catalogs/warehouse.properties" in log
    assert "password authentication failed" in log
    assert statuses(apchi)["main"] == before
    assert apchi.post("/candidate/reset").status_code == 204


def test_a_failed_sync_is_reverted_and_the_other_cluster_never_takes_it(
    apchi: httpx.Client, kubeconfig: str
) -> None:
    """A resource group that refuses every query starts on the probe, which runs none, and
    fails the cluster's verify. The cluster waiting for the lock must not roll it out."""
    before = statuses(apchi)["main"]
    refuse = {
        "rootGroups": [{"name": "none", "hardConcurrencyLimit": 0, "maxQueued": 0}],
        "selectors": [{"group": "none"}],
    }
    assert apchi.put("/resource-groups", json=refuse).status_code == 200
    observer = Observer(apchi)

    assert apply(apchi)["state"] == "success"
    bad, bad_commit = statuses(apchi)["change"], statuses(apchi)["main"]
    deliver(kubeconfig)
    reverted(apchi)
    deliver(kubeconfig)
    after = delivered(apchi)
    observer.stop()

    history = apchi.get("/history", params={"limit": 3}).json()
    assert history[0]["message"].startswith(f"Revert {bad_commit[:12]}")
    assert apchi.get("/resource-groups").status_code == 404
    failed = [
        cluster
        for sample in observer.seen
        for cluster, status in sample.items()
        if status["change"] == bad and status["phase"] == "failed"
    ]
    assert failed, "no cluster reported the failure"
    (first,) = set(failed)
    other = next(c for c in CLUSTERS if c != first)
    assert not any(
        s[other]["change"] == bad and s[other]["phase"] == "syncing" for s in observer.seen
    ), f"{other} rolled out the reverted change"
    assert before != after


def test_a_catalog_with_a_vault_password_needs_no_restart(
    apchi: httpx.Client, kubeconfig: str, gateway: str
) -> None:
    # Access control switched on is read at startup; only a change to the rules is not. The
    # revert before this one took the rules away.
    assert apchi.put("/permissions/grants", json=[]).status_code == 200
    if apchi.get("/review").json()["changes"]:
        assert apply(apchi)["state"] == "success"
        deliver(kubeconfig)
        delivered(apchi)
    pods = coordinator_pods(kubeconfig)
    assert apchi.put("/catalogs/warehouse", json=WAREHOUSE).status_code == 200
    assert apchi.put("/catalogs/tpch", json={"connector": "tpch"}).status_code == 200
    grant = {"identity": "e2e", "catalog": "warehouse", "privileges": ["SELECT"]}
    assert apchi.put("/permissions/grants", json=[grant]).status_code == 200

    assert apply(apchi)["state"] == "success"
    deliver(kubeconfig)
    delivered(apchi)

    assert coordinator_pods(kubeconfig) == pods
    assert ["public"] in query(gateway, "SHOW SCHEMAS FROM warehouse")


def test_a_rotated_password_reaches_the_catalog_with_no_restart(
    apchi: httpx.Client, kubeconfig: str, gateway: str
) -> None:
    pods = coordinator_pods(kubeconfig)
    kubectl(
        kubeconfig, "-n", "e2e", "exec", "deploy/warehouse", "--", "psql", "-U", "reader",
        "-d", "warehouse", "-c", "ALTER USER reader PASSWORD 'rotated'",
    )  # fmt: skip
    rotated = {
        **WAREHOUSE,
        "properties": {**WAREHOUSE["properties"], "connection-password": "rotated"},
    }
    assert apchi.put("/catalogs/warehouse", json=rotated).status_code == 200

    assert apply(apchi)["state"] == "success"
    deliver(kubeconfig)
    delivered(apchi)

    assert coordinator_pods(kubeconfig) == pods
    assert ["public"] in query(gateway, "SHOW SCHEMAS FROM warehouse")


def test_a_restart_drains_one_cluster_at_a_time_and_finishes_a_held_query(
    apchi: httpx.Client, kubeconfig: str, gateway: str
) -> None:
    """A change Trino reads at startup restarts each cluster in turn. The coordinator leaves
    the Gateway and waits for its queries: one held open on trino-a finishes, and a query
    sent meanwhile is routed to the other cluster."""
    pods = coordinator_pods(kubeconfig)
    with forwarded(kubeconfig, "trino", "svc/trino-a-trino", 8080) as trino_a:
        headers = {"X-Trino-User": "e2e"}
        sql = "SELECT orderkey, comment FROM tpch.sf1.lineitem"
        response = httpx.post(f"{trino_a}/v1/statement", content=sql, headers=headers).json()

        def follow(response: dict[str, Any]) -> dict[str, Any]:
            next_uri = response["nextUri"].replace(response["nextUri"].split("/v1/")[0], trino_a)
            found: dict[str, Any] = httpx.get(next_uri, headers=headers, timeout=60).json()
            return found

        # Trino starts a query when its client first follows it: until then a draining
        # coordinator has nothing to wait for.
        while "data" not in response and "nextUri" in response:
            response = follow(response)
        rows = 0
        observer = Observer(apchi)
        groups = {
            "rootGroups": [{"name": "all", "hardConcurrencyLimit": 10, "maxQueued": 100}],
            "selectors": [{"group": "all"}],
        }
        assert apchi.put("/resource-groups", json=groups).status_code == 200
        assert apply(apchi)["state"] == "success"
        # In the background: the query is read on meanwhile, and the drain waits for it only
        # as long as the coordinator's grace period.
        syncing = threading.Thread(target=deliver, args=(kubeconfig,))
        syncing.start()

        # Fetch slowly, keeping the query running, until trino-a's coordinator is draining.
        draining = False
        while "nextUri" in response:
            rows += len(response.get("data", []))
            if not draining:
                current = coordinator_pods(kubeconfig).get("trino-a")
                deleting = kubectl(
                    kubeconfig, "-n", "trino", "get", "pods", "-l",
                    "app.kubernetes.io/instance=trino-a,app.kubernetes.io/component=coordinator",
                    "-o", "jsonpath={.items[*].metadata.deletionTimestamp}",
                )  # fmt: skip
                if deleting.strip() or current is None:
                    draining = True
                    # Routed to trino-b: trino-a has left the Gateway's routing.
                    assert query(gateway, "SELECT 1") == [[1]]
                else:
                    time.sleep(2)
            response = follow(response)
        assert "error" not in response, response.get("error")
        rows += len(response.get("data", []))

    syncing.join()
    assert draining, "trino-a never restarted"
    assert rows == 6001215
    delivered(apchi)
    observer.stop()
    assert all(pods[c] != coordinator_pods(kubeconfig)[c] for c in CLUSTERS)
    assert not any(
        all(s[c]["phase"] == "syncing" and s[c]["step"] not in ("lock",) for c in CLUSTERS)
        for s in observer.seen
    ), "both clusters were changing at once"


def test_a_failed_revert_halts_delivery_until_an_admin_clears_it(
    apchi: httpx.Client, kubeconfig: str
) -> None:
    """With the Gateway down every verify fails, the revert's included: nothing reverts the
    revert, Applies are refused, and delivery resumes once the cause is fixed."""
    kubectl(kubeconfig, "-n", "e2e", "scale", "deploy/trino-gateway", "--replicas=0")
    try:
        assert apchi.put("/catalogs/scratch", json={"connector": "memory"}).status_code == 200
        assert apply(apchi)["state"] == "success"
        deliver(kubeconfig)
        reverted(apchi)
        deliver(kubeconfig)

        halted = wait("the halt", lambda: statuses(apchi)["halted"])
        assert "failed to sync too" in halted
        assert apchi.put("/catalogs/other", json={"connector": "memory"}).status_code == 200
        assert apchi.post("/apply").status_code == 409
        apchi.post("/candidate/reset")
    finally:
        kubectl(kubeconfig, "-n", "e2e", "scale", "deploy/trino-gateway", "--replicas=1")
        kubectl(kubeconfig, "-n", "e2e", "rollout", "status", "deploy/trino-gateway")

    assert apchi.delete("/admin/halt").status_code == 204
    # Someone syncs the failed cluster again once its cause is fixed.
    change = statuses(apchi)["change"]
    deliver(kubeconfig)
    assert delivered(apchi) == change
