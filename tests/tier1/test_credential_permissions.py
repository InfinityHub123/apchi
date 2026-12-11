"""Credential files Apchi puts on a pod are not world-readable.

A Secret volume's files are written 0644 and owned by **root** unless the pod says
otherwise, and Trino runs as uid 1000. Those two facts between them are why this needs
tests rather than a constant: 0644 leaks a private key to every process in the pod and
libpq refuses to use it at all, while the obvious fix of 0600 produces a root-only file
Trino cannot read. 0640 plus an `fsGroup` is the one combination that is both restricted
and readable. See §13.2.

The real adapter is exercised here rather than the fake. `RealKubernetes` loads its client
lazily, so it can be built without a cluster and asked what patch it would send -- which is
the decision worth testing, and the fake can only mirror it. What the kubelet then does with
that patch is tier 2's, in `test_validation_pod.py`.
"""

from typing import Any

import pytest

from app.adapters.kubernetes import CREDENTIAL_FILE_MODE, RealKubernetes
from app.pipeline.validation import validation_manifest

TRINO_IMAGE = "trinodb/trino:484"


def test_the_mode_is_restricted_but_still_group_readable() -> None:
    """0600 would be root-only, because a Secret file is root-owned whatever the container
    runs as. Group-read is what Trino needs and what libpq still accepts."""
    assert CREDENTIAL_FILE_MODE == 0o640
    # No world bits, no group write, no group execute -- libpq's exact rule for a
    # root-owned key file.
    assert not CREDENTIAL_FILE_MODE & 0o037
    # And readable by the group, or Trino could not read its own keys.
    assert CREDENTIAL_FILE_MODE & 0o040


class _Patched(RealKubernetes):
    """A RealKubernetes that records its patch instead of sending it."""

    def __init__(self, fs_group: int | None, admitted: list[int | None] | None = None) -> None:
        super().__init__(namespace="apchi")
        self._fs_group_value = fs_group
        self._admitted = [fs_group] if admitted is None else admitted
        self.patches: list[dict[str, Any]] = []

    async def admitted_fs_groups(self, deployment: str) -> list[int | None]:
        return self._admitted

    async def deployment_pod_spec(self, deployment: str) -> dict[str, Any]:
        if self._fs_group_value is None:
            return {"containers": []}
        return {"containers": [], "securityContext": {"fsGroup": self._fs_group_value}}

    async def _patch_deployment(self, deployment: str, patch: dict[str, Any]) -> None:
        self.patches.append(patch)


def test_the_validation_probe_restricts_the_files_it_holds() -> None:
    """The probe holds the same files as the Cluster, private keys included. Unlike the
    Cluster's pod template this one is Apchi's, so it simply sets both halves."""
    manifest = validation_manifest(
        "apchi-validate-probe", TRINO_IMAGE, 600, {"/etc/trino/certs/finance.key": "key material"}
    )

    spec = manifest["spec"]
    files = next(v for v in spec["volumes"] if v["name"] == "section-files")
    assert files["secret"]["defaultMode"] == CREDENTIAL_FILE_MODE
    # Without the group the mode above is root-only and the probe cannot read its own
    # configuration, which would fail every Validation for a reason that is not the
    # Candidate's.
    assert spec["securityContext"]["fsGroup"] == 1000


def test_a_probe_with_no_section_files_still_declares_the_group() -> None:
    """Nothing to restrict, and the group costs nothing -- but a probe that declared it
    only sometimes would behave differently depending on which Sections were staged."""
    manifest = validation_manifest("apchi-validate-probe", TRINO_IMAGE, 600, {})

    assert manifest["spec"]["securityContext"]["fsGroup"] == 1000
    assert not [v for v in manifest["spec"]["volumes"] if v["name"] == "section-files"]


@pytest.mark.parametrize("mode", [0o644, 0o666, 0o604, 0o660, 0o641])
def test_the_modes_libpq_refuses_are_the_ones_with_group_or_world_access(mode: int) -> None:
    """The rule, written out, because it is the reason for the constant above. libpq refuses
    a root-owned key file with any world bit, group write or group execute -- and nothing
    else. Reproduced from `fe-secure-openssl.c`: the mask is `S_IWGRP | S_IXGRP | S_IRWXO`
    for a root-owned file."""
    assert mode & 0o037, f"{mode:#o} should be a mode libpq refuses"
    assert mode != CREDENTIAL_FILE_MODE


# --- Restricted pod security: OpenShift's restricted-v2 -------------------------------------
#
# There the platform refuses any fsGroup but the namespace's, gives a pod that sets none exactly
# that one at admission, and runs it as an arbitrary uid (#337). These are the shapes Apchi
# builds and accepts under `restricted_pod_security`.

_RESOURCES = {"requests": {"cpu": "500m", "memory": "2Gi"}, "limits": {"cpu": 2, "memory": "2Gi"}}


def _restricted_probe(files: dict[str, str] | None = None) -> dict[str, Any]:
    return validation_manifest(
        "apchi-validate-probe", TRINO_IMAGE, 600, files, restricted=True, resources=_RESOURCES
    )


def test_a_restricted_probe_leaves_the_uid_and_the_group_to_the_platform() -> None:
    """restricted-v2 refuses an fsGroup outside the namespace's range and assigns the uid
    itself, so neither is set. What the container asks for -- no escalation, no capabilities,
    seccomp, non-root -- is what restricted-v2 requires anyway, and what Kubernetes' own
    restricted level refuses a pod without, so that is set on every probe."""
    spec = _restricted_probe({"/etc/trino/certs/finance.key": "key"})["spec"]

    assert "securityContext" not in spec, "no fsGroup: the namespace's range is the platform's"
    container = spec["containers"][0]["securityContext"]
    assert container == {
        "allowPrivilegeEscalation": False,
        "capabilities": {"drop": ["ALL"]},
        "runAsNonRoot": True,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    assert "runAsUser" not in container and "runAsGroup" not in container


def test_a_restricted_probe_can_write_trinos_data_directory() -> None:
    """The image's /data/trino belongs to uid 1000, and as any other uid Trino dies before
    logging anything useful: `mkdir /data/trino/var: permission denied`."""
    spec = _restricted_probe()["spec"]

    assert {"name": "data", "mountPath": "/data/trino"} in spec["containers"][0]["volumeMounts"]
    assert {"name": "data", "emptyDir": {}} in spec["volumes"]


def test_a_restricted_probe_still_restricts_its_files() -> None:
    """The group that reads them is the namespace's, which restricted-v2 gives the probe at
    admission, so they need not be world-readable."""
    spec = _restricted_probe({"/etc/trino/certs/finance.key": "key"})["spec"]

    files = next(v for v in spec["volumes"] if v["name"] == "section-files")
    assert files["secret"]["defaultMode"] == CREDENTIAL_FILE_MODE


@pytest.mark.parametrize("restricted", [True, False])
def test_the_probe_carries_the_configured_resources(restricted: bool) -> None:
    """The probe is Apchi's to build, so a fleet that requires limits on every container has
    nowhere else to set them."""
    manifest = validation_manifest(
        "apchi-validate-probe", TRINO_IMAGE, 600, restricted=restricted, resources=_RESOURCES
    )

    assert manifest["spec"]["containers"][0]["resources"] == _RESOURCES


def test_a_probe_with_no_resources_configured_sets_none() -> None:
    manifest = validation_manifest("apchi-validate-probe", TRINO_IMAGE, 600)

    assert "resources" not in manifest["spec"]["containers"][0]
