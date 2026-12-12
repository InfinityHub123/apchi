"""The delivery package: a configuration repository rendered for the official Trino chart.

Rendered with helm against chart 1.45.0, the version the package is written for, so a chart
that moved a key fails here.
"""

import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.sections import client_certificates, raw_files

PACKAGE = Path(__file__).resolve().parents[2] / "delivery"
CHART_VERSION = "1.45.0"

CONFIGURATION = {
    "catalogs/pg.properties": (
        "connector.name=postgresql\nconnection-password=<path:secret/data/a/pg#value#3>\n"
    ),
    "access-control/rules.json": '{"catalogs": []}\n',
    "server/config.properties": "query.max-run-time=1h\n",
    "server/coordinator.properties": "some.password=<path:secret/data/a/server#value#1>\n",
    "certificates/c.pem": "PEM\n",
    "certificates/c.key": "<path:secret/data/a/c.key#value#1>",
}


@pytest.fixture(scope="module")
def official(tmp_path_factory: pytest.TempPathFactory) -> Path:
    where = tmp_path_factory.mktemp("official")
    subprocess.run(
        ["helm", "pull", "trino", "--repo", "https://trinodb.github.io/charts",
         "--version", CHART_VERSION, "--untar", "-d", str(where)],
        check=True, capture_output=True,
    )  # fmt: skip
    return where / "trino"


def _chart(tmp_path: Path, files: dict[str, str]) -> Path:
    chart = tmp_path / "chart"
    shutil.copytree(PACKAGE / "chart", chart)
    for path, content in files.items():
        (chart / "config" / path).parent.mkdir(parents=True, exist_ok=True)
        (chart / "config" / path).write_text(content)
    return chart


