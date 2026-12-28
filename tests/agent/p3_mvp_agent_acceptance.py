"""Explicit offline P3 acceptance. Scenario B dispatches one real LP and one verification."""

import json
import os
from pathlib import Path
import platform

import pytest

from p_mc_optimizer.agent.problems import numeric

from test_engine import SECRET, TOKEN, checked, reply, result_of, setup, start, tool
from test_formulation_review import decision
from test_local_workflow import select_local

LP = "scipy.linprog.highs"
SEED = 1405
B_BUDGET = {
    "model_calls": 5, "tool_invocations": 4, "active_seconds": 90, "compute_seconds": 30,
    "verification_reserve_seconds": 5, "per_tool_seconds": 20, "model_timeout_seconds": 10,
}
B_INPUT = (
    "با متغیرهای حقیقی x1 و x2 تابع 3*x1 + 2*x2 را بیشینه کن. "
    "کران x1 بین صفر و ۲ و کران x2 بین صفر و ۳ است. قید x1+x2<=4 را رعایت کن. "
    "صورت‌بندی را برای بازبینی نشان بده و از جست‌وجو استفاده نکن."
)
B_PROBLEM = {
    "title": "بیشینه‌سازی خطی با محدودیت ظرفیت",
    "variables": [
        {"name": "x1", "type": "real", "lower": 0, "upper": 2},
        {"name": "x2", "type": "real", "lower": 0, "upper": 3},
    ],
    "objectives": [{"name": "profit", "sense": "maximize", "expression": "3*x1 + 2*x2"}],
    "constraints": [{"name": "capacity", "lhs": "x1+x2", "relation": "le", "rhs": "4"}],
}


def _saved(directory, name, value):
    directory.mkdir(parents=True, exist_ok=True)
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    assert SECRET not in value and TOKEN not in value
    (directory / name).write_text(value, encoding="utf-8")


def _offline_export(tmp_path, scenario):
    if root := os.environ.get("SOLVERSCOUT_P3_EVIDENCE_DIR"):
        data_dir = Path(root).resolve() / ("internal-" + scenario)
        if (data_dir / "state.sqlite3").exists():
            pytest.fail(f"{scenario} evidence directory already has a database. Choose a fresh directory.")
        return data_dir, Path(root).resolve() / "evidence" / scenario
    return tmp_path / "data", tmp_path / "evidence"


def _no_numeric_usage(usage):
    assert usage["known_objective_evaluations"] == usage["known_solver_objective_evaluations"] == 0
    assert usage["reserved_compute_seconds"] == usage["compute_seconds"] == usage["live_api_attempts"] == 0


