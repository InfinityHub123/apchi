"""Assert charts/apchi renders a Trino that the Apchi it also renders will accept.

Apchi refuses to Apply against a deployment that cannot support what it is about to do,
and every one of those preconditions exists because breaking it produces a failure that
does not look like its cause -- Apchi writes a Secret, the write succeeds, Apchi reports
success, and Trino never sees the change (§16).

A chart that ships with Apchi must not be able to break them. So this renders it and runs
Apchi's own `check()` against the result, rather than a second opinion about what the
checks mean. Run with no arguments to check; `--print` dumps the coordinator's mounts.

It caught two things while the chart was being written: a mount of the user-mapping file
under a volume name Apchi did not recognise, which Apchi reads as somebody else fighting it
over one file, and the whole class of problem that made Apchi refuse the official Trino
chart.

Apchi is checked **as the chart configures it**: its settings are built from the environment
the chart renders for the Apchi container, not from Apchi's defaults, so a value the chart
passes wrongly fails here. And the Secrets the chart creates must be the ones its coordinator
mounts -- Apchi writes them and Trino reads them, and nothing reconciles a mismatch: Apchi
would report a successful Apply the Cluster never saw.
"""

import asyncio
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import yaml

from app.adapters.kubernetes import FORBIDDEN_CREDENTIAL_BITS, TRINO_GROUP
from app.config import Settings
from app.pipeline.bootstrap import desired_secrets
from app.pipeline.preconditions import PodSpec, PreconditionFailed, check
from app.sections.admin import AdminValues

ROOT = Path(__file__).resolve().parents[1]
CHART = ROOT / "charts" / "apchi"

#: The release is deliberately not called `trino` or `apchi`: the names Apchi is configured
#: with must come from the chart's helpers, not from a release name that happens to match.
VALUES = (
    "--values",
    str(CHART / "ci" / "https.yaml"),
    "--set",
    "trino.worker.replicas=1",
)
#: The quickstart's shape: plain HTTP and the name a client sends.
INSECURE_VALUES = (
    "--set",
    "mongodb.deploy=true",
    "--set",
    "trino.worker.replicas=1",
    "--set",
    "trino.https.enabled=false",
)
#: The same, with a CA bundle and a Java truststore mounted into every pod -- which adds mounts
#: to the coordinator, so the preconditions are checked against that shape as well.
TRUST_VALUES = VALUES + (
    "--set",
    "caBundle.configMap=trusted-ca",
    "--set",
    "javaTruststore.existingSecret=truststore",
)
#: Trino serving HTTPS itself and exposed by passthrough: a second port, an initContainer and
#: two more volumes on the coordinator.
HTTPS_VALUES = VALUES + (
    "--set",
    "trino.https.enabled=true",
    "--set",
    "trino.https.existingSecret=trino-server-tls",
    "--set",
    "expose.kind=route",
    "--set",
    "expose.trino.host=trino.example.com",
    "--set",
    "expose.trino.termination=passthrough",
)
#: The same, with the client CA from a Secret of its own rather than the server certificate's.
CLIENT_CA_VALUES = HTTPS_VALUES + ("--set", "trino.https.clientCa.existingSecret=client-ca")
#: OpenShift's restricted-v2: no fsGroup on Trino's pods, which the platform assigns at
#: admission, and their credentials still 0640 (#337).
RESTRICTED_VALUES = VALUES + ("--set", "restrictedPodSecurity=true")
RELEASE = "check"


class _Cluster:
    """Only the reads the preconditions make. Anything else is a bug in this script."""

    def __init__(
        self,
        config_maps: dict[str, Any],
        secrets: dict[str, Any],
        pod_specs: dict[str, Any],
    ) -> None:
        self._config_maps = config_maps
        self._secrets = secrets
        self._pod_specs = pod_specs

    async def read_config_map(self, name: str) -> dict[str, str] | None:
        return self._config_maps.get(name)

    async def read_secret(self, name: str) -> dict[str, str] | None:
        return self._secrets.get(name)

    async def deployment_pod_spec_if_present(self, deployment: str) -> dict[str, Any] | None:
        """The worker's template, from the same render. Served rather than refused because
        the credential precondition reads both roles (#184), and a chart whose worker leaks
        keys should fail here rather than on somebody's first Apply."""
        return self._pod_specs.get(deployment)

    async def admitted_fs_groups(self, deployment: str) -> list[int | None]:
        """No pod has been admitted from a rendered chart."""
        return []

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"the preconditions must not reach the Cluster for {name!r}")


