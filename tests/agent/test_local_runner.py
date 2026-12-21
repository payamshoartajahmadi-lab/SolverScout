"""Actual local-process contract tests with dedicated temporary data directories."""
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread
from time import monotonic, sleep
from uuid import uuid4

import psutil
import pytest

from p_mc_optimizer.agent.compute import local_runner as local


def arguments(tmp_path, **overrides):
    return {"code": "", "artifacts": {}, "problem": None, "seed": 1405, "timeout": 12,
            "cancelled": lambda: False, "job_id": str(uuid4()), "invocation_id": str(uuid4()),
            "data_dir": tmp_path, **overrides}


def location(args):
    return local._location(args["data_dir"], args["job_id"], args["invocation_id"])


def test_native_paths_allowlisted_environment_and_actual_export(tmp_path, monkeypatch):
    artifact = tmp_path / "source data.csv"
    artifact.write_text("x,value\n0,2\n", encoding="utf-8")
    secret = "local-runner-test-key-do-not-forward"
    for name in ("OPENAI_API_KEY", "TAVILY_API_KEY", "X_PMC_INTERNAL_TOKEN", "PYTHONPATH", "HTTP_PROXY"):
        monkeypatch.setenv(name, secret)
    request = arguments(tmp_path, artifacts={"input-ref": artifact}, code='''
import json
import os
from pathlib import Path
import sys

inputs = Path(os.environ["SOLVERSCOUT_INPUTS"])
work = Path(os.environ["SOLVERSCOUT_WORK"])
assert Path.cwd() == work
assert Path(os.environ["SOLVERSCOUT_CONTEXT"]) == inputs / "context.json"
assert not {"OPENAI_API_KEY", "TAVILY_API_KEY", "X_PMC_INTERNAL_TOKEN", "PYTHONPATH", "HTTP_PROXY"} & os.environ.keys()
assert sys.flags.isolated and sys.flags.dont_write_bytecode
assert Path(os.environ["HOME"]).is_relative_to(work.parent)
context = json.loads((inputs / "context.json").read_text(encoding="utf-8"))
data = Path(context["artifacts"]["input-ref"])
assert data.is_relative_to(inputs / "artifacts")
assert context["seed"] == 1405
assert context["problem"] is None
Path("output.txt").write_text(data.read_text(encoding="utf-8").splitlines()[1], encoding="utf-8")
Path("result.json").write_text(json.dumps({
    "summary": "trusted local result", "proposed_problem": None,
    "candidates": [{"values":{"x":0.0},"reported_objective_values":[2.0]}],
    "artifacts": [{"path":"output.txt","media_type":"text/plain","title":"row"}], "claims":{},
}), encoding="utf-8")
print("stdout " + "x" * 300000)
print("stderr " + "x" * 300000, file=sys.stderr)
''')
    runtime = local.health(tmp_path)
    assert runtime["available"] and runtime["backend"] == "local_process" and not runtime["sandbox"]
    out = local.execute(**request, runtime_binding=runtime["runtime_binding"])
    assert out["status"] == "partial", out
    assert out["error"]["code"] == "PYTHON_PARTIAL"
    assert out["returncode"] == 0
    assert out["stdout"].startswith("stdout ") and out["stderr"].startswith("stderr ")
    assert out["stdout_truncated"] and len(out["stdout"]) == local.MAX_LOG
    assert out["stderr_truncated"] and len(out["stderr"]) == local.MAX_LOG
    assert out["result"]["candidates"][0]["reported_objective_values"] == [2.0]
    assert out["artifacts"][0]["content"] == b"0,2"
    assert out["evaluation_accounting"] == "unmetered" and out["objective_evaluations"] is None
    assert secret not in repr(out)
    assert not (location(request) / "work").exists()
    assert not (location(request) / "inputs").exists()


CHILDREN = '''
import json
import os
from pathlib import Path
import subprocess
import sys
import time

child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
pending = Path("child-pids.pending")
pending.write_text(json.dumps([os.getpid(), child.pid]))
pending.replace("child-pids.json")
while True:
    time.sleep(0.05)
'''


