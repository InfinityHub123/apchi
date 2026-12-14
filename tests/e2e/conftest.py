"""The end-to-end suite's harness: the environment `setup.sh` built, reached through kubectl.

Skipped unless E2E_STATE names the file `setup.sh` wrote.
"""

import os
import re
import subprocess
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

CLUSTERS = ("trino-a", "trino-b")


def _state() -> dict[str, str]:
    path = os.environ.get("E2E_STATE")
    if not path or not Path(path).exists():
        pytest.skip("the end-to-end environment is not set up: run tests/e2e/setup.sh")
    return dict(line.split("=", 1) for line in Path(path).read_text().split() if "=" in line)


@pytest.fixture(scope="session")
def kubeconfig() -> str:
    return _state()["E2E_KUBECONFIG"]


def kubectl(kubeconfig: str, *arguments: str, check: bool = True) -> str:
    done = subprocess.run(
        ["kubectl", "--kubeconfig", kubeconfig, *arguments], capture_output=True, text=True
    )
    if check and done.returncode:
        raise RuntimeError(f"kubectl {' '.join(arguments)}: {done.stderr}")
    return done.stdout


@contextmanager
def forwarded(kubeconfig: str, namespace: str, target: str, port: int) -> Iterator[str]:
    """A local URL for a Service or pod, for as long as the block runs."""
    process = subprocess.Popen(
        [
            "kubectl",
            "--kubeconfig",
            kubeconfig,
            "-n",
            namespace,
            "port-forward",
            target,
            f":{port}",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert process.stdout is not None
        found = re.search(r"127\.0\.0\.1:(\d+)", process.stdout.readline())
        assert found, f"could not forward to {target}"
        yield f"http://127.0.0.1:{found.group(1)}"
    finally:
        process.terminate()


@pytest.fixture(scope="session")
def apchi(kubeconfig: str) -> Iterator[httpx.Client]:
    with (
        forwarded(kubeconfig, "trino", "svc/apchi", 8000) as url,
        httpx.Client(base_url=f"{url}/api/v1", timeout=60) as client,
    ):
        yield client


@pytest.fixture(scope="session")
def gateway(kubeconfig: str) -> Iterator[str]:
    with forwarded(kubeconfig, "e2e", "svc/trino-gateway", 8080) as url:
        yield url


def wait(what: str, check: Callable[[], Any], timeout: float = 600) -> Any:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if found := check():
            return found
        time.sleep(3)
    raise AssertionError(f"timed out waiting for {what}")


def apply(apchi: httpx.Client) -> dict[str, Any]:
    """Apply the Candidate -- which opens its merge request and waits for the pipeline to start
    -- and return `success` once Forgejo merged it, or the failed pipeline."""

    def started() -> dict[str, Any] | None:
        response = apchi.post("/apply")
        if response.status_code == 202:
            return {"state": "applying"}
        if "pipeline failed" in response.text:
            return dict(apchi.get("/apply").json())
        assert "has not started" in response.text, response.text
        return None

    begun: dict[str, Any] = wait("the pipeline to start", started)
    if begun["state"] == "failure":
        return begun

    def verdict() -> dict[str, Any] | None:
        found: dict[str, Any] = apchi.get("/apply").json()
        if found["merge_request"] is None:
            return {"state": "success"}
        return found if found["state"] == "failure" else None

    result: dict[str, Any] = wait("the pipeline", verdict)
    return result


def job_log(kubeconfig: str, pipeline: str) -> str:
    """A failed pipeline's job log, from Forgejo."""
    path = pipeline.split("forgejo.e2e:3000", 1)[1]
    with forwarded(kubeconfig, "e2e", "svc/forgejo", 3000) as url:
        response = httpx.get(f"{url}{path}/logs", auth=("apchi", "apchi-e2e"), timeout=60)
    response.raise_for_status()
    return response.text


def statuses(apchi: httpx.Client) -> dict[str, Any]:
    delivery: dict[str, Any] = apchi.get("/delivery").json()
    return delivery


def _operating(kubeconfig: str, cluster: str) -> bool:
    found = kubectl(
        kubeconfig, "-n", "argocd", "get", "application", cluster,
        "-o", "jsonpath={.operation.sync} {.status.operationState.phase}",
    )  # fmt: skip
    return found.startswith("{") or found.strip() == "Running"


def deliver(kubeconfig: str) -> None:
    """What a person does once a change merged, or Apchi reverted one: refresh each cluster's
    Application -- Argo CD renders the chart's repository, and sees no commit to the values --
    and sync it."""
    for cluster in CLUSTERS:
        _refresh_and_sync(kubeconfig, cluster)


def _refresh_and_sync(kubeconfig: str, cluster: str) -> None:
    application = ("-n", "argocd", "application", cluster)
    annotation = "argocd.argoproj.io/refresh"
    wait(f"{cluster}'s last sync to end", lambda: not _operating(kubeconfig, cluster))
    kubectl(kubeconfig, "annotate", *application, f"{annotation}=hard", "--overwrite")
    wait(
        f"{cluster} to refresh",
        lambda: annotation not in kubectl(kubeconfig, "get", *application, "-o", "yaml"),
    )
    sync = '{"operation": {"initiatedBy": {"username": "e2e"}, "sync": {}}}'
    kubectl(kubeconfig, "patch", *application, "--type", "merge", "-p", sync)


def reverted(apchi: httpx.Client) -> None:
    """Wait for Apchi's revert of the change a cluster failed."""
    wait(
        "the revert",
        lambda: (
            apchi.get("/history", params={"limit": 1}).json()[0]["message"].startswith("Revert")
        ),
    )


def delivered(apchi: httpx.Client, timeout: float = 900) -> str:
    """Wait until every cluster has taken the change at `main`, and return its id."""

    def done() -> str | None:
        delivery = statuses(apchi)
        clusters = delivery["clusters"]
        if all(c["change"] == delivery["change"] and c["phase"] == "succeeded" for c in clusters):
            return str(delivery["change"])
        return None

    found: str = wait("every cluster to sync main", done, timeout)
    return found


def coordinator_pods(kubeconfig: str) -> dict[str, str]:
    """Each cluster's coordinator pod, by cluster, as its uid."""
    found = kubectl(
        kubeconfig, "-n", "trino", "get", "pods", "-l", "app.kubernetes.io/component=coordinator",
        "-o", "jsonpath={range .items[*]}{.metadata.labels.app\\.kubernetes\\.io/instance} "
        "{.metadata.uid} {.metadata.deletionTimestamp}{'\\n'}{end}",
    )  # fmt: skip
    pods: dict[str, str] = {}
    for line in found.splitlines():
        parts = line.split()
        if len(parts) == 2:
            pods[parts[0]] = parts[1]
    return pods


def query(url: str, sql: str, user: str = "e2e") -> list[list[Any]]:
    """A statement over Trino's REST protocol, through `url`, to the end."""
    headers = {"X-Trino-User": user}
    response = httpx.post(f"{url}/v1/statement", content=sql, headers=headers, timeout=60).json()
    rows: list[list[Any]] = []
    while True:
        rows.extend(response.get("data", []))
        if "error" in response:
            raise AssertionError(response["error"]["message"])
        if "nextUri" not in response:
            return rows
        next_uri = re.sub(r"^https?://[^/]+", url, response["nextUri"])
        response = httpx.get(next_uri, headers=headers, timeout=60).json()
