"""Explicit M18 acceptance. Run this file directly with pytest, outside the regression suite."""

import json
import math
import os
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import pytest

from p_mc_optimizer.catalog.adapter import resolve_configuration
from p_mc_optimizer.domain.models import NUMERIC_ATOL, NUMERIC_RTOL
from p_mc_optimizer.workflow.worker import run_claimed

from test_engine import checked, reply, result_of, setup, start, tool


DE = "mealpy:evolutionary_based.DE:OriginalDE"
EXPRESSION = "(x1-1.4)**2 + 3*(x2+2.2)**2"
VARIABLES = [{"name": name, "type": "real", "lower": -5.0, "upper": 5.0} for name in ("x1", "x2")]
LIMIT = 1002


def _capture_constructor(tmp_path, monkeypatch):
    """Watch the actual constructor inputs in spawned workers, without editing product files."""
    site = tmp_path / "spy"
    site.mkdir()
    trace = tmp_path / "constructor.jsonl"
    (site / "sitecustomize.py").write_text('''
from functools import wraps
import json
import os
from mealpy.evolutionary_based.DE import OriginalDE
original = OriginalDE.__init__

@wraps(original)
def capture(self, *args, **kwargs):
    original(self, *args, **kwargs)
    row = json.dumps({"pid": os.getpid(), "args": args, "parameters": kwargs}, allow_nan=False)
    descriptor = os.open(os.environ["SOLVERSCOUT_P1_CONSTRUCTOR_TRACE"],
                         os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    try:
        os.write(descriptor, (row + "\\n").encode())
    finally:
        os.close(descriptor)

OriginalDE.__init__ = capture
''', encoding="utf-8")
    monkeypatch.setenv("SOLVERSCOUT_P1_CONSTRUCTOR_TRACE", str(trace))
    monkeypatch.setenv("PYTHONPATH", os.pathsep.join(filter(None, (str(site), os.environ.get("PYTHONPATH")))))
    return trace


def _observed(trace):
    if not trace.is_file():
        return []
    return [json.loads(line) for line in trace.read_text().splitlines()]


def _independent_value(vec, actual):
    x1, x2 = vec
    assert all(math.isfinite(value) and -5 <= value <= 5 for value in vec)
    expected = (x1 - 1.4) ** 2 + 3 * (x2 + 2.2) ** 2
    assert math.isfinite(actual)
    assert math.isclose(actual, expected, abs_tol=NUMERIC_ATOL, rel_tol=NUMERIC_RTOL)
    return {"point": vec, "objective": actual, "independent": expected, "distance_from_theory": math.hypot(x1-1.4, x2+2.2)}


def _post(client, path, json=None):
    response = client.post(path, json=json, headers={"Idempotency-Key": str(uuid4())})
    response.raise_for_status()
    return response.json()


def _qualify(client, configs):
    run = _post(client, "/catalog/qualifications", {
        "config_ids": [config.config_id for config in configs], "scope": "base", "max_seconds": 120,
    })
    assert run["max_evaluations"] == 6000
    deadline = monotonic() + 125
    while run["status"] == "running" and monotonic() < deadline:
        sleep(0.2)
        run = checked(client.get(f"/catalog/qualifications/{run['qualification_id']}"))
    return run


def _fixed(client, config, catalog_hash):
    payload = {
        "schema_version": "2.0", "catalog_hash": catalog_hash, "llm_profile": None,
        "input": {"kind": "structured_problem", "problem": {
            "schema_version": "1.0", "deterministic": True, "variables": VARIABLES,
            "objective": {"sense": "minimize", "source": {"kind": "expression", "expression": EXPRESSION}},
            "constraints": [], "parameters": {},
        }},
        "policy": {
            "policy_version": "2.0", "portfolio_id": "continuous_catalog_v2", "selection_policy": "catalog_fixed",
            "fixed_implementation_id": DE, "fixed_config_id": config.config_id,
            "max_objective_evaluations": LIMIT, "max_compute_seconds": 60,
            "master_seed": 1405, "explain_via_llm": False,
        },
    }
    job = _post(client, "/jobs", payload)
    repo = client.app.state.repo
    worker = str(uuid4())
    claim = repo.claim_job(worker, job_id=job["job_id"])
    assert claim is not None
    run_claimed(repo, claim, worker)
    archive = checked(client.get(f"/jobs/{job['job_id']}/report"))
    return archive["report"], archive["artifacts"]


def _agent_fixture(config):
    model = {"title": "P1 DE40 acceptance", "variables": VARIABLES,
             "objectives": [{"name": "value", "sense": "minimize", "expression": EXPRESSION}]}
    calls = []

    def provider(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("discover", "list_capabilities", {"query": DE})])
        cards = result_of(body, "discover")["data"]["items"]
        assert any(row["id"] == DE and row.get("config_id") == config.config_id and row["available"] for row in cards)
        if len(calls) == 2:
            return reply(calls=[tool("solve", "run_solver", {
                "problem": model, "solver_id": DE, "config_id": config.config_id, "seed": 1405, "evaluation_limit": 500,
            })])
        solved = result_of(body, "solve")
        assert solved["status"] == "succeeded", solved
        run = solved["data"]
        assert run["config_id"] == config.config_id and run["parameters"] == config.kwargs()
        if len(calls) == 3:
            return reply(calls=[tool("check", "verify_solution", {
                "target_ref": run["run_ref"], "problem_ref": run["problem_ref"],
            })])
        assert len(calls) == 4
        check = result_of(body, "check")
        assert check["data"]["verification_status"] == "verified_feasible", check
        return reply(content={"kind": "final", "answer_type": "computed_result",
                              "answer_markdown": "جواب بررسی شد.", "problem_ref": run["problem_ref"],
                              "result_refs": [run["run_ref"]], "verification_refs": [check["data"]["verification_ref"]]})

    return provider, calls