def _rendered(chart: Path, *values: str) -> list[dict[str, Any]]:
    completed = subprocess.run(
        ["helm", "template", RELEASE, str(chart), *values],
        capture_output=True,
        text=True,
        check=True,
    )
    return [document for document in yaml.safe_load_all(completed.stdout) if document]


def _apchi_secrets(settings: Settings) -> dict[str, dict[str, str]]:
    return desired_secrets(settings, {}, AdminValues())


#: Volumes holding what the operator names in values rather than what the chart creates: what
#: every pod trusts, and the certificate Trino serves HTTPS with. Their Secrets are the
#: operator's, so they are not expected among the chart's own.
OPERATORS_OWN = ("ca-bundle", "java-truststore", "https-source", "https-client-ca")


def _name_disagreements(documents: list[dict[str, Any]]) -> list[str]:
    """Where the coordinator mounts a Secret neither the chart nor Apchi creates.

    Compared through what the chart renders rather than by reading values, because a default
    that is overridden in a template is the kind of disagreement reading values would miss.
    """
    written = {d["metadata"]["name"] for d in documents if d["kind"] == "Secret"}
    # Apchi writes its own on its first start -- the chart creates none of them, because Argo
    # CD recreated a chart-created one on every sync. Each must still be the Secret the Apchi
    # this chart renders is told to write, or the coordinator waits for it forever.
    written |= set(_apchi_secrets(_apchi_settings(documents)))
    coordinator = _coordinator(documents)
    spec = PodSpec.model_validate(coordinator["spec"]["template"]["spec"])
    mounted = {
        volume.secret_name: volume.name
        for volume in spec.volumes
        if volume.secret_name and volume.name not in OPERATORS_OWN
    }

    problems = [
        f"the coordinator mounts Secret {secret!r} (as volume {volume!r}) that the chart "
        "creates, and Apchi does not write"
        for secret, volume in sorted(mounted.items())
        if secret not in written
    ]
    # The reverse is not a problem: Apchi writes Secrets the coordinator never mounts,
    # because Apchi adds those volumes to the pod template itself when something is
    # configured -- the absence of the mount is how "none configured" is expressed.
    return problems


#: The Secret volumes that carry credentials, by volume name. The catalog seed holds every
#: catalog's `connection-password`; the certificate volume holds private keys. Named here
#: rather than inferred, because "does this volume carry a secret worth protecting" is a
#: judgement about content and not something a renderer can answer.
CREDENTIAL_VOLUMES = ("catalog-seed", "client-certificates", "server-config")


def _permission_problems(
    documents: list[dict[str, Any]], platform_assigns_group: bool
) -> list[str]:
    """Whether every pod mounting credentials restricts them, and can still read them.

    Both halves, because each is useless alone: without `defaultMode` the kubelet writes
    0644 and the file is world-readable, and without `fsGroup` a 0640 Secret file is
    root-only and Trino -- uid 1000 -- cannot read its own private keys. A chart that
    shipped one without the other would either leak keys or fail to start. §13.2.

    Kept after §16 grew the credential precondition, which refuses the same thing at runtime on
    both roles (#184), because this catches it a stage earlier and in a form that one cannot.
    It reads the chart as rendered, where a volume that asks for no mode has none -- the API
    server fills `defaultMode` in with 0644, so a pod template read back from a live cluster
    never shows the absent case. And it needs no cluster, so a chart that would leak keys
    fails CI rather than the first Apply after someone installs it.

    Under restrictedPodSecurity the pod has to set no fsGroup at all: OpenShift's restricted-v2
    refuses any but the namespace's and gives a pod that sets none exactly that one (#337).
    """
    problems: list[str] = []
    for document in documents:
        if document["kind"] != "Deployment":
            continue
        name = document["metadata"]["name"]
        spec = document["spec"]["template"]["spec"]
        volumes = {
            volume["name"]: volume for volume in spec.get("volumes") or [] if volume.get("secret")
        }
        carries = [volume for volume in CREDENTIAL_VOLUMES if volume in volumes]
        if not carries:
            continue
        group = (spec.get("securityContext") or {}).get("fsGroup")
        if platform_assigns_group and group is not None:
            problems.append(
                f"{name} pins securityContext.fsGroup {group} under restrictedPodSecurity, "
                f"which restricted-v2 refuses unless it is the namespace's -- the one it gives "
                f"a pod that sets none"
            )
        elif not platform_assigns_group and group != TRINO_GROUP:
            problems.append(
                f"{name} mounts {', '.join(carries)} without "
                f"securityContext.fsGroup: {TRINO_GROUP}, so a restricted file would not be "
                f"owned by a group Trino belongs to and it could not read it"
            )
        for volume in carries:
            mode = volumes[volume]["secret"].get("defaultMode")
            if mode is None:
                problems.append(
                    f"{name}'s {volume} volume sets no defaultMode, so the kubelet writes "
                    f"its files 0644 -- world-readable, and libpq refuses a key file like that"
                )
            elif mode & FORBIDDEN_CREDENTIAL_BITS:
                problems.append(
                    f"{name}'s {volume} volume has defaultMode {mode:#o}, which grants "
                    f"group-write, group-execute or world access to a credential"
                )
    return problems


