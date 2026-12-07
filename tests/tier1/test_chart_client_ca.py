"""Where the coordinator takes the CA client certificates are checked against (#338): from the
server certificate's Secret by default, or from a Secret or ConfigMap of its own, for an issuer
that keeps only the server's certificate there."""

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

CHART = Path(__file__).resolve().parents[2] / "charts" / "apchi"


def _coordinator(*values: str) -> dict[str, Any]:
    rendered = subprocess.run(
        [
            "helm",
            "template",
            "rel",
            str(CHART),
            "--values",
            str(CHART / "ci" / "https.yaml"),
            *values,
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return next(
        d["spec"]["template"]["spec"]
        for d in yaml.safe_load_all(rendered)
        if d and d["kind"] == "Deployment" and d["metadata"]["name"].endswith("coordinator")
    )


def _volumes(spec: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {v["name"]: v for v in spec["volumes"]}


def _join(spec: dict[str, Any]) -> dict[str, Any]:
    return next(c for c in spec["initContainers"] if c["name"] == "join-https-keystore")


def test_by_default_the_client_ca_is_in_the_server_certificates_secret() -> None:
    spec = _coordinator()

    items = _volumes(spec)["https-source"]["secret"]["items"]
    assert {"key": "ca.crt", "path": "client-ca.pem"} in items
    assert "https-client-ca" not in _volumes(spec)
    assert "cp /etc/trino-https-source/client-ca.pem " in _join(spec)["args"][0]


@pytest.mark.parametrize(
    ("kind", "source"),
    [
        ("existingSecret", {"secret": {"secretName": "issuer-ca"}}),
        ("configMap", {"configMap": {"name": "issuer-ca"}}),
    ],
)
def test_a_client_ca_of_its_own_replaces_the_one_in_the_servers_secret(
    kind: str, source: dict[str, Any]
) -> None:
    spec = _coordinator(
        "--set",
        f"trino.https.clientCa.{kind}=issuer-ca",
        "--set",
        "trino.https.clientCa.key=ca.pem",
    )

    volumes = _volumes(spec)
    assert [i["path"] for i in volumes["https-source"]["secret"]["items"]] == [
        "certificate.pem",
        "key.pem",
    ]
    ((field, body),) = source.items()
    assert volumes["https-client-ca"][field] == {
        **body,
        "items": [{"key": "ca.pem", "path": "client-ca.pem"}],
    }
    join = _join(spec)
    assert (
        "cp /etc/trino-client-ca/client-ca.pem /data/trino-https/client-ca.pem" in join["args"][0]
    )
    assert {"name": "https-client-ca", "mountPath": "/etc/trino-client-ca", "readOnly": True} in (
        join["volumeMounts"]
    )


def test_both_sources_at_once_is_refused() -> None:
    with pytest.raises(subprocess.CalledProcessError) as refused:
        _coordinator(
            "--set",
            "trino.https.clientCa.existingSecret=a",
            "--set",
            "trino.https.clientCa.configMap=b",
        )
    assert "set existingSecret or configMap, not both" in refused.value.stderr
