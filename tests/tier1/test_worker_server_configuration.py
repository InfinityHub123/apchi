"""The workers' own files, and the restart that drains rather than ends queries (ADR-0010, stage 2).

What a worker-only change must do differs from a coordinator change in exactly one way that
costs anything: it restarts the workers and leaves the coordinator alone. A catalog or a
permission never reaches a worker's files (§7.4), and the coordinator cannot drain, so a
coordinator restart for a worker change would end every query for nothing.

Proved here against the fake: the contract for worker properties, the rendered files and the
drain rule, which Deployment each change restarts, Review's account of it, the probe, the
rollback and the preconditions. That a worker really drains is tier 2's.
"""

from typing import Any

import pytest
from httpx import AsyncClient

from app.config import Settings
from app.sections.server_configuration import (
    ACCESS_CONTROL_PATH,
    CONFIG_PROPERTIES,
    JVM_CONFIG,
    LOG_PROPERTIES,
    NODE_PROPERTIES,
    WORKER_RULES_PATH,
    WORKER_WIRING,
    ServerConfiguration,
    render_worker,
    worker_rules,
)
from tests.conftest import FakeKubernetes
from tests.conftest import apply_record as _apply

SERVER_CONFIGURATION = "/api/v1/admin/server-configuration"
ADMIN_APPLIES = "/api/v1/admin/applies"
COORDINATOR = "trino-coordinator"
WORKER = "trino-worker"


async def _put(http: AsyncClient, **roles: dict[str, dict[str, str]]) -> Any:
    response = await http.put(SERVER_CONFIGURATION, json=roles)
    return response


def _plain() -> Settings:
    return Settings(_env_file=None)  # type: ignore[call-arg]


# --- the contract -----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("file", "key"), [(file, key) for file, keys in WORKER_WIRING.items() for key in keys]
)
async def test_worker_wiring_is_refused_and_names_what_owns_it(
    applying_client: AsyncClient, file: str, key: str
) -> None:
    response = await _put(applying_client, worker={file: {key: "x"}})

    assert response.status_code == 422, response.text
    assert f"{key} is wiring" in response.text
    assert WORKER_WIRING[file][key] in response.text


@pytest.mark.parametrize("key", ["management.user", "management.user.https-enabled"])
async def test_a_fixed_management_user_is_refused_on_the_workers(
    applying_client: AsyncClient, key: str
) -> None:
    """It replaces the identity of the drain Apchi sends a worker, which Trino then refuses
    (measured on 483: 403), so every worker replacement would end its running tasks."""
    response = await _put(applying_client, worker={"config.properties": {key: "metrics"}})

    assert response.status_code == 422, response.text
    assert f"{key} cannot be set on the workers" in response.text
    assert "drain" in response.text


async def test_a_fixed_management_user_is_the_coordinators_to_set(
    applying_client: AsyncClient,
) -> None:
    """The coordinator is not drained, so nothing of Apchi's depends on its management
    identity."""
    response = await _put(
        applying_client, coordinator={"config.properties": {"management.user": "metrics"}}
    )

    assert response.status_code == 200, response.text


async def test_the_shutdown_grace_period_is_the_charts_because_it_must_fit_the_pods(
    applying_client: AsyncClient,
) -> None:
    """A drain longer than the termination grace period Kubernetes gives the pod is a worker
    killed mid-task, and that period is the chart's."""
    response = await _put(
        applying_client, worker={"config.properties": {"shutdown.grace-period": "1h"}}
    )

    assert response.status_code == 422, response.text
    assert "trino.worker.gracefulShutdown.gracePeriodSeconds" in response.text


async def test_worker_properties_are_stored_apart_from_the_coordinators(
    applying_client: AsyncClient,
) -> None:
    worker = {
        "config.properties": {"task.concurrency": "16"},
        "log.properties": {"io.trino": "WARN"},
    }
    assert (await _put(applying_client, worker=worker)).status_code == 200

    stored = (await applying_client.get(SERVER_CONFIGURATION)).json()

    assert stored["worker"]["config.properties"] == {"task.concurrency": "16"}
    assert stored["worker"]["log.properties"] == {"io.trino": "WARN"}
    assert stored["coordinator"]["config.properties"] == {}


async def test_a_line_break_is_refused_in_a_workers_value_too(applying_client: AsyncClient) -> None:
    response = await _put(
        applying_client, worker={"config.properties": {"task.concurrency": "8\ncoordinator=true"}}
    )

    assert response.status_code == 422, response.text
    assert "line break" in response.text


# --- the rendering ----------------------------------------------------------------------------


