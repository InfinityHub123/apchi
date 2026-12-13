"""The delivery folder: what Apchi writes into `values.yaml`, rendered as Argo CD's official
avp-helm plugin renders it (`helm template <app> .`), against the official chart 1.45.0."""

import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
import yaml

from app import values
from app.sections import client_certificates

CHART = Path(__file__).resolve().parents[2] / "delivery" / "chart"
CHART_VERSION = "1.45.0"

FILES = {
    "catalogs/pg.properties": (
        "connector.name=postgresql\nconnection-password=<path:secret/data/a/pg#value#3>\n"
    ),
    "access-control/rules.json": '{"catalogs": []}\n',
    "certificates/c.pem": "PEM\n",
    "certificates/c.key": "<path:secret/data/a/c.key#value#1>",
}


@pytest.fixture(scope="module")
def official(tmp_path_factory: pytest.TempPathFactory) -> Path:
    where = tmp_path_factory.mktemp("official")
    subprocess.run(
        ["helm", "pull", "trino", "--repo", "https://trinodb.github.io/charts",
         "--version", CHART_VERSION, "-d", str(where)],
        check=True, capture_output=True,
    )  # fmt: skip
    (tgz,) = where.glob("*.tgz")
    return tgz


def folder(tmp_path: Path, official: Path, files: dict[str, str], change: str = "c0ffee") -> Path:
    """A client's folder after Apchi wrote `files` into its values."""
    chart = tmp_path / "chart"
    shutil.copytree(CHART, chart)
    (chart / "charts").mkdir(exist_ok=True)
    shutil.copy(official, chart / "charts")
    doc = values.load((chart / "values.yaml").read_text())
    by_admin(doc)
    values.apply(doc, files)
    values.stamp(doc, change)
    (chart / "values.yaml").write_text(values.dump(doc))
    return chart


def by_admin(doc: Any) -> None:
    """What an Admin writes in Git: a server property, a secret one, and a Raw File."""
    doc["trino"]["additionalConfigProperties"].append("query.max-run-time=1h")
    doc["trino"]["server"]["coordinatorExtraConfig"] += "some.password=${ENV:PASSWORD}\n"
    doc["trino"]["apchi"] = {
        "env": {"PASSWORD": "<path:secret/data/a/server#value#1>"},
        "rawFiles": {"rules.json": "{}"},
    }


def render(chart: Path) -> list[dict[str, Any]]:
    done = subprocess.run(
        ["helm", "template", "trino-a", str(chart)], capture_output=True, text=True
    )
    if done.returncode:
        raise RuntimeError(done.stderr)
    return [d for d in yaml.safe_load_all(done.stdout) if d]


def named(documents: list[dict[str, Any]], kind: str, name: str) -> dict[str, Any]:
    (found,) = [d for d in documents if d["kind"] == kind and d["metadata"].get("name") == name]
    return found


def coordinator(documents: list[dict[str, Any]]) -> dict[str, Any]:
    return named(documents, "Deployment", "trino-a-trino-coordinator")


def test_the_official_chart_renders_what_apchi_wrote(tmp_path: Path, official: Path) -> None:
    documents = render(folder(tmp_path, official, FILES))

    config = named(documents, "ConfigMap", "trino-a-trino-coordinator")["data"]["config.properties"]
    assert "query.max-run-time=1h" in config
    # The platform's lines, which Apchi kept.
    assert "catalog.management=dynamic" in config
    assert "catalog.store=file" in config
    # A server file is a ConfigMap, so a secret reaches Trino through the environment.
    assert "some.password=${ENV:PASSWORD}" in config
    env = named(documents, "Secret", "trino-a-apchi-env")["stringData"]
    assert env == {"PASSWORD": "<path:secret/data/a/server#value#1>"}
    raw = named(documents, "Secret", "trino-a-apchi-raw")["stringData"]
    assert raw == {"rules.json": "{}"}
    catalogs = named(documents, "Secret", "trino-a-apchi-catalogs")["stringData"]
    assert "connection-password=<path:secret/data/a/pg#value#3>" in catalogs["pg.properties"]

    pod = coordinator(documents)["spec"]["template"]
    assert "checksum/apchi" in pod["metadata"]["annotations"]
    assert coordinator(documents)["spec"]["strategy"] == {"type": "Recreate"}
    (container,) = pod["spec"]["containers"]
    preStop = container["lifecycle"]["preStop"]["exec"]["command"]
    assert preStop[-1] == "/etc/apchi/scripts/drain.sh"


