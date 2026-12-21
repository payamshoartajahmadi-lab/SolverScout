"""Run real native solve and verification workers without a model API."""
from hashlib import sha256
import json
from threading import Event, Thread

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.compute import local_runner
from p_mc_optimizer.agent.report import report_html, snapshot

from test_dynamic_formulation import formulation, register, unpack
from test_engine import checked, setup, start
from test_local_runner import still_running, wait_pids
from test_local_workflow import select_local
from test_python_export_helper import BOOTSTRAP


def job_with_model(tmp_path, model_options, uploads=()):
    engine, client = setup(tmp_path, lambda _: pytest.fail("no model calls for native tool tests"))
    select_local(client)
    refs = [checked(client.post("/agent/artifacts", files={"file": (name, body)}), 201)["artifact_ref"]
            for name, body in uploads]
    job = start(client, "مدل اجرایی را حل و بررسی کن.", upload_refs=refs, search_allowed=False)
    problem = unpack(register(engine, job, formulation(**model_options)))
    return engine, job, problem


def evaluator(code):
    return {"language": "python", "entrypoint": "evaluate", "code": code}


def call_tool(engine, job, tool, args, *, timeout=12, cancelled=lambda: False, invocation=None, **limits):
    call = {"tool": tool, "id": invocation or db.new_id(), "message_id": db.new_id(),
            "arguments": db.dump(args), "timeout": timeout, "ordinal": 2, **limits}
    return engine.executor.run(engine.get(job), call, cancelled, lambda: False)


def solve(engine, job, problem, code, **kwargs):
    return call_tool(engine, job, "run_python", {
        "code": BOOTSTRAP + code, "problem_ref": problem["problem_ref"], "purpose": "solve",
    }, **kwargs)


def verify(engine, job, problem, target, **kwargs):
    return call_tool(engine, job, "verify_solution", {
        "target_ref": target, "problem_ref": problem["problem_ref"],
    }, **kwargs)


def emit(solutions):
    return f'runtime["emit_result"](summary="fixture", structured_candidates={solutions!r})'


def test_bound_snapshot_callback_mixed_verification_and_hard_fe(tmp_path):
    code = """from pathlib import Path
import csv
import os

calls = 0
def evaluate(solution, ctx):
    global calls
    calls += 1
    assert set(ctx) == {"seed", "model", "input_files", "parameters"}
    assert set(ctx["input_files"]) == {"input_1"}
    assert "OPENAI_API_KEY" not in os.environ
    with Path(ctx["input_files"]["input_1"]).open() as stream:
        base = int(next(csv.DictReader(stream))["base"])
    q = solution["quantity"]
    return {"objective_values": {"cost": base * q + ctx["parameters"]["offset"]},
            "checks": {"floor": {"lhs": q, "rhs": 2}},
            "metrics": {"calls_in_process": calls, "worker_pid": os.getpid(), "seed": ctx["seed"],
                        "model": ctx["model"]}}
"""
    engine, job, problem = job_with_model(tmp_path, {
        "evaluator": evaluator(code), "data_refs": ["input_1"], "parameters": {"offset": 2},
        "checks": [{"name": "floor", "kind": "numeric", "relation": "ge", "description_fa": "حد پایین سفارش"}],
    }, [("same.csv", b"base\n3\n"), ("same.csv", b"base\n999\n")])
    excluded = call_tool(engine, job, "run_python", {"code": "raise AssertionError", "purpose": "solve",
                         "problem_ref": problem["problem_ref"], "input_artifact_refs": ["input_2"]})
    assert excluded["error"]["code"] == "PROBLEM_DATA_BINDING_MISMATCH"
    assert excluded["error"]["details"]["allowed_aliases"] == ["input_1"]
    hard_cap = solve(engine, job, problem, "raise AssertionError", fe_remaining=1)
    assert hard_cap["error"]["code"] == "BUDGET_POLICY_INCOMPATIBLE"
    assert hard_cap["usage"]["compute_seconds"] == 0
    solve_code = r"""
sol = {"quantity": 5}
evaluation = runtime["evaluate"](sol)
assert evaluation["metrics"]["calls_in_process"] == 1
runtime["evaluate"](sol)
staged = Path(runtime["input_files"]["input_1"])
staged.chmod(0o600)
staged.write_text("base\n10000\n")
runtime["emit_result"](summary="fixture", structured_candidates=[
    {"solution": sol, "reported_objective_values": [evaluation["objective_values"]["cost"]]},
    {"solution": {"quantity": 6}, "reported_objective_values": [999]},
    {"solution": {"quantity": 1}},
], solver_metadata={"status": "optimal", "parameters": {"pid": evaluation["metrics"]["worker_pid"]}})
"""
    solved = solve(engine, job, problem, solve_code)
    run = unpack(solved)
    assert run["input_files"] == problem["input_bindings"]
    assert run["suggested_seed"] == 1407 and run["evaluator_seed"] == 1405
    environment = engine.get(job)["runtime_environment"]
    assert run["solve_code_sha256"] == sha256((BOOTSTRAP + solve_code).encode()).hexdigest()
    assert run["helper_version"] == environment["helper"]["version"]
    assert run["runtime_fingerprint"] == environment["fingerprint"]
    with engine.repo.connect() as conn:
        stored_run = db.get_ref(conn, job, run["run_ref"], {"run"})
    assert all(stored_run[field] == run[field] for field in ("solve_code_sha256", "helper_version", "runtime_fingerprint"))
    usage = solved["usage"]
    assert usage["evaluation_accounting"] == "partial" and usage["objective_evaluations"] is None
    assert usage["observed_evaluator_calls"] == 2
    assert 0 < usage["solve_seconds"] + usage["evaluator_seconds"] <= usage["compute_seconds"] + 1e-9
    verified = verify(engine, job, problem, run["run_ref"])
    record = unpack(verified)
    assert verified["usage"]["observed_evaluator_calls"] == 3
    assert 0 < verified["usage"]["evaluator_seconds"] <= verified["usage"]["compute_seconds"]
    assert record["problem_sha256"] == problem["problem_sha256"]
    assert record["validation_status"] == "failed" and record["preferred_index"] == 0
    first, wrong_objective, bad_constraint = record["candidates"]
    assert first["validation_status"] == "passed" and first["objective_values"] == [17]
    assert first["metrics"]["seed"] == 1405 and first["metrics"]["calls_in_process"] == 1
    assert first["metrics"]["worker_pid"] != run["solver_metadata"]["parameters"]["pid"]
    assert first["metrics"]["model"]["problem_ref"] == problem["problem_ref"]
    assert first["verification_level"] == "generated_evaluator" and first["feasible"] is True
    assert first["optimality_evidence"] == "generated_program_report"
    assert wrong_objective["validation_status"] == "failed" and wrong_objective["feasible"] is True
    assert wrong_objective["errors"][0]["code"] == "OBJECTIVE_VALUE_MISMATCH"
    assert bad_constraint["validation_status"] == "failed" and bad_constraint["feasible"] is False
    assert bad_constraint["checks"][0]["violation"] == 1
    assert unpack(verify(engine, job, problem, first["candidate_ref"]))["validation_status"] == "passed"
    with engine.repo.connect() as conn:
        job_doc = {**db.get_job(conn, job), "status": "completed", "termination_reason": "final_answer"}
        report = snapshot(conn, job_doc, {}, None)
    method, = report["facts"]["presentation"]["methods"]
    html = report_html(report)
    for field in ("solve_code_sha256", "helper_version", "runtime_fingerprint"):
        assert method[field] == run[field] and str(method[field]) in html