def test_p3_b_reviewed_lp_and_independent_verification(tmp_path, monkeypatch):
    data_dir, evidence = _offline_export(tmp_path, "B")
    calls = []
    dispatches = []
    state = {}
    real_execute = numeric.execute

    def observe(operation, problem, args, timeout, *other, **kwargs):
        dispatches.append({"operation": operation, "problem": problem, "timeout": timeout})
        return real_execute(operation, problem, args, timeout, *other, **kwargs)

    def provider(body):
        calls.append(body)
        index = len(calls)
        if index == 1:
            assert "برای LP یا MILP سازگار، روش دقیق ثبت‌شده" in body["messages"][0]["content"]
            return reply(calls=[tool("formulation", "register_problem", {"problem": B_PROBLEM})])
        if index == 2:
            registered = result_of(body, "formulation")["data"]
            assert registered["review_required"] is True
            state["registered"] = registered
            return reply(calls=[tool("capability", "list_capabilities", {
                "problem_ref": registered["problem_ref"], "query": LP,
            })])
        ref = state["registered"]["problem_ref"]
        if index == 3:
            capability, = result_of(body, "capability")["data"]["items"]
            assert capability["id"] == LP and capability["available"] is True
            assert capability["supports"]["linear_only"] and capability["decision_types"] == ["real"]
            assert capability["evaluation_accounting"] == "unmetered" and capability["installed_version"]
            state["capability"] = capability
            return reply(calls=[tool("solve", "run_solver", {
                "problem_ref": ref, "solver_id": capability["id"], "seed": SEED, "time_limit_seconds": 20,
            })])
        if index == 4:
            computed = result_of(body, "solve")
            assert computed["status"] == "succeeded", computed
            run = computed["data"]
            assert run["problem_ref"] == ref and run["solver_id"] == LP
            state["run_ref"] = run["run_ref"]
            return reply(calls=[tool("verify", "verify_solution", {"target_ref": run["run_ref"], "problem_ref": ref})])
        assert index == 5
        verification = result_of(body, "verify")["data"]
        assert verification["verification_status"] == "verified_feasible"
        assert verification["candidate_refs"] and verification["target_ref"] == state["run_ref"]
        point = verification["candidates"][0]["values"]
        value, = verification["candidates"][0]["objective_values"]
        answer = (
            "هدف و قیدها خطی‌اند و کارت قابلیت، HiGHS را برای مدل حقیقی و خطی در دسترس اعلام کرد. "
            f"بررسی مستقل برای x1={point['x1']:g} و x2={point['x2']:g} مقدار هدف {value:g} را ثبت کرد. "
            "حل‌گر وضعیت بهینه گزارش کرد. شمار کامل ارزیابی‌های حل‌گر ثبت نشده است."
        )
        return reply(content={"kind": "final", "answer_type": "computed_result", "answer_markdown": answer,
                              "problem_ref": ref, "result_refs": [state["run_ref"]],
                              "verification_refs": [verification["verification_ref"]]})

    monkeypatch.setattr(numeric, "execute", observe)
    engine, client = setup(data_dir, provider)
    select_local(client)
    job = start(client, B_INPUT, search_allowed=False, review_formulation=True, base_seed=SEED, budget_overrides=B_BUDGET)
    route = f"/agent/jobs/{job}"
    assert engine.run_one()
    waiting = checked(client.get(route))
    _saved(evidence, "before-approval.json", waiting)
    assert waiting["status"] == "waiting_review" and len(calls) == 3
    pending = waiting["review"]["pending"]
    _no_numeric_usage(waiting["usage"])
    assert not dispatches
    assert pending["problem_ref"] == state["registered"]["problem_ref"]
    assert pending["problem_sha256"] == state["registered"]["problem_sha256"]
    assert pending["revision"] == state["registered"]["revision"] == 1
    checked(client.post(route + "/review", json=decision(pending) | {"revision": pending["revision"]}), 202)
    assert len(calls) == 3 and not dispatches
    assert engine.run_one()

    report = checked(client.get(route + "/report"))
    html = client.get(route + "/report?format=html")
    assert html.status_code == 200
    events = checked(client.get(route + "/events"))
    _saved(evidence, "report.json", report)
    _saved(evidence, "report.html", html.text)
    _saved(evidence, "events.json", events)
    assert report["status"] == "completed" and report["termination_reason"] == "final_answer"
    facts, usage, final = report["facts"], report["usage"], report["final"]
    assert facts["identity"]["execution_mode"] == "offline_fixture"
    approved = facts["workspace"]["review"]["approved"]
    problem = facts["problem"]
    assert approved["problem_ref"] == problem["ref"] == pending["problem_ref"]
    assert approved["problem_sha256"] == problem["sha256"] == pending["problem_sha256"]
    assert approved["revision"] == problem["revision"] == pending["revision"]
    for dispatch in dispatches:
        assert dispatch["problem"] == problem["problem"]
        assert 0 < dispatch["timeout"] <= 20
    assert [item["operation"] for item in dispatches] == ["run_solver", "verify_solution"]
    variables = problem["problem"]["variables"]
    objectives = problem["problem"]["objectives"]
    assert [(row["name"], row["type"], row["lower"], row["upper"]) for row in variables] == [
        ("x1", "real", 0, 2), ("x2", "real", 0, 3),
    ]
    assert objectives == B_PROBLEM["objectives"] and problem["problem"]["constraints"] == B_PROBLEM["constraints"]
    selected = facts["selected"]
    verified = selected["check"]
    run = selected["run"]
    assert run["solver_id"] == LP and run["solver_version"] == state["capability"]["installed_version"]
    assert run["seed"] == SEED and run["parameters"] == {"presolve": True}
    assert run["problem_ref"] == problem["ref"] and run["optimality_status"] == "solver_reported_optimal"
    assert run["usage"]["evaluation_accounting"] == "unmetered" and run["usage"]["objective_evaluations"] is None
    point = selected["candidate"]["values"]
    x1, x2 = point["x1"], point["x2"]
    independent_value = 3*x1 + 2*x2
    # 3*x1 + 2*x2 = x1 + 2*(x1+x2) <= 2 + 2*4. The returned point attains this bound.
    upper_bound = 2 + 2*4
    assert point == pytest.approx({"x1": 2, "x2": 2}, abs=1e-8)
    assert 0 <= x1 <= 2 and 0 <= x2 <= 3 and x1+x2 <= 4
    assert independent_value == pytest.approx(upper_bound, abs=1e-8)
    assert verified["status"] == "verified_feasible" and verified["objective_values"] == pytest.approx([independent_value])
    assert all(row["passed"] for row in verified["domains"] + verified["constraints"])
    assert final["result_refs"] == [run["ref"]] and final["verification_refs"] == [selected["verification_ref"]]
    assert facts["presentation"]["usage"]["total_objective_evaluations"] is None
    method, = facts["presentation"]["methods"]
    assert method["parameters"] == run["parameters"] and method["solver_version"] == run["solver_version"]
    assert usage["evaluation_coverage"] == "partial" and usage["unmetered_compute_calls"] == 1
    assert usage["known_objective_evaluations"] == facts["steps"][-1]["usage"]["objective_evaluations"] == 1
    assert usage["live_api_attempts"] == usage["search_invocations"] == 0
    assert usage["model_calls"] == usage["offline_model_calls"] == len(calls) == 5
    assert [step["tool"] for step in facts["steps"]] == ["register_problem", "list_capabilities", "run_solver", "verify_solution"]
    assert all(value in html.text for value in ("پوشش شمارش تابع هدف جزئی است", "پارامترهای مؤثر", "presolve"))

    _saved(evidence, "summary.json", {
        "job_id": job, "provider": "httpx.MockTransport / offline fixture", "runtime": platform.platform(),
        "python": platform.python_version(), "identity": facts["identity"], "solver": LP,
        "solver_version": run["solver_version"], "seed": SEED, "effective_parameters": run["parameters"],
        "preapproval_usage": waiting["usage"], "budget_overrides": B_BUDGET, "usage": usage,
        "solution": point, "independent_objective": independent_value, "independent_upper_bound": upper_bound,
        "verification": verified["status"], "formulation_sha256": problem["sha256"],
        "problem_ref": problem["ref"], "run_ref": run["ref"], "verification_ref": selected["verification_ref"],
    })