def test_m18_two_real_fixed_jobs_and_one_fixture_agent_job(tmp_path, monkeypatch):
    assert not (tmp_path / "data").exists()
    trace = _capture_constructor(tmp_path, monkeypatch)
    configs = [resolve_configuration(DE, {"pop_size": size}) for size in (30, 40)]
    first, second = configs
    assert first.config_id != second.config_id
    provider, model_calls = _agent_fixture(second)
    engine, client = setup(tmp_path / "data", provider)
    evidence = {"budget_ceiling": 9006, "fixed": [], "agent": None, "failures": []}
    snapshots = {}

    def run_fixed(config, catalog_hash):
        before = len(_observed(trace))
        report, artifacts = _fixed(client, config, catalog_hash)
        proof = {"report": report, "constructor": _observed(trace)[before:]}
        evidence["fixed"].append(proof)
        main, = [item for item in report["trials"] if item["phase"] == "main"]
        assert report["job_status"] == "completed" and report["solution_status"] == "valid_best_found", report
        assert report["selected_config_id"] == main["config_id"] == config.config_id
        assert main["configuration_snapshot"] == main["effective_parameters"] == config.kwargs()
        row, = proof["constructor"]
        assert row["parameters"] == config.kwargs()
        budget = report["budget"]
        assert budget["known_started"] + budget["charged_unknown"] + budget["reserved_active"] <= LIMIT
        proof["independent"] = _independent_value(report["best_x"], report["objective_raw"])
        assert report["verification"]["validation_status"] == "passed" and not report["llm_calls"]
        for artifact in artifacts:
            if artifact["kind"] in {"report_html", "trials_csv"}:
                body = client.get(f"/artifacts/{artifact['artifact_id']}").raise_for_status().text
                assert config.config_id in body and "pop_size" in body
        snapshots[report["job_id"]] = report

    def run_agent():
        before = len(_observed(trace))
        job = start(client, "آزمون محلی DE40 با سقف ثبت‌شده", budget_overrides={"objective_evaluations": LIMIT})
        assert engine.run_one()
        report = checked(client.get(f"/agent/jobs/{job}/report"))
        proof = {"report": report, "constructor": _observed(trace)[before:]}
        evidence["agent"] = proof
        assert report["termination_reason"] == "final_answer", report
        data = report["facts"]["selected"]
        candidate, check = data["candidate"], data["check"]
        proof["independent"] = _independent_value(
            [candidate["values"]["x1"], candidate["values"]["x2"]], check["objective_values"][0])
        row, = proof["constructor"]
        assert row["parameters"] == second.kwargs()
        usage = report["usage"]
        assert usage["evaluation_coverage"] == "complete" and usage["unknown_compute_calls"] == 0
        assert usage["known_solver_objective_evaluations"] <= 500
        assert usage["known_objective_evaluations"] <= LIMIT and usage["live_api_attempts"] == 0
        assert len(model_calls) == 4
        html = client.get(f"/agent/jobs/{job}/report?format=html").raise_for_status().text
        assert second.config_id in html and "pop_size" in html
        return job, report

    try:
        _post(client, "/catalog/discover")
        registered = _post(client, "/catalog/configurations", {"implementation_id": DE, "overrides": {"pop_size": 40}})
        assert registered["config_id"] == second.config_id
        batch = _qualify(client, configs)
        evidence["qualification"] = batch
        assert batch["status"] != "running" and not batch["reserved_active"], batch
        assert batch["started_evaluations"] + batch["charged_unknown"] <= 6000
        inventory = checked(client.get("/catalog/configurations", params={"implementation_id": DE, "status": "qualified"}))
        qualified = {row["config_id"] for row in batch["reports"] if row["status"] == "qualified"}
        qualified &= {row["config_id"] for row in inventory["items"]}
        for config in configs:
            if config.config_id not in qualified:
                evidence["failures"].append(f"Fixed {config.config_id} lacked base qualification")
                continue
            try:
                run_fixed(config, inventory["catalog_hash"])
            except Exception as exc:
                evidence["failures"].append(f"Fixed {config.config_id}: {type(exc).__name__}: {exc}")

        saved_agent = None
        if second.config_id in qualified:
            try:
                saved_agent = run_agent()
            except Exception as exc:
                evidence["failures"].append(f"Agent: {type(exc).__name__}: {exc}")
        else:
            evidence["failures"].append("Agent DE40 lacked base qualification")

        _, reopened = setup(tmp_path / "data", provider, init=False)
        for job_id, saved in snapshots.items():
            reopened_report = checked(reopened.get(f"/jobs/{job_id}/report"))["report"]
            assert reopened_report == saved
        if saved_agent:
            job, report = saved_agent
            assert checked(reopened.get(f"/agent/jobs/{job}/report")) == report
            assert len(model_calls) == 4
        evidence["reopened"] = True
        if evidence["failures"]:
            pytest.fail("\n".join(evidence["failures"]))
    finally:
        evidence["fixture_model_calls"] = len(model_calls)
        target = Path(os.environ.get("SOLVERSCOUT_P1_ACCEPTANCE_EVIDENCE", tmp_path / "evidence.json"))
        target.write_text(json.dumps(evidence, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