@pytest.mark.parametrize(("body", "code", "field"), [
    ("return {'objective_values': {'cost': float('nan')}, 'checks': {}}",
     "INVALID_EVALUATION_OUTPUT", ["objective_values", "cost"]),
    ("return {'objective_values': {'cost': float('inf')}, 'checks': {}}",
     "INVALID_EVALUATION_OUTPUT", ["objective_values", "cost"]),
    ("return {'objective_values': {}, 'checks': {}}", "INVALID_EVALUATION_OUTPUT", ["objective_values"]),
    ("return {'objective_values': {'cost': 1}, 'checks': {}}", "MISSING_REQUIRED_CHECK", ["checks", "valid"]),
    ("return {'objective_values': {'cost': 1}, 'checks': {'valid': {'satisfied': 'true'}}}",
     "INVALID_EVALUATION_OUTPUT", ["checks", "valid", "satisfied"]),
    ("raise RuntimeError('private message')", "EVALUATOR_EXECUTION_FAILED", None),
])
def test_evaluator_failures_never_verify(tmp_path, body, code, field):
    engine, job, problem = job_with_model(tmp_path, {
        "evaluator": evaluator("def evaluate(solution, ctx):\n    " + body),
        "checks": [{"name": "valid", "kind": "predicate", "description_fa": "کنترل لازم"}],
    })
    run = unpack(solve(engine, job, problem, emit([{"solution": {"quantity": 1}}])))
    checked_result = verify(engine, job, problem, run["run_ref"])
    row, = checked_result["data"]["candidates"]
    assert checked_result["status"] == "failed"
    assert row["validation_status"] == "error" and row["feasible"] is None
    error, = row["errors"]
    assert checked_result["error"]["code"] == error["code"] == code, checked_result
    assert error["details"]["repair_hint"]
    if field is not None:
        assert error["details"]["field_path"] == field
    else:
        assert error["details"]["diagnostic"]["source"] == "evaluator.py"
        assert error["details"]["diagnostic"]["line"] == 2
    assert "private message" not in json.dumps(checked_result)


