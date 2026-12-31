"""Compare FastAPI schemas without a server, credentials, workers or HTTP requests."""
import csv
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from p_mc_optimizer.api import create_app
import p_mc_optimizer


def describe():
    assert Path(p_mc_optimizer.__file__).resolve().parent == Path.cwd() / "src/p_mc_optimizer"
    with TemporaryDirectory() as store:
        schema = create_app(Path(store), "offline-fixture", agent_autostart=False).openapi()
        return json.dumps(schema, sort_keys=True, separators=(",", ":"))


def inspect(tree):
    deps = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if Path(p).name == "site-packages"]
    env = {k: v for k, v in os.environ.items() if k in ("PATH", "LANG", "SYSTEMROOT", "HOME")}
    env.update(PYTHONPATH=os.pathsep.join([str(tree / "src"), str(tree), *deps]), PYTHONNOUSERSITE="1")
    raw = subprocess.check_output([sys.executable, "-B", str(Path(__file__).resolve()), "schema"],
                                  cwd=tree, env=env).strip()
    rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tree, text=True).strip()
    return rev, raw


def main(out):
    a3, old = inspect(Path(os.environ["A3_TREE"]).resolve())
    a4, new = inspect(Path.cwd())
    if a3 == a4 or old != new:
        raise RuntimeError("Expected two distinct checkouts with identical OpenAPI contracts.")
    routes = json.loads(new)["paths"]
    rows = []
    for path, methods in sorted(routes.items()):
        first = path.split("/")[1]
        family = {"jobs": "legacy", "artifacts": "legacy", "agent": "agent", "internal": "internal"}.get(
            first, "support")
        for method, operation in sorted(methods.items()):
            rows.append((family, method.upper(), path, operation["operationId"], "unchanged"))
    with (out / "api.csv").open("w", encoding="utf-8", newline="") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("family", "method", "path", "operation_id", "contract"))
        writer.writerows(rows)
    counts = {family: sum(row[0] == family for row in rows)
              for family in ("legacy", "agent", "internal", "support")}
    summary = {"A3": a3, "A4": a4, "paths": len(routes), "methods": len(rows), "groups": counts,
               "same_canonical_openapi": True, "sha256": sha256(new).hexdigest(), "http_calls": 0}
    (out / "api.json").write_text(json.dumps(summary, indent=2) + "\n")
    print(summary)


if __name__ == "__main__":
    if sys.argv[1:] == ["schema"]:
        print(describe())
    else:
        main(Path(sys.argv[1]))