def test_p3_d_invalid_bounds_asks_for_correction_before_compute(tmp_path, monkeypatch):
    data_dir, evidence = _offline_export(tmp_path, "D-E")
    calls = []
    invalid = B_PROBLEM | {"variables": [{"name": "x1", "type": "real", "lower": 2, "upper": 1},
                                          B_PROBLEM["variables"][1]]}

    def provider(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("invalid", "register_problem", {"problem": invalid})])
        issue = result_of(body, "invalid")
        assert issue["status"] == "rejected" and issue["error"]["code"] == "INVALID_VARIABLE_BOUNDS"
        assert issue["error"]["message_fa"]
        return reply(content={"kind": "ask_user", "message_fa": issue["error"]["message_fa"],
                              "questions": [{"id": "x1_bounds", "text_fa": "حد پایین و بالای صحیح x1 چیست؟"}]})

    monkeypatch.setattr(numeric, "execute", lambda *args, **kwargs: pytest.fail("No numerical dispatch expected"))
    engine, client = setup(data_dir, provider)
    job = start(client, "مدل خطی را با شرط ۲ ≤ x1 ≤ ۱ حل کن.", search_allowed=False, review_formulation=True,
                budget_overrides={"model_calls": 2, "tool_invocations": 1})
    route = f"/agent/jobs/{job}"
    assert engine.run_one() and not engine.run_one()
    waiting = checked(client.get(route))
    assert waiting["status"] == "waiting_user" and waiting["question"]["questions"][0]["id"] == "x1_bounds"
    _no_numeric_usage(waiting["usage"])
    assert client.get(route + "/report").status_code == 409
    _saved(evidence, "D-waiting.json", waiting)
    _saved(evidence, "D-events.json", checked(client.get(route + "/events")))

    checked(client.post(route + "/cancel"), 202)
    report = checked(client.get(route + "/report"))
    html = client.get(route + "/report?format=html")
    assert report["status"] == "cancelled" and report["termination_reason"] == "user_cancelled"
    assert report["facts"]["selected"] is None and report["final"] is None
    _no_numeric_usage(report["usage"])
    assert html.status_code == 200 and len(calls) == 2
    _saved(evidence, "E-cancelled-report.json", report)
    _saved(evidence, "E-cancelled-report.html", html.text)
