"""Every container Apchi runs meets Kubernetes' "restricted" Pod Security level: its own pod as
charts/apchi renders it, across the shapes that add mounts, and the validation pod it builds."""

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.config import Settings
from app.pipeline.validation import manifest

CHART = Path(__file__).resolve().parents[2] / "charts" / "apchi"
RESTRICTED = {
    "allowPrivilegeEscalation": False,
    "capabilities": {"drop": ["ALL"]},
    "runAsNonRoot": True,
    "seccompProfile": {"type": "RuntimeDefault"},
}
SHAPES = {
    "default": (),
    "https": ("--set", "https.enabled=true", "--set", "https.existingSecret=tls"),
    "trust": ("--set", "caBundle.configMap=ca", "--set", "javaTruststore.existingSecret=ts"),
}


def _render(*values: str) -> list[dict[str, Any]]:
    finished = subprocess.run(
        ["helm", "template", "rel", str(CHART), "--values", str(CHART / "ci" / "https.yaml"),
         *values],
        capture_output=True, text=True, check=True,
    )  # fmt: skip
    return [d for d in yaml.safe_load_all(finished.stdout) if d]


def _apchi(documents: list[dict[str, Any]]) -> dict[str, Any]:
    (deployment,) = [d for d in documents if d["kind"] == "Deployment"]
    spec: dict[str, Any] = deployment["spec"]["template"]["spec"]
    return spec


@pytest.mark.parametrize("shape", list(SHAPES))
def test_apchis_container_is_restricted(shape: str) -> None:
    spec = _apchi(_render(*SHAPES[shape]))

    for container in spec.get("initContainers", []) + spec["containers"]:
        assert container["securityContext"] == RESTRICTED, container["name"]


def test_under_restricted_pod_security_no_group_is_pinned_and_the_key_stays_0640() -> None:
    """restricted-v2 refuses any fsGroup but the namespace's and gives a pod that sets none that
    one, so the chart sets none and the key stays group-readable only."""
    spec = _apchi(_render("--set", "restrictedPodSecurity=true", *SHAPES["https"]))

    assert "fsGroup" not in spec.get("securityContext", {})
    for volume in spec.get("volumes", []):
        mode = volume.get("secret", {}).get("defaultMode")
        assert mode is None or mode & 0o007 == 0, volume


def test_the_validation_pod_apchi_builds_is_restricted() -> None:
    """Apchi creates this one itself, so no chart value could fix it: a namespace enforcing the
    restricted level would refuse it, and every validation fail before Trino had run. Its files
    hold keys, so they are group-readable only."""
    spec = {"containers": [{"name": "trino-coordinator", "image": "trinodb/trino:484"}]}
    files = {"/etc/trino/x": "y"}

    pod = manifest("p", spec, files, Settings())["spec"]
    assert pod["containers"][0]["securityContext"] == {**RESTRICTED, "runAsUser": 1000}
    assert pod["securityContext"] == {"fsGroup": 1000}
    (secret,) = [v["secret"] for v in pod["volumes"] if "secret" in v]
    assert secret["defaultMode"] == 0o640

    restricted = manifest("p", spec, files, Settings(restricted_pod_security=True))["spec"]
    assert restricted["containers"][0]["securityContext"] == RESTRICTED
    assert "securityContext" not in restricted
