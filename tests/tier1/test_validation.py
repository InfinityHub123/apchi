"""Validation against an ephemeral Trino.

The Cluster is one container, the ephemeral coordinator another: validating against
the Cluster's own Trino would create the catalog for real and prove nothing. What
these tests care about is that a configuration Trino rejects never reaches the
Cluster, and that the pod standing in for it always goes away.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from httpx import ASGITransport, AsyncClient

from app.config import MountedFile, Settings, Truststore
from app.main import create_app
from app.pipeline.validation import ROLE_LABEL, VALIDATION_ROLE, validation_manifest
from tests.conftest import FakeKubernetes
from tests.conftest import apply_record as _apply
from tests.conftest import validated as _validation

MEMORY = {"name": "scratch", "connector": "memory", "properties": {}}
#: Passes static validation and is then rejected by a real Trino, which is exactly the gap
#: Trino validation exists to fill.
#:
#: It used to be a connector that did not exist, `nosuchconnector`. That is now refused at
#: request time (#170), so it can no longer reach an Apply -- and a test whose subject is
#: Validation needs a configuration only Trino can judge. `memory` is a real connector with
#: no curated schema, so its properties pass through unvalidated; Trino then refuses to build
#: it because nothing consumed the property. Verified against Trino 483: "Configuration
#: property 'no-such-property' was not used".
IMAGINARY = {
    "name": "imaginary",
    "connector": "memory",
    "properties": {"no-such-property": "1"},
}
SECRET = "trino-catalog-seed"


@asynccontextmanager
async def _running(settings: Settings, kubernetes: FakeKubernetes) -> AsyncIterator[AsyncClient]:
    """An app with settings of the test's choosing, for the cases that need a
    different validation timeout than production would use."""
    app = create_app(settings)
    app.state.kubernetes = kubernetes
    async with (
        AsyncClient(transport=ASGITransport(app=app), base_url="https://apchi") as client,
        app.router.lifespan_context(app),
    ):
        yield client


async def test_a_catalog_trino_rejects_fails_the_apply(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    await applying_client.post("/api/v1/catalogs", json=IMAGINARY)

    record = await _apply(applying_client)

    assert record["stage"] == "failed"
    assert "imaginary" in record["failure_reason"]


async def test_the_failure_names_the_resource_and_the_reason(
    applying_client: AsyncClient,
) -> None:
    await applying_client.post("/api/v1/catalogs", json=IMAGINARY)

    verdict = await _validation(applying_client)

    assert verdict["outcome"] == "failed"
    assert [(f["section"], f["resource"]) for f in verdict["failures"]] == [
        ("catalogs", "imaginary")
    ]
    # Trino's own words, not a paraphrase: the reason an Operator reads has to be the one
    # the coordinator gave, or fixing the Candidate becomes guesswork.
    assert "'no-such-property' was not used" in verdict["failures"][0]["reason"]


async def test_validation_runs_once_per_apply_not_once_per_catalog(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    """A pod per resource would be slow and expensive for something the Validate
    action already offers on demand."""
    for name in ("one", "two", "three"):
        await applying_client.post("/api/v1/catalogs", json={**MEMORY, "name": name})

    record = await _apply(applying_client)

    assert record["stage"] == "succeeded", record.get("failure_reason")
    assert len(fake_kubernetes.pod_history) == 1


async def test_the_validation_pod_is_deleted_when_validation_passes(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    await applying_client.post("/api/v1/catalogs", json=MEMORY)

    await _apply(applying_client)

    assert fake_kubernetes.pod_history
    assert fake_kubernetes.pods == {}


async def test_the_validation_pod_is_deleted_when_validation_fails(
    applying_client: AsyncClient, fake_kubernetes: FakeKubernetes
) -> None:
    """Cleanup on the failure path matters more than on the happy one: the failure
    path is the one that runs unattended at three in the morning."""
    await applying_client.post("/api/v1/catalogs", json=IMAGINARY)

    await _apply(applying_client)

    assert fake_kubernetes.pod_history
    assert fake_kubernetes.pods == {}


async def test_a_coordinator_that_never_serves_fails_validation(
    settings: Settings, fake_kubernetes: FakeKubernetes
) -> None:
    """The hard timeout. A pod that never becomes ready must fail Validation rather
    than hang the pipeline."""
    fake_kubernetes.pod_never_serves = True
    quick = settings.model_copy(update={"validation_timeout_seconds": 1.0})

    async with _running(quick, fake_kubernetes) as client:
        await client.post("/api/v1/catalogs", json=MEMORY)

        verdict = await _validation(client)

    assert verdict["outcome"] == "failed"
    assert "not serving within 1s" in verdict["failures"][0]["reason"]
    assert fake_kubernetes.pods == {}


async def test_a_pod_that_cannot_start_fails_without_waiting_for_the_timeout(
    settings: Settings, fake_kubernetes: FakeKubernetes
) -> None:
    fake_kubernetes.pod_problem = "ImagePullBackOff: manifest unknown"
    patient = settings.model_copy(update={"validation_timeout_seconds": 600.0})

    async with _running(patient, fake_kubernetes) as client:
        await client.post("/api/v1/catalogs", json=MEMORY)

        verdict = await _validation(client)

    assert verdict["outcome"] == "failed"
    assert "ImagePullBackOff" in verdict["failures"][0]["reason"]


async def test_a_catalog_named_after_an_example_catalog_still_validates(
    applying_client: AsyncClient,
) -> None:
    """The Trino image ships example catalogs -- jmx, memory, tpch, tpcds -- which the
    ephemeral coordinator must not hold. Otherwise a Catalog an Operator quite
    reasonably named `memory` fails Validation as already existing, for a reason
    having nothing to do with the Candidate."""
    await applying_client.post("/api/v1/catalogs", json={**MEMORY, "name": "memory"})

    verdict = await _validation(applying_client)

    assert verdict["outcome"] == "passed", verdict["failures"]


async def test_orphaned_validation_pods_are_swept_at_startup(
    settings: Settings, fake_kubernetes: FakeKubernetes
) -> None:
    """A crash mid-validation leaks a pod, and leaked Trino pods are not cheap."""
    await fake_kubernetes.create_pod(
        {"metadata": {"name": "apchi-validate-orphan", "labels": {ROLE_LABEL: VALIDATION_ROLE}}}
    )

    async with _running(settings, fake_kubernetes):
        pass

    assert fake_kubernetes.pods == {}


async def test_the_probe_is_built_the_way_the_settings_say(
    settings: Settings, fake_kubernetes: FakeKubernetes
) -> None:
    """End to end from Settings, as the chart sets them: no fsGroup under restricted pod
    security, and the configured resources, on the pod Apchi actually creates."""
    fake_kubernetes.pod_never_serves = True
    restricted = settings.model_copy(
        update={
            "validation_timeout_seconds": 1.0,
            "restricted_pod_security": True,
            "validation_resources": {"limits": {"cpu": 2, "memory": "2Gi"}},
        }
    )

    async with _running(restricted, fake_kubernetes) as client:
        await client.post("/api/v1/catalogs", json=MEMORY)
        await _validation(client)

    spec = next(iter(fake_kubernetes.pod_manifests.values()))["spec"]
    assert "securityContext" not in spec
    assert spec["containers"][0]["resources"] == {"limits": {"cpu": 2, "memory": "2Gi"}}


async def test_the_probe_pulls_with_the_coordinators_pull_secrets(
    settings: Settings, fake_kubernetes: FakeKubernetes
) -> None:
    """The probe runs the coordinator's image, so a registry that requires authentication
    lets it pull only with the coordinator's credentials (#340); and a coordinator with none
    gives it none."""
    fake_kubernetes.pod_never_serves = True
    quick = settings.model_copy(update={"validation_timeout_seconds": 1.0})
    fake_kubernetes.pod_spec = {
        **fake_kubernetes.pod_spec,
        "imagePullSecrets": [{"name": "docker-credentials"}],
    }

    async with _running(quick, fake_kubernetes) as client:
        await client.post("/api/v1/catalogs", json=MEMORY)
        await _validation(client)

    spec = next(iter(fake_kubernetes.pod_manifests.values()))["spec"]
    assert spec["imagePullSecrets"] == [{"name": "docker-credentials"}]
    assert "imagePullSecrets" not in validation_manifest("p", "trino", 60)["spec"]


async def test_the_probe_trusts_what_the_settings_name(
    settings: Settings, fake_kubernetes: FakeKubernetes
) -> None:
    """End to end from Settings, which the chart sets as JSON: the probe Apchi creates carries
    the CA bundle and the Java truststore the Cluster's own Trino pods do."""
    fake_kubernetes.pod_never_serves = True
    trusting = settings.model_copy(
        update={
            "validation_timeout_seconds": 1.0,
            "validation_ca_bundle": MountedFile(config_map="trusted-ca", key="ca-bundle.crt"),
            "validation_java_truststore": Truststore(secret="truststore", key="cacerts"),
        }
    )

    async with _running(trusting, fake_kubernetes) as client:
        await client.post("/api/v1/catalogs", json=MEMORY)
        await _validation(client)

    spec = next(iter(fake_kubernetes.pod_manifests.values()))["spec"]
    assert {"ca-bundle", "java-truststore"} <= {v["name"] for v in spec["volumes"]}