def _coordinator(documents: list[dict[str, Any]]) -> dict[str, Any]:
    for document in documents:
        labels = document["metadata"].get("labels") or {}
        if (
            document["kind"] == "Deployment"
            and labels.get("app.kubernetes.io/component") == "coordinator"
        ):
            return document
    raise AssertionError("the chart rendered no coordinator Deployment")


def _apchi_settings(documents: list[dict[str, Any]]) -> Settings:
    """Apchi's settings exactly as the chart configures them.

    Only plain values: one taken from the pod at runtime (the namespace) or from a Secret is
    left at Apchi's default, which is what it would read here anyway.
    """
    for document in documents:
        labels = document["metadata"].get("labels") or {}
        if document["kind"] == "Deployment" and labels.get("app.kubernetes.io/name") == "apchi":
            spec = document["spec"]["template"]["spec"]
            if spec["containers"][0]["name"] != "apchi":
                continue
            env = spec["containers"][0].get("env") or []
            # A structured setting arrives as JSON in an env var, which pydantic-settings
            # decodes from the environment but not from keyword arguments.
            values = {
                item["name"].removeprefix("APCHI_").lower(): (
                    json.loads(item["value"])
                    if item["value"].startswith(("{", "["))
                    else item["value"]
                )
                for item in env
                if "value" in item
            }
            return Settings(_env_file=None, **values)  # type: ignore[call-arg]
    raise AssertionError("the chart rendered no Apchi Deployment")


def main() -> int:
    for values in (
        VALUES,
        INSECURE_VALUES,
        TRUST_VALUES,
        HTTPS_VALUES,
        CLIENT_CA_VALUES,
        RESTRICTED_VALUES,
    ):
        if failed := _check(values):
            return failed
    return 0


def _check(values: tuple[str, ...]) -> int:
    documents = _rendered(CHART, *values)
    coordinator = _coordinator(documents)
    spec = PodSpec.model_validate(coordinator["spec"]["template"]["spec"])

    if "--print" in sys.argv:
        for container in spec.every_container:
            print(container.name)
            for mount in container.volume_mounts:
                sub = f" (subPath {mount.sub_path})" if mount.sub_path else ""
                print(f"  {mount.mount_path}{sub} <- {mount.name}")
        return 0

    disagreements = _name_disagreements(documents)
    if disagreements:
        print("The chart does not agree with itself:", file=sys.stderr)
        for problem in disagreements:
            print(f"  - {problem}", file=sys.stderr)
        return 1

    exposed = _permission_problems(documents, "restrictedPodSecurity=true" in values)
    if exposed:
        print("The chart would expose credentials on disk:", file=sys.stderr)
        for problem in exposed:
            print(f"  - {problem}", file=sys.stderr)
        return 1

    settings = _apchi_settings(documents)
    cluster = _Cluster(
        {
            d["metadata"]["name"]: (d.get("data") or {})
            for d in documents
            if d["kind"] == "ConfigMap"
        },
        # As the Apchi this chart configures writes them on its first start: the files the
        # preconditions read, config.properties and access-control.properties among them.
        _apchi_secrets(settings),
        {
            d["metadata"]["name"]: d["spec"]["template"]["spec"]
            for d in documents
            if d["kind"] == "Deployment"
        },
    )
    try:
        asyncio.run(check(cluster, spec, settings))  # type: ignore[arg-type]
    except PreconditionFailed as exc:
        print("Apchi would refuse the Trino this chart renders:", file=sys.stderr)
        for problem in exc.problems:
            print(f"  - {problem}", file=sys.stderr)
        return 1
    print(
        f"charts/apchi's Trino satisfies every precondition of the Apchi it configures "
        f"({len(spec.volumes)} volumes), restricts {len(CREDENTIAL_VOLUMES)} credential "
        "volumes, and mounts only Secrets Apchi writes or the operator names"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