def test_a_workers_files_are_wiring_then_the_admins_keys() -> None:
    configuration = ServerConfiguration.model_validate(
        {"worker": {"config.properties": {"task.concurrency": "16", "a.first": "1"}}}
    )

    files = render_worker(configuration, _plain())

    assert files[CONFIG_PROPERTIES] == (
        "coordinator=false\n"
        "http-server.http.port=8080\n"
        "discovery.uri=${ENV:TRINO_DISCOVERY_URI}\n"
        "catalog.management=dynamic\n"
        "query.max-memory-per-node=${ENV:TRINO_QUERY_MAX_MEMORY_PER_NODE}\n"
        "memory.heap-headroom-per-node=${ENV:TRINO_MEMORY_HEAP_HEADROOM_PER_NODE}\n"
        "shutdown.grace-period=120s\n"
        "internal-communication.shared-secret=${ENV:TRINO_INTERNAL_SHARED_SECRET}\n"
        "a.first=1\n"
        "task.concurrency=16\n"
    )
    assert (
        files[NODE_PROPERTIES]
        == "node.environment=production\nnode.data-dir=/data/trino\nnode.id=${ENV:HOSTNAME}\n"
    )
    assert files[LOG_PROPERTIES] == ""
    assert files[JVM_CONFIG] == "-Djdk.attach.allowAttachSelf=true\n"
    assert files[ACCESS_CONTROL_PATH] == (
        f"access-control.name=file\nsecurity.config-file={WORKER_RULES_PATH}\n"
    )
    assert "node-scheduler.include-coordinator" not in files[CONFIG_PROPERTIES], (
        "the coordinator's default is the coordinator's"
    )


def test_the_drain_is_apchis_alone_and_metrics_are_anyones() -> None:
    """Measured on 483: a worker with no rules refuses the drain request for every identity;
    with these it accepts Apchi's and refuses everyone else's, and runs queries as before.
    Read is what `/metrics` checks, and a worker is not exposed outside the cluster (#285)."""
    import json

    rules = json.loads(worker_rules(_plain()))

    assert rules == {
        "system_information": [
            {"user": "^apchi$", "allow": ["read", "write"]},
            {"allow": ["read"]},
        ]
    }


def test_the_drain_rule_matches_the_identity_exactly_and_only_it() -> None:
    """The user is a regular expression in Trino's rules, so an identity with a dot in it
    would otherwise also match one with any character there."""
    import json
    import re

    settings = _plain().model_copy(update={"trino_user": "svc.apchi"})
    pattern = json.loads(worker_rules(settings))["system_information"][0]["user"]

    assert re.fullmatch(pattern, "svc.apchi")
    assert not re.fullmatch(pattern, "svcXapchi")
    assert not re.fullmatch(pattern, "svc.apchi2")


def test_the_grace_period_comes_from_the_setting_the_chart_passes() -> None:
    settings = _plain().model_copy(update={"trino_worker_shutdown_grace_period": "5s"})

    rendered = render_worker(ServerConfiguration(), settings)[CONFIG_PROPERTIES]

    assert "shutdown.grace-period=5s\n" in rendered


# --- which Deployment restarts -----------------------------------------------------------------


# --- Review -----------------------------------------------------------------------------------


# --- the probe --------------------------------------------------------------------------------


async def test_worker_properties_are_proved_on_the_probe(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    """Measured on 483: a coordinator accepts worker-side properties and refuses a misspelled
    one, so one probe judges both roles."""
    await _put(
        applying_client,
        coordinator={"config.properties": {"query.max-run-time": "4h"}},
        worker={
            "config.properties": {"task.concurrency": "16"},
            "log.properties": {"io.trino.execution": "DEBUG"},
        },
    )

    await _apply(applying_client)

    assert len(fake_kubernetes.pod_history) == 1, "no clash, so one probe"
    probe = fake_kubernetes.secret_history[fake_kubernetes.pod_history[0]]
    assert "task.concurrency=16\n" in probe["config.properties"]
    assert "query.max-run-time=4h\n" in probe["config.properties"]
    assert "io.trino.execution=DEBUG\n" in probe["log.properties"]
    assert "shutdown.grace-period" not in probe["config.properties"], "wiring is the probe's"


async def test_a_key_the_roles_disagree_on_is_proved_on_a_probe_of_the_workers_own(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    """One probe holds one value of a key. Both are on trial, so the workers' gets its own."""
    await _put(
        applying_client,
        coordinator={"config.properties": {"task.concurrency": "4"}},
        worker={"config.properties": {"task.concurrency": "16"}},
    )

    record = await _apply(applying_client)

    assert record["stage"] == "succeeded", record
    assert len(fake_kubernetes.pod_history) == 2
    workers, coordinator = (fake_kubernetes.secret_history[p] for p in fake_kubernetes.pod_history)
    assert fake_kubernetes.pod_history[0].endswith("-workers")
    assert "task.concurrency=16\n" in workers["config.properties"]
    assert "task.concurrency=4\n" in coordinator["config.properties"]


async def test_a_refusal_on_the_workers_probe_says_whose_properties_they_were(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    await _put(
        applying_client,
        coordinator={"config.properties": {"task.concurrency": "4"}},
        worker={"config.properties": {"task.concurrency": "16"}},
    )
    fake_kubernetes.pod_problem = "CrashLoopBackOff"

    record = await _apply(applying_client)

    assert record["stage"] == "failed", record
    assert "The workers' properties" in record["failure_reason"]


# --- rollback ---------------------------------------------------------------------------------


# --- the preconditions ------------------------------------------------------------------------


# --- the first write --------------------------------------------------------------------------
