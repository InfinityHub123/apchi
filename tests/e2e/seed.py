"""The client's folder as one commit for Forgejo's API, on stdout: the delivery chart with the
official chart in charts/, and values sized for kind -- what the platform's automation does --
and the repository's validation pipeline."""

import base64
import json
import sys
from pathlib import Path

from app import values

folder = Path(sys.argv[1])
doc = values.load((folder / "values.yaml").read_text())
trino = doc["trino"]
trino["server"]["workers"] = 0
trino["coordinator"]["jvm"]["maxHeapSize"] = "1G"
trino["coordinator"]["config"]["query"]["maxMemoryPerNode"] = "400MB"
trino["coordinator"]["config"]["nodeScheduler"] = {"includeCoordinator": True}
trino["coordinator"]["resources"] = {"requests": {"cpu": "100m", "memory": "1Gi"}}
trino["coordinator"]["deployment"]["progressDeadlineSeconds"] = 660
trino["coordinator"]["terminationGracePeriodSeconds"] = 60
trino["worker"]["terminationGracePeriodSeconds"] = 240
doc["apchi"]["gateway"]["url"] = "http://trino-gateway.e2e:8080"
(folder / "values.yaml").write_text(values.dump(doc))

files = [
    {
        "operation": "create",
        "path": f"trino/client-a/{path.relative_to(folder)}",
        "content": base64.b64encode(path.read_bytes()).decode(),
    }
    for path in sorted(folder.rglob("*"))
    if path.is_file()
]
# The pipeline that validates every pull request, as the platform's CI configuration.
files.append(
    {
        "operation": "create",
        "path": ".forgejo/workflows/validate.yaml",
        "content": base64.b64encode(
            (Path(__file__).parent / "validate.yaml").read_bytes()
        ).decode(),
    }
)
json.dump({"branch": "main", "message": "The client's folder", "files": files}, sys.stdout)