@pytest.mark.parametrize(("payload", "code", "field"), [
    ({"candidates": [{"solution": {"quantity": "1"}}]}, "INVALID_STRUCTURED_SOLUTION",
     ["candidates", 0, "solution", "quantity"]),
    ({"candidates": [{"solution": {}}]}, "INVALID_STRUCTURED_SOLUTION",
     ["candidates", 0, "solution", "quantity"]),
    ({"proposed_problem": {}}, "EXECUTABLE_MODEL_REPLACEMENT_FORBIDDEN", ["proposed_problem"]),
    ({"verified": True}, "PYTHON_EXPORT_INVALID", ["<key>"]),
])
def test_host_rechecks_direct_result_json(tmp_path, payload, code, field):
    engine, job, problem = job_with_model(tmp_path, {})
    supplied = {"schema_version": "agent.python_result/2", "summary": "fixture",
                "candidates": [{"solution": {"quantity": 1}}], "artifacts": []} | payload
    result = solve(engine, job, problem, f'Path("result.json").write_text({json.dumps(supplied)!r})')
    assert result["status"] == "failed" and result["data"] is None, result
    assert result["error"]["code"] == code
    assert result["error"]["details"]["field_path"] == field
    assert engine.get(job)["active_problem_ref"] == problem["problem_ref"]


def test_registered_checker_blocks_semantic_disagreement_from_actual_data(tmp_path):
    route = {"type": "object", "properties": {"route": {"type": "array", "items": {"type": "integer"},
                                                      "minItems": 2, "maxItems": 20}},
             "required": ["route"], "additionalProperties": False}
    matrix = {"nodes": [0, 1, 2], "depot": 0, "distance_matrix": [[0, 1, 7], [2, 0, 3], [4, 2, 0]]}
    checks = ["route_closed", "visits_once", "known_nodes"]
    code = ("def evaluate(solution, ctx):\n"
            + "    return {'objective_values': {'distance': 99}, 'checks': "
            + repr({name: {"satisfied": True} for name in checks}) + "}\n")
    engine, job, problem = job_with_model(tmp_path, {
        "objectives": [{"name": "distance", "label_fa": "فاصله", "sense": "minimize"}],
        "solution_schema": route, "evaluator": evaluator(code),
        "checks": [{"name": name, "kind": "predicate", "description_fa": name} for name in checks],
        "data_refs": ["input_1"], "verification": {"checker_id": "routing.tsp_cycle.v1", "input_alias": "input_1"},
    }, [("network.json", json.dumps(matrix).encode())])
    run = unpack(solve(engine, job, problem, emit([
        {"solution": {"route": [0, 1, 2, 0]}, "reported_objective_values": [99]},
        {"solution": {"route": [0, 1, 50, 0]}},
    ])))
    result = verify(engine, job, problem, run["run_ref"])
    data = unpack(result)
    assert result["usage"]["checker_seconds"] > 0
    assert data["checker_binding"]["version"] == 1
    first, invalid = data["candidates"]
    assert first["validation_status"] == "failed" and first["feasible"] is True
    assert first["objective_values"] == [8] and first["verification_level"] == "registered_checker"
    assert "EVALUATOR_CHECKER_DISAGREEMENT" in {error["code"] for error in first["errors"]}
    assert invalid["validation_status"] == "failed" and invalid["feasible"] is False
    assert invalid["objective_values"] == [] and invalid["verification_level"] == "registered_checker"


@pytest.mark.parametrize("stop", ["timed_out", "cancelled"])
def test_verification_stops_owned_worker_and_skips_remaining_candidates(tmp_path, stop):
    code = """import subprocess, sys, os
import json
from pathlib import Path
from time import sleep

def evaluate(solution, ctx):
    if solution["quantity"] == 2:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        pending = Path("child-pids.pending")
        pending.write_text(json.dumps([os.getpid(), child.pid]))
        pending.replace("child-pids.json")
        while True:
            sleep(0.05)
    return {"objective_values": {"cost": solution["quantity"]}, "checks": {}}
"""
    engine, job, problem = job_with_model(tmp_path, {"evaluator": evaluator(code)})
    run = unpack(solve(engine, job, problem, emit([{"solution": {"quantity": value}} for value in (1, 2, 3)])))
    identity = db.new_id()
    internal = local_runner.verification_invocation(identity, 1, "evaluator")
    path = local_runner._location(engine.repo.data_dir, job, internal)
    cancel = Event()
    captured = {}
    thread = Thread(target=lambda: captured.update(verify(engine, job, problem, run["run_ref"],
                    timeout=3.5 if stop == "timed_out" else 12, cancelled=cancel.is_set, invocation=identity)),
                    daemon=True)
    thread.start()
    try:
        pids = wait_pids(path / "work/child-pids.json")
        assert all(still_running(pid) for pid in pids)
        if stop == "cancelled":
            cancel.set()
        thread.join(10)
        assert not thread.is_alive()
        assert captured["status"] == stop, captured
        assert not any(still_running(pid) for pid in pids)
        rows = captured["data"]["candidates"]
        assert [row["validation_status"] for row in rows] == ["passed", "unavailable", "unavailable"]
        assert rows[2]["reason"] == "not_checked"
        assert captured["data"]["validation_status"] == "unavailable"
        assert local_runner.reconcile_verification(job_id=job, invocation_id=identity, data_dir=engine.repo.data_dir)
    finally:
        cancel.set()
        thread.join(10)
