"""The two repositories' first commits, each as one commit for Forgejo's API, written to
`<out>/charts.json` and `<out>/configuration.json` -- what the platform's automation does:

- charts: the delivery chart with the official chart in charts/, one for every client;
- configuration: the values, layered as the Applications list them -- the client's
  parameters, a size profile for kind, and the file Apchi edits -- and the pipeline that
  validates every pull request.
"""

import base64
import json
import sys
from pathlib import Path

chart, out = Path(sys.argv[1]), Path(sys.argv[2])
here = Path(__file__).parent

#: Sized for kind, and the image validation runs: a layer the pipeline reads, as the chart's own
#: values are not.
KIND = """\
trino:
  image:
    tag: "484"
  server:
    workers: 0
  coordinator:
    jvm:
      maxHeapSize: 1G
    config:
      query:
        maxMemoryPerNode: 400MB
      nodeScheduler:
        includeCoordinator: true
    resources:
      requests: {cpu: 100m, memory: 1Gi}
    deployment:
      progressDeadlineSeconds: 660
    terminationGracePeriodSeconds: 60
  worker:
    terminationGracePeriodSeconds: 240
apchi:
  gateway:
    url: http://trino-gateway.e2e:8080
"""


def commit(message: str, files: dict[str, bytes]) -> dict[str, object]:
    return {
        "branch": "main",
        "message": message,
        "files": [
            {"operation": "create", "path": path, "content": base64.b64encode(content).decode()}
            for path, content in sorted(files.items())
        ],
    }


charts = {
    f"trino/chart/{path.relative_to(chart)}": path.read_bytes()
    for path in chart.rglob("*")
    if path.is_file()
}
configuration = {
    "trino/client-a/config.json": json.dumps({"flavor": "kind"}).encode(),
    "trino/resources/kind.yaml": KIND.encode(),
    "trino/client-a/client_values.yaml": b"{}\n",
    ".forgejo/workflows/validate.yaml": (here / "validate.yaml").read_bytes(),
}
(out / "charts.json").write_text(json.dumps(commit("The chart", charts)))
(out / "configuration.json").write_text(json.dumps(commit("Client A", configuration)))