def test_files_land_where_catalogs_and_admins_name_them(tmp_path: Path, official: Path) -> None:
    pod = coordinator(render(folder(tmp_path, official, FILES)))["spec"]["template"]
    (container,) = pod["spec"]["containers"]
    mounts = {m["name"]: m["mountPath"] for m in container["volumeMounts"]}
    assert mounts["apchi-certificates"] == client_certificates.MOUNT
    assert mounts["apchi-raw"] == "/etc/trino/raw"


@pytest.mark.parametrize(
    ("path", "restarts"),
    [
        ("certificates/c.pem", True),
        ("catalogs/pg.properties", False),
        ("access-control/rules.json", False),
    ],
)
def test_only_what_trino_reads_at_startup_restarts_it(
    tmp_path: Path, official: Path, path: str, restarts: bool
) -> None:
    """Catalogs are applied by SQL, and the rules re-read: neither changes the pods."""

    def annotations(where: Path, files: dict[str, str]) -> Any:
        pod = coordinator(render(folder(where, official, files)))["spec"]["template"]
        return pod["metadata"]["annotations"]

    before = annotations(tmp_path / "a", FILES)
    after = annotations(tmp_path / "b", {**FILES, path: FILES[path] + "# changed\n"})
    assert (before != after) is restarts


def _restarts(documents: list[dict[str, Any]]) -> list[Any]:
    """What a change to restarts the coordinator and the workers."""
    return [
        named(documents, "Deployment", f"trino-a-trino-{role}")["spec"]["template"]["metadata"][
            "annotations"
        ]
        for role in ("coordinator", "worker")
    ]


@pytest.mark.parametrize(
    "edit",
    [
        lambda doc: doc["trino"]["apchi"]["rawFiles"].update({"rules.json": "[]"}),
        lambda doc: doc["trino"]["apchi"]["env"].update(
            {"PASSWORD": "<path:secret/data/a/server#value#2>"}
        ),
        lambda doc: doc["trino"]["additionalConfigProperties"].append("query.max-run-time=2h"),
    ],
    ids=["a Raw File", "a secret property's version", "a server property"],
)
def test_an_admins_edit_in_git_restarts_trino(
    tmp_path: Path, official: Path, edit: Callable[[Any], None]
) -> None:
    """The chart restarts it from what it renders: nothing of Apchi's runs for an edit by hand."""
    chart = folder(tmp_path, official, FILES)
    before = _restarts(render(chart))
    doc = values.load((chart / "values.yaml").read_text())
    edit(doc)
    (chart / "values.yaml").write_text(values.dump(doc))
    after = _restarts(render(chart))
    assert all(b != a for b, a in zip(before, after, strict=True))


def test_every_change_changes_what_argo_cd_compares(tmp_path: Path, official: Path) -> None:
    """So every cluster syncs every change and reports which one it took."""
    documents = render(folder(tmp_path, official, FILES, change="abc123"))
    assert named(documents, "ConfigMap", "trino-a-apchi-change")["data"] == {"change": "abc123"}


def test_the_hooks_run_in_order_and_report_the_change(tmp_path: Path, official: Path) -> None:
    jobs = {
        d["metadata"]["generateName"]: d
        for d in render(folder(tmp_path, official, FILES))
        if d["kind"] == "Job"
    }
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
    lock = jobs["trino-a-apchi-lock-"]["spec"]["template"]
    script = lock["spec"]["containers"][0]["command"][2]
    assert "change='c0ffee'" in script
    assert lock["metadata"]["labels"]["apchi/change"] == "c0ffee"
    # The Gateway runs in another namespace, so the cluster is registered by its full name.
    assert 'trino="http://trino-a-trino.${POD_NAMESPACE}.svc:8080"' in script


def test_every_script_is_valid_bash(tmp_path: Path, official: Path) -> None:
    documents = render(folder(tmp_path, official, FILES))
    scripts = [
        d["spec"]["template"]["spec"]["containers"][0]["command"][2]
        for d in documents
        if d["kind"] == "Job"
    ]
    scripts += list(named(documents, "ConfigMap", "trino-a-apchi-scripts")["data"].values())
    for script in scripts:
        checked = subprocess.run(["bash", "-n"], input=script, text=True, capture_output=True)
        assert checked.returncode == 0, (script[:80], checked.stderr)