def _helm(*arguments: str) -> str:
    done = subprocess.run(["helm", "template", *arguments], capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(done.stderr)
    return done.stdout


def values(tmp_path: Path, files: dict[str, str] = CONFIGURATION, *settings: str) -> dict[str, Any]:
    rendered = _helm("trino-a", str(_chart(tmp_path, files)), "--set", "mode=values", *settings)
    found: dict[str, Any] = yaml.safe_load(rendered)
    return found


def manifests(tmp_path: Path, *settings: str) -> list[dict[str, Any]]:
    chart = _chart(tmp_path, CONFIGURATION)
    rendered = _helm("trino-a", str(chart), "--set", "revision=abc", *settings)
    return [d for d in yaml.safe_load_all(rendered) if d]


def test_the_official_chart_renders_with_the_values(tmp_path: Path, official: Path) -> None:
    generated = tmp_path / "apchi.yaml"
    generated.write_text(
        yaml.safe_dump(values(tmp_path, CONFIGURATION, "--set", "gateway.url=http://gw"))
    )

    documents = [
        d for d in yaml.safe_load_all(_helm("trino-a", str(official), "-f", str(generated))) if d
    ]

    (coordinator,) = [
        d
        for d in documents
        if d["kind"] == "Deployment" and d["metadata"]["name"] == "trino-a-coordinator"
    ]
    pod = coordinator["spec"]["template"]
    assert "checksum/apchi" in pod["metadata"]["annotations"]
    assert coordinator["spec"]["strategy"] == {"type": "Recreate"}
    (container,) = pod["spec"]["containers"]
    assert container["lifecycle"]["preStop"]["exec"]["command"][-1] == "/etc/trino/apchi-drain.sh"
    config = next(
        d["data"]["config.properties"]
        for d in documents
        if d["kind"] == "ConfigMap" and d["metadata"]["name"] == "trino-a-coordinator"
    )
    assert "query.max-run-time=1h" in config
    assert "catalog.management=dynamic" in config
    assert "<path:" not in config
    assert "some.password=${ENV:APCHI_" in config


def test_files_land_where_apchi_tells_catalogs_and_admins_they_are(tmp_path: Path) -> None:
    """A catalog names a certificate, and an Admin's property a Raw File, by these paths."""
    mounts = values(tmp_path, {**CONFIGURATION, "raw/r": "<path:x#value#1>"})["secretMounts"]
    paths = {m["name"]: m["path"] for m in mounts}
    assert paths == {"apchi-certificates": client_certificates.MOUNT, "apchi-raw": raw_files.MOUNT}


def test_a_secret_in_a_server_file_reaches_trino_through_the_environment(tmp_path: Path) -> None:
    """Server files become ConfigMaps, so a secret value must not be in them."""
    (env,) = [d for d in manifests(tmp_path) if d["metadata"].get("name") == "trino-a-apchi-env"]
    assert list(env["stringData"].values()) == ["<path:secret/data/a/server#value#1>"]


def test_a_property_the_platform_sets_fails_the_render(tmp_path: Path) -> None:
    files = {**CONFIGURATION, "server/config.properties": "query.max-memory=1TB\n"}
    with pytest.raises(RuntimeError, match="query.max-memory is set by the platform"):
        values(tmp_path, files)


@pytest.mark.parametrize(
    ("path", "restarts"),
    [
        ("server/config.properties", True),
        ("certificates/c.pem", True),
        ("catalogs/pg.properties", False),
        ("access-control/rules.json", False),
    ],
)
def test_only_what_trino_reads_at_startup_restarts_it(
    tmp_path: Path, path: str, restarts: bool
) -> None:
    """Catalogs are applied by SQL, and the rules are re-read: neither changes the pods."""
    before = values(tmp_path / "a")["coordinator"]["annotations"]
    changed = {**CONFIGURATION, path: CONFIGURATION[path] + "# changed\n"}
    after = values(tmp_path / "b", changed)["coordinator"]["annotations"]
    assert (before != after) is restarts


def test_without_a_gateway_a_restart_is_a_plain_recreate(tmp_path: Path) -> None:
    coordinator = values(tmp_path)["coordinator"]
    assert "lifecycle" not in coordinator
    assert "apchi-drain.sh" not in coordinator["additionalConfigFiles"]
    assert coordinator["deployment"]["strategy"] == {"type": "Recreate"}


def test_the_hooks_run_in_order_with_the_revision(tmp_path: Path) -> None:
    jobs = {d["metadata"]["generateName"]: d for d in manifests(tmp_path) if d["kind"] == "Job"}
    hooks = {
        name.removeprefix("trino-a-apchi-").removesuffix("-"): (
            job["metadata"]["annotations"]["argocd.argoproj.io/hook"],
            job["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"],
        )
        for name, job in jobs.items()
    }
    assert hooks == {
        "lock": ("Sync", "-1"),
        "catalogs": ("PostSync", "0"),
        "verify": ("PostSync", "1"),
        "unlock": ("PostSync", "2"),
        "report": ("SyncFail", "0"),
    }
    script = jobs["trino-a-apchi-lock-"]["spec"]["template"]["spec"]["containers"][0]["command"][2]
    assert "revision='abc'" in script


def test_every_commit_changes_what_argo_cd_compares(tmp_path: Path) -> None:
    (revision,) = [
        d for d in manifests(tmp_path) if d["metadata"].get("name") == "trino-a-apchi-revision"
    ]
    assert revision["data"] == {"revision": "abc"}


def test_every_script_is_valid_bash(tmp_path: Path) -> None:
    for job in (
        d for d in manifests(tmp_path, "--set", "gateway.url=http://gw") if d["kind"] == "Job"
    ):
        script = job["spec"]["template"]["spec"]["containers"][0]["command"][2]
        checked = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
        assert checked.returncode == 0, (job["metadata"]["name"], checked.stderr)
    coordinator = values(tmp_path / "v", CONFIGURATION, "--set", "gateway.url=http://gw")[
        "coordinator"
    ]
    for name in ("apchi-drain.sh", "apchi-rejoin.sh"):
        script = coordinator["additionalConfigFiles"][name]
        checked = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
        assert checked.returncode == 0, (name, checked.stderr)


def test_apchi_refuses_the_properties_delivery_refuses() -> None:
    """Apchi checks early what delivery enforces; the two lists are one list."""
    from app.sections.server import OWNED

    owned = yaml.safe_load((PACKAGE / "chart" / "values.yaml").read_text())["owned"]
    assert set(owned) == OWNED
