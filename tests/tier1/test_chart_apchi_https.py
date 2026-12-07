"""Which of Apchi's ports its Route reaches (#339): HTTP for edge, HTTPS for passthrough and
reencrypt, and those two refused while Apchi serves no HTTPS."""

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

CHART = Path(__file__).resolve().parents[2] / "charts" / "apchi"
HTTPS = ("--set", "https.enabled=true", "--set", "https.existingSecret=apchi-tls")


def _render(*values: str) -> list[dict[str, Any]]:
    rendered = subprocess.run(
        [
            "helm",
            "template",
            "rel",
            str(CHART),
            "--values",
            str(CHART / "ci" / "https.yaml"),
            "--set",
            "expose.kind=route",
            "--set",
            "expose.apchi.host=apchi.example.com",
            *values,
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return [d for d in yaml.safe_load_all(rendered) if d]


def _route(documents: list[dict[str, Any]]) -> dict[str, Any]:
    return next(
        d for d in documents if d["kind"] == "Route" and d["metadata"]["name"] == "rel-apchi"
    )


@pytest.mark.parametrize(
    ("termination", "port", "values"),
    [
        ("edge", "http", ()),
        ("edge", "http", HTTPS),
        ("passthrough", "https", HTTPS),
        ("reencrypt", "https", HTTPS),
    ],
)
def test_the_route_reaches_the_port_its_termination_needs(
    termination: str, port: str, values: tuple[str, ...]
) -> None:
    documents = _render("--set", f"expose.apchi.termination={termination}", *values)

    route = _route(documents)
    assert route["spec"]["port"]["targetPort"] == port
    assert route["spec"]["tls"]["termination"] == termination
    service = next(
        d for d in documents if d["kind"] == "Service" and d["metadata"]["name"] == "rel-apchi"
    )
    assert port in {p["name"] for p in service["spec"]["ports"]}


@pytest.mark.parametrize("termination", ["passthrough", "reencrypt"])
def test_tls_to_the_pod_is_refused_while_apchi_serves_only_http(termination: str) -> None:
    with pytest.raises(subprocess.CalledProcessError) as refused:
        _render("--set", f"expose.apchi.termination={termination}")
    assert "set https.enabled and https.existingSecret, or use edge" in refused.value.stderr


def test_https_without_its_secret_is_refused() -> None:
    with pytest.raises(subprocess.CalledProcessError) as refused:
        _render("--set", "https.enabled=true")
    assert "https.existingSecret is required" in refused.value.stderr


def test_the_probes_stay_on_http() -> None:
    apchi = next(
        d
        for d in _render(*HTTPS)
        if d["kind"] == "Deployment" and d["metadata"]["name"] == "rel-apchi"
    )["spec"]["template"]["spec"]["containers"][0]
    assert apchi["readinessProbe"]["httpGet"]["port"] == "http"
    assert apchi["livenessProbe"]["httpGet"]["port"] == "http"
