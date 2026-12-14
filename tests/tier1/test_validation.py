"""Validation, as the merge request's pipeline runs it: a client's configuration on a probe,
which fails the pipeline if Trino refuses it."""

from pathlib import Path

import httpx
import pytest
from testcontainers.core.container import DockerContainer

from app import validate as command
from app import values
from app.config import ValidationSettings
from app.pipeline.validation import ValidationFailed, layout, missing, validate
from tests.conftest import TRINO_IMAGE, VAULT_TOKEN, FakeKubernetes


@pytest.fixture
def probing(fake_kubernetes: FakeKubernetes, trino_validation: DockerContainer) -> FakeKubernetes:
    fake_kubernetes.attach_validation(trino_validation)
    return fake_kubernetes


async def _validate(kubernetes: FakeKubernetes, files: dict[str, str]) -> list[str]:
    warnings = await validate(files, TRINO_IMAGE, [], kubernetes, ValidationSettings(), "probe")
    return [str(w) for w in warnings]


async def test_a_configuration_trino_accepts_passes(probing: FakeKubernetes) -> None:
    assert (
        await _validate(probing, {"catalogs/scratch.properties": "connector.name=memory\n"}) == []
    )
    # The probe and its Secret are gone.
    assert probing.pods == {} and probing.secrets == {}


async def test_a_catalog_trino_refuses_fails_naming_its_file(probing: FakeKubernetes) -> None:
    files = {
        "catalogs/scratch.properties": "connector.name=memory\nmemory.max-data-per-nodee=1GB\n"
    }

    with pytest.raises(ValidationFailed) as failed:
        await _validate(probing, files)

    (failure,) = failed.value.failures
    assert failure.file == "catalogs/scratch.properties"
    assert "memory.max-data-per-nodee" in failure.reason
    assert probing.pods == {} and probing.secrets == {}


async def test_a_catalog_the_probe_cannot_reach_is_a_warning(probing: FakeKubernetes) -> None:
    files = {
        "catalogs/finance.properties": "connector.name=postgresql\n"
        "connection-url=jdbc:postgresql://nowhere.invalid:5432/x\n"
        "connection-user=u\nconnection-password=p\n"
    }

    (warning,) = await _validate(probing, files)

    assert warning.startswith("catalogs/finance.properties: The probe could not reach it")


async def test_a_probe_that_will_not_start_names_the_file_trino_refused(
    probing: FakeKubernetes,
) -> None:
    probing.pod_problem = "CrashLoopBackOff: back-off"
    probing.pod_log = (
        "ERROR main io.trino.server.Server Invalid log level in /etc/trino/log.properties\n"
    )

    with pytest.raises(ValidationFailed) as failed:
        await _validate(probing, {"server/log.properties": "io.trino=LOUD\n"})

    (failure,) = failed.value.failures
    assert failure.file == "server/log.properties"
    assert "Invalid log level" in failure.reason


def test_the_probe_runs_the_image_and_pull_secrets_the_values_name() -> None:
    doc = values.load(
        "trino:\n  image:\n    registry: mirror.example\n    tag: '485'\n"
        "  imagePullSecrets:\n    - name: pull\n"
    )
    assert values.image(doc) == "mirror.example/trinodb/trino:485"
    assert values.pull_secrets(doc) == [{"name": "pull"}]
    digest = values.load("trino:\n  image:\n    tag: '485'\n    digest: sha256:ab\n")
    assert values.image(digest) == "trinodb/trino@sha256:ab"
    # Unpinned, the chart would run its own version, which the values do not say.
    assert values.image(values.load("trino: {}\n")) is None


async def test_the_command_refuses_an_unpinned_image(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "client-a").mkdir()
    (tmp_path / "client-a" / "values.yaml").write_text("trino: {}\n")

    assert await command.main([str(tmp_path / "client-a")]) == 1
    assert "trino.image.tag (or digest) must be pinned" in capsys.readouterr().out


def test_values_files_layer_as_helm_layers_them() -> None:
    doc = values.merged(
        [
            values.load("trino:\n  image:\n    tag: '480'\n  server:\n    workers: 2\n"),
            values.load("trino:\n  image:\n    tag: '485'\n  server: {workers: null}\n"),
        ]
    )
    assert values.dump(doc) == "trino:\n  image:\n    tag: '485'\n  server: {}\n"


def test_the_command_reads_the_layers_the_applications_list(tmp_path: Path) -> None:
    client = tmp_path / "trino" / "acme"
    client.mkdir(parents=True)
    (client / "config.json").write_text('{"infra": {"flavor": "small"}}')
    settings = ValidationSettings(
        values_files=f"{tmp_path}/trino/resources/{{infra.flavor}}.yaml {{folder}}/client.yaml",
        parameters_file="config.json",
    )

    assert command._layers(str(client), settings) == [
        tmp_path / "trino" / "resources" / "small.yaml",
        client / "client.yaml",
    ]


async def test_the_command_refuses_a_layer_it_cannot_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "acme").mkdir()
    (tmp_path / "acme" / "config.json").write_text("{}")
    monkeypatch.setenv("APCHI_VALIDATION_VALUES_FILES", "resources/{flavor}.yaml")
    monkeypatch.setenv("APCHI_VALIDATION_PARAMETERS_FILE", "config.json")

    assert await command.main([str(tmp_path / "acme")]) == 1
    assert "flavor is not a key of config.json" in capsys.readouterr().out


async def test_the_command_fills_in_each_secret_from_vault(
    vault_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    httpx.post(
        f"{vault_url}/v1/secret/data/tier-1/validate/pg",
        headers={"X-Vault-Token": VAULT_TOKEN},
        json={"data": {"value": "s3cret"}},
    ).raise_for_status()
    monkeypatch.setenv("VAULT_ADDR", vault_url)
    monkeypatch.setenv("VAULT_TOKEN", VAULT_TOKEN)
    files = {"catalogs/pg.properties": "password=<path:secret/data/tier-1/validate/pg#value#1>\n"}

    resolved = await command._resolved(files, ValidationSettings())

    assert resolved == {"catalogs/pg.properties": "password=s3cret\n"}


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
