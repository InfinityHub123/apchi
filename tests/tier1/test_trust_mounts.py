"""What the validation probe trusts: the CA bundle and Java truststore the platform mounts into
every Trino pod, mounted the same way into the probe. Without them a catalog behind an internal
CA fails validation while working on the cluster."""

from typing import Any

import pytest
from pydantic import ValidationError

from app.config import (
    CA_BUNDLE_PATH,
    TRUSTSTORE_DIR,
    TRUSTSTORE_PATH,
    MountedFile,
    Settings,
    Truststore,
)
from app.pipeline.validation import manifest

SPEC = {"containers": [{"name": "trino-coordinator", "image": "trinodb/trino:484"}]}
BUNDLE = MountedFile(config_map="trusted-ca", key="ca-bundle.crt")
STORE = Truststore(secret="truststore", key="cacerts")


def _probe(**settings: Any) -> dict[str, Any]:
    return manifest("probe", SPEC, {"/etc/trino/config.properties": ""}, Settings(**settings))


def test_nothing_is_mounted_when_nothing_is_configured() -> None:
    spec = _probe()["spec"]
    assert {v["name"] for v in spec["volumes"]} == {"no-catalogs", "files"}
    assert spec["containers"][0]["env"] == []


def test_the_ca_bundle_is_one_file_at_the_system_path() -> None:
    """A single file, so the rest of /etc/pki/tls/certs -- the image's hash links -- stays."""
    spec = _probe(validation_ca_bundle=BUNDLE)["spec"]

    assert {
        "name": "ca-bundle",
        "configMap": {
            "name": "trusted-ca",
            "items": [{"key": "ca-bundle.crt", "path": "ca-bundle.crt"}],
        },
    } in spec["volumes"]
    assert {"name": "ca-bundle", "mountPath": CA_BUNDLE_PATH, "subPath": "ca-bundle.crt"} in spec[
        "containers"
    ][0]["volumeMounts"]


def test_the_truststore_is_mounted_and_the_jvm_pointed_at_it() -> None:
    """Java reads only its own store, so a mounted one is used only because the JVM is told."""
    container = _probe(validation_java_truststore=STORE)["spec"]["containers"][0]

    assert {"name": "truststore", "mountPath": TRUSTSTORE_DIR} in container["volumeMounts"]
    assert {
        "name": "JDK_JAVA_OPTIONS",
        "value": f"-Djavax.net.ssl.trustStore={TRUSTSTORE_PATH}",
    } in container["env"]


def test_a_truststore_password_comes_from_its_secret_and_never_appears() -> None:
    store = STORE.model_copy(update={"password_secret": "truststore-pw", "password_key": "pw"})
    container = _probe(validation_java_truststore=store)["spec"]["containers"][0]
    env = {e["name"]: e for e in container["env"]}

    assert env["TRUSTSTORE_PASSWORD"]["valueFrom"] == {
        "secretKeyRef": {"name": "truststore-pw", "key": "pw"}
    }
    # Kubernetes expands $(VAR) only from a variable defined before it.
    names = [e["name"] for e in container["env"]]
    assert names.index("TRUSTSTORE_PASSWORD") < names.index("JDK_JAVA_OPTIONS")
    assert (
        "-Djavax.net.ssl.trustStorePassword=$(TRUSTSTORE_PASSWORD)"
        in env["JDK_JAVA_OPTIONS"]["value"]
    )


@pytest.mark.parametrize("fields", [{"key": "k"}, {"key": "k", "config_map": "a", "secret": "b"}])
def test_a_source_names_exactly_one_of_a_configmap_and_a_secret(fields: dict[str, str]) -> None:
    with pytest.raises(ValidationError, match="exactly one"):
        MountedFile(**fields)


def test_a_password_is_named_whole() -> None:
    with pytest.raises(ValidationError, match="go together"):
        Truststore(secret="s", key="cacerts", password_secret="pw")