def wait_pids(path, seconds=8):
    deadline = monotonic() + seconds
    while monotonic() < deadline:
        try:
            return json.loads(path.read_text())
        except FileNotFoundError:
            sleep(0.02)
    pytest.fail("The launched script did not expose actual child PIDs")


def still_running(pid):
    try:
        return psutil.Process(pid).status() != psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return False


@pytest.mark.parametrize("stop", ["timed_out", "cancelled"])
def test_stops_actual_owned_tree_without_touching_unrelated_process(tmp_path, stop):
    observed = {}
    request = arguments(tmp_path, code=CHILDREN, timeout=2.5 if stop == "timed_out" else 12,
                        cancelled=lambda: stop == "cancelled" and bool(observed.get("pids")))
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    result = {}
    thread = Thread(target=lambda: result.update(local.execute(**request)), daemon=True)
    thread.start()
    try:
        pids = wait_pids(location(request) / "work/child-pids.json")
        assert all(still_running(pid) for pid in pids)
        observed["pids"] = pids
        thread.join(timeout=12)
        assert not thread.is_alive()
        assert result["status"] == stop, result
        assert result["evaluation_accounting"] == "unmetered"
        assert not any(still_running(pid) for pid in pids)
        assert unrelated.poll() is None
        assert local.reconcile(job_id=request["job_id"], invocation_id=request["invocation_id"],
                               data_dir=tmp_path)["status"] == "reconciled"
    finally:
        unrelated.kill()
        unrelated.wait(timeout=3)


def test_process_owner_death_is_reconciled_without_running_script_again(tmp_path):
    request = arguments(tmp_path, code=CHILDREN)
    portable = {k: str(v) if isinstance(v, Path) else v for k, v in request.items() if k != "cancelled"}
    program = ("from p_mc_optimizer.agent.compute import local_runner\n"
               f"local_runner.execute(**{portable!r}, cancelled=lambda:False)\n")
    root = Path(local.__file__).resolve().parents[3]
    env = dict(os.environ, PYTHONPATH=str(root))
    owner = subprocess.Popen([sys.executable, "-c", program], env=env)
    try:
        pids = wait_pids(location(request) / "work/child-pids.json")
        assert all(still_running(pid) for pid in pids)
        owner.kill()
        owner.wait(timeout=3)
        check = {"job_id": request["job_id"], "invocation_id": request["invocation_id"], "data_dir": tmp_path}
        result = local.reconcile(**check, runtime_binding=local.health(tmp_path)["runtime_binding"])
        assert result["status"] == "reconciled", result
        assert not any(still_running(pid) for pid in pids)
        assert local.execute(**request)["error"]["details"]["reason_code"] == "LOCAL_INVOCATION_EXISTS"
        # A mismatched host/data binding can never resolve the ownership record.
        assert local.reconcile(**check, runtime_binding="different")["status"] == "outcome_unknown"
    finally:
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=3)


@pytest.mark.skipif(os.name == "nt", reason="symbolic link fixtures require Windows link privileges")
def test_rejects_artifact_links_and_redirected_export_root(tmp_path):
    external = tmp_path / "external"
    external.mkdir()
    (external / "text.txt").write_text("outside files are not included")
    (external / "result.json").write_text("{}")
    request = arguments(tmp_path, code=f'''
import json
from pathlib import Path
Path("linked.txt").symlink_to({str(external / "text.txt")!r})
Path("result.json").write_text(json.dumps({{
    "summary":"unrelated file link", "proposed_problem":None, "candidates":[], "claims":{{}},
    "artifacts":[{{"path":"linked.txt","title":"invalid","media_type":"text/plain"}}],
}}))
''')
    output = local.execute(**request)
    assert output["status"] == "partial", output
    assert output["artifacts"] == []
    assert output["export_errors"] == ["ARTIFACT_REJECTED"]
    redirected = tmp_path / "redirect"
    redirected.symlink_to(external, target_is_directory=True)
    assert local._result_files(redirected) == (None, [], ["INVALID_RESULT_FILE"])
