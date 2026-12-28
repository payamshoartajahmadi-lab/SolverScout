"""Tests for run_python packaging, policy, protocol, and real Docker when prepared."""
import base64
import csv
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event, Thread
from time import monotonic, sleep
from uuid import uuid4

import pytest

from p_mc_optimizer.agent.compute import docker_runner as runner


def _arguments(**changes):
    return {
        "code": "raise AssertionError('never invoke on the host')", "artifacts": {},
        "problem": None, "seed": 1405, "timeout": 10, "cancelled": lambda: False,
        "job_id": uuid4().hex, "invocation_id": uuid4().hex, **changes,
    }


def test_no_host_fallback(monkeypatch):
    monkeypatch.setattr(runner.shutil, "which", lambda name: None)
    monkeypatch.setattr(runner, "_command", lambda *args, **kw: pytest.fail("unexpected process launch"))
    status = runner.health()
    assert not status["available"]
    assert status["reason_code"] == "DOCKER_CLI_UNAVAILABLE"
    result = runner.execute(**_arguments())
    assert result["status"] == "rejected"
    assert result["error"]["code"] == "COMPUTE_RUNTIME_UNAVAILABLE"
    assert result["result"] is None
    assert result["objective_evaluations"] is None


def test_isolation_flags_and_private_input_mount(tmp_path, monkeypatch):
    path = tmp_path / "data path, with a comma"
    path.mkdir()
    name, labels = runner._ownership("job1", "tool1")
    image_id = "sha256:" + "a" * 64
    args = runner._create_args(name, labels, path, image_id)
    mount = next(csv.reader([args[args.index("--mount") + 1]]))
    assert mount == ["type=bind", f"source={path.resolve()}", "target=/inputs", "readonly"]
    assert args.count("--mount") == 1
    assert args[args.index("--user") + 1] == "10001:10001"
    assert args[args.index("--network") + 1] == "none"
    assert args[args.index("--cap-drop") + 1] == "ALL"
    assert args[args.index("--security-opt") + 1] == "no-new-privileges=true"
    assert args[args.index("--memory") + 1] == args[args.index("--memory-swap") + 1] == "2g"
    assert args[args.index("--cpus") + 1] == "2"
    assert args[args.index("--pids-limit") + 1] == "128"
    assert args.count("--tmpfs") == 2
    assert any(item.startswith("/work:") and "size=256m" in item for item in args)
    assert any(item.startswith("/tmp:") and "size=64m" in item for item in args)
    assert "--read-only" in args and "--pull=never" in args and image_id in args
    assert not {"--publish", "--privileged", "--volume", "--env"} & set(args)
    monkeypatch.setenv("A_TEST_PROVIDER_SECRET", "private")
    monkeypatch.setenv("HTTPS_PROXY", "https://private.invalid")
    monkeypatch.setenv("DOCKER_HOST", "ssh://not-local.invalid")
    env = runner._docker_env()
    assert not {"A_TEST_PROVIDER_SECRET", "DOCKER_HOST", "HTTPS_PROXY"} & set(env)
    with pytest.raises(runner.RuntimeUnavailable, match="LOCAL_DOCKER_REQUIRED"):
        monkeypatch.setattr(runner.shutil, "which", lambda name: "docker")
        monkeypatch.delenv("DOCKER_CONTEXT", raising=False)
        runner._driver(monotonic() + 10)


def _export(**changes):
    return {
        "protocol": "agent.python_export/1", "returncode": 0,
        "result": {"summary": "container smoke", "proposed_problem": None,
                   "candidates": [{"values": {"A": 3, "B": 2}}], "claims": {"feasible": True}},
        "artifacts": [{"path": "output/result.txt", "media_type": "text/plain",
                       "title": "result", "content_b64": base64.b64encode(b"safe static output").decode()}],
        "errors": [], "stdout_b64": "", "stderr_b64": "", "stdout_truncated": False,
        "stderr_truncated": False, **changes,
    }


def test_validate_and_bound_untrusted_export():
    decoded = runner._decode_export(json.dumps(_export()).encode())
    assert decoded["result"]["candidates"][0]["values"] == {"A": 3, "B": 2}
    assert decoded["artifacts"][0]["content"] == b"safe static output"
    for artifact in [{"path": "evil.html", "media_type": "text/html"},
                     {"path": "../result.txt", "media_type": "text/plain"}]:
        test = _export()
        test["artifacts"][0].update(artifact)
        with pytest.raises(ValueError):
            runner._decode_export(json.dumps(test).encode())
    test = _export(stdout_b64=base64.b64encode(b" " * (runner.MAX_LOG + 1)).decode())
    with pytest.raises(ValueError):
        runner._decode_export(json.dumps(test).encode())


@pytest.mark.skipif(not hasattr(os, "O_NOFOLLOW"), reason="POSIX read_member exercised by real Linux container")
def test_supervisor_reads_only_bounded_regular_files(tmp_path):
    spec = importlib.util.spec_from_file_location("agent_supervisor", runner.RUNTIME / "supervisor.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    (tmp_path / "valid.txt").write_text("abc")
    (tmp_path / "outside.txt").symlink_to(tmp_path / "valid.txt")
    os.mkfifo(tmp_path / "pipe.txt")
    descriptor = os.open(tmp_path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        assert module.read_member(descriptor, "valid.txt", 3) == b"abc"
        for path, cap in [("../valid.txt", 3), ("valid.txt", 2), ("pipe.txt", 100), ("outside.txt", 100)]:
            with pytest.raises((OSError, ValueError)):
                module.read_member(descriptor, path, cap)
    finally:
        os.close(descriptor)


def test_reconciliation_requires_original_daemon():
    result = runner.reconcile(job_id="old-job", invocation_id="old-run")
    assert result["status"] == "outcome_unknown"
    assert result["error"]["details"]["reason_code"] == "DOCKER_BINDING_MISSING"


@pytest.fixture(scope="module")
def prepared_docker():
    report = runner.health()
    if not report["available"]:
        pytest.skip(f"BLOCKED: real Docker runtime unavailable ({report['reason_code']})")
    return report


def test_real_docker_smoke_and_egress_policy(prepared_docker):
    # Exercises native imports and blocked egress within the actual computation container.
    code = '''
import importlib.metadata
import json
import os
from pathlib import Path
import socket
import sys

dependencies = ["numpy","scipy","mealpy","pandas","sympy","pymoo","ortools","matplotlib","openpyxl"]
import numpy, scipy, mealpy, pandas, sympy, pymoo, ortools, matplotlib, openpyxl
assert sys.version_info[:2] == (3, 12)
assert os.getuid() == os.getgid() == 10001
assert not Path("/var/run/docker.sock").exists()
assert Path("/tmp").is_dir() and Path("/work").is_dir()
mountinfo = Path("/proc/self/mountinfo").read_text()
assert any(" /inputs ro," in line for line in mountinfo.splitlines())
assert any(" / ro," in line for line in mountinfo.splitlines())
assert "NoNewPrivs:\\t1" in Path("/proc/self/status").read_text()
assert "Seccomp:\\t2" in Path("/proc/self/status").read_text()
assert "CapEff:\\t0000000000000000" in Path("/proc/self/status").read_text()
try:
    socket.create_connection(("198.51.100.1", 80), timeout=0.25)
except OSError:
    pass
else:
    raise RuntimeError("network available")
Path("/work/checks.json").write_text(json.dumps(
    dict(uid=os.getuid(), gid=os.getgid(), packages={name: importlib.metadata.version(name) for name in dependencies},
         network_connection=False, mountinfo=mountinfo)))
Path("/work/result.json").write_text(json.dumps({
    "summary":"checked runtime", "proposed_problem":None, "candidates":[],
    "artifacts":[{"path":"checks.json","media_type":"application/json","title":"runtime checks"}],
    "claims":{"optimality":"unknown"}}))
print("z" * 300000)
'''
    result = runner.execute(**_arguments(code=code, timeout=60, runtime_binding=prepared_docker["runtime_binding"]))
    assert result["status"] == "partial", result["error"]
    assert result["stdout_truncated"] and len(result["stdout"]) == runner.MAX_LOG
    checks = json.loads(result["artifacts"][0]["content"])
    assert checks["packages"] == prepared_docker["libraries"]
    assert result["objective_evaluations"] is None
    assert result["evaluation_accounting"] == "unmetered"


@pytest.mark.parametrize("stop", ["timed_out", "cancelled"])
def test_real_docker_stops_entire_container(prepared_docker, tmp_path, stop):
    flag = Event()
    args = _arguments(
        code="import subprocess,sys,time\n"
             "subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])\n"
             "while True: time.sleep(0.1)\n",
        timeout=12 if stop == "timed_out" else 30, cancelled=flag.is_set,
        runtime_binding=prepared_docker["runtime_binding"],
    )
    config = tmp_path / "docker"
    config.mkdir()
    driver = runner._driver(monotonic() + 5)
    name, labels = runner._ownership(args["job_id"], args["invocation_id"])
    unrelated = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(40)"])
    result = {}
    thread = Thread(target=lambda: result.update(runner.execute(**args)), daemon=True)
    thread.start()
    try:
        launch_deadline = monotonic() + 10
        while monotonic() < launch_deadline and thread.is_alive():
            top = runner._command(driver.args(config, "container", "top", name), 0.5)
            if (not top.stop and top.returncode == 0 and b"/inputs/main.py" in top.stdout
                    and b"time.sleep(60)" in top.stdout):
                break
            sleep(0.05)
        else:
            pytest.fail("container Python and its child not observed running")
        if stop == "cancelled":
            flag.set()
        thread.join(15)
        assert result.get("status") == stop, result.get("error")
        assert runner._inspect_owned(driver, config, name, labels, monotonic() + 3) is None
        assert unrelated.poll() is None
    finally:
        flag.set()
        unrelated.terminate()
        unrelated.wait(timeout=3)
        thread.join(5)
