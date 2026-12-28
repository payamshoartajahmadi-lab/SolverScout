"""Assistant opt-in on the job API with an offline provider and isolated data."""
import json

import pytest
from pydantic import ValidationError

from p_mc_optimizer.agent.assistant import _job_evidence
from p_mc_optimizer.agent.contracts import CreateJob
from p_mc_optimizer.agent.formulations import automatic_budget_applies
from p_mc_optimizer.agent.problems import numeric

from test_engine import PRODUCTION, QUADRATIC, checked, reply, result_of, setup, start, tool
from test_p1_config_identity import DE, _catalog
from test_p2_configuration_profile import PROBLEM, _sample, _solver
from test_p7_adaptive_integration import _final_for, _plan_args, _verified_worker

AUTO = {"configuration_policy": "ela_de_v1", "execution_policy": "adaptive_v1", "adaptive_evaluation_limit": 6000}


@pytest.mark.parametrize("overrides", [
    {"execution_policy": "off"}, {"fixed_method_requested": True}, {"adaptive_evaluation_limit": 0},
    {"adaptive_evaluation_limit": True}, {"budget_overrides": {"objective_evaluations": 1600}},
])
def test_conditional_limit_cannot_replace_hard_caps_or_fixed_policy(overrides):
    with pytest.raises(ValidationError):
        CreateJob(message="test", **(AUTO | overrides))


def test_automatic_budget_uses_registered_structure():
    assert automatic_budget_applies({"problem": PROBLEM})
    assert not automatic_budget_applies({"problem": PROBLEM, "routing_requirement": "global_optimality_required"})
    assert not automatic_budget_applies({"problem": QUADRATIC})
    assert not automatic_budget_applies({"problem": PRODUCTION})
    assert not automatic_budget_applies({"problem": {"schema_version": "agent.executable_problem/1"}})
    constrained = {**PROBLEM, "constraints": [{"name": "cap", "lhs": "x+y", "relation": "le", "rhs": "1"}]}
    assert not automatic_budget_applies({"problem": constrained})


def _state(body):
    return json.loads(body["messages"][-1]["content"].split("\n", 1)[1])


def test_inline_nonlinear_request_cannot_skip_conditional_limit(tmp_path):
    calls = []

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("s", "run_solver", {"problem": PROBLEM, "solver_id": "scipy.minimize.slsqp"})])
        assert result_of(body, "s")["error"]["code"] == "ACTIVE_PROBLEM_REQUIRED"
        return reply(content={"kind": "final", "answer_type": "conceptual", "answer_markdown": "نیازمند ثبت مدل"})

    engine, client = setup(tmp_path, model)
    job = start(client, "حل", **AUTO)
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer"
    assert report["usage"]["known_objective_evaluations"] == 0


def test_automatic_revised_to_integer_keeps_exact_solver_available(tmp_path):
    calls, state = [], {}

    def model(body):
        calls.append(body)
        step = len(calls)
        if step == 1:
            return reply(calls=[tool("r1", "register_problem", {"problem": PROBLEM})])
        if step == 2:
            first = result_of(body, "r1")["data"]["problem_ref"]
            assert _state(body)["remaining"]["objective_evaluations"] == 6000
            return reply(calls=[tool("r2", "register_problem", {"problem": PRODUCTION, "supersedes_ref": first})])
        assert _state(body)["remaining"]["objective_evaluations"] is None
        if step == 3:
            state["ref"] = result_of(body, "r2")["data"]["problem_ref"]
            return reply(calls=[tool("discover", "list_capabilities", {"problem_ref": state["ref"]})])
        ref = state["ref"]
        if step == 4:
            route = result_of(body, "discover")["data"]["routing"]
            assert not route["automatic"]["in_scope"]
            assert route["recommended"]["solver_id"] == "scipy.milp.highs"
            return reply(calls=[tool("solve", "run_solver", {"problem_ref": ref, "solver_id": "scipy.milp.highs"})])
        if step == 5:
            state["run"] = result_of(body, "solve")["data"]["run_ref"]
            return reply(calls=[tool("verify", "verify_solution", {"problem_ref": ref, "target_ref": state["run"]})])
        return reply(content=_final_for(ref, state["run"], result_of(body, "verify")["data"]["verification_ref"]))

    engine, client = setup(tmp_path, model)
    job = start(client, "مدل اصلاح‌شدهٔ تولید", **AUTO)
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer"
    assert report["facts"]["presentation"]["objective_values"] == [160]
    assert [row["phase"] for row in report["facts"]["execution_trace"]["plans"]] == ["direct", "verification"]
    assert report["usage"]["known_profile_objective_evaluations"] == 0


def test_automatic_profile_pilots_main_and_followup_share_one_budget(tmp_path, monkeypatch):
    samples, trials = _sample(monkeypatch), _solver(monkeypatch)
    state, calls = {}, []

    def verify(operation, problem, args, *_):
        assert operation == "verify_solution"
        return _verified_worker(problem, args, {(-1., 1.): -1.})

    monkeypatch.setattr(numeric, "_execute_child", verify)

    def model(body):
        calls.append(body)
        current = _state(body)
        assert current["adaptive_evaluation_limit"] == 2001
        step = len(calls)
        if step == 1:
            assert "چندقله‌ای" in body["messages"][0]["content"]
            return reply(calls=[tool("r", "register_problem", {"problem": PROBLEM})])
        if step == 2:
            state["ref"] = result_of(body, "r")["data"]["problem_ref"]
            return reply(calls=[tool("cards", "list_capabilities", {"problem_ref": state["ref"]})])
        ref = state["ref"]
        if step == 3:
            cards = result_of(body, "cards")["data"]
            info = cards["routing"]["automatic"]
            assert info["in_scope"] and info["remaining_fe"] == 2001
            assert info["qualified_configurations"] == 2 and info["distinct_methods"] == 1
            assert {card["config_id"] for card in cards["items"][:2]} == {state["a"], state["b"]}
            return reply(calls=[tool("ela", "profile_problem", {"problem_ref": ref})])
        if step in (4, 5):
            assert current["remaining"]["objective_evaluations"] == (1501 if step == 4 else 1001)
            a, b = (state["a"], state["b"]) if step == 4 else (state["b"], state["a"])
            args = _plan_args(ref, DE, a, phase="comparison", evaluation_limit=500, peer_solver_id=DE, peer_config_id=b)
            if a == current["configuration_profile"]["effective_config_id"]:
                args["profile_ref"] = current["configuration_profile"]["profile_ref"]
            return reply(calls=[tool(f"pilot{step}", "run_solver", args)])
        if step == 6:
            summary = current["adaptive_execution"]
            assert summary["comparison_status"] == "COMPLETE"
            assert [r["reported_objective_values"] for r in summary["stages"]] == [[-1.], [-1.]]
            winner = summary["comparison_winner"]["config_id"]
            assert winner == min(state["a"], state["b"])
            return reply(calls=[tool("main", "run_solver", _plan_args(ref, DE, winner, evaluation_limit=500, basis="comparison"))])
        if step == 7:
            state["run"] = result_of(body, "main")["data"]["run_ref"]
            return reply(calls=[tool("v", "verify_solution", {"problem_ref": ref, "target_ref": state["run"]})])
        assert step == 8 and current["remaining"]["objective_evaluations"] == 0
        return reply(content=_final_for(ref, state["run"], result_of(body, "v")["data"]["verification_ref"]))

    engine, client = setup(tmp_path, model)
    _, state["a"], state["b"] = _catalog(engine)
    job = start(client, "مقایسه", **(AUTO | {"adaptive_evaluation_limit": 2001}))
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer"
    assert len(samples) == 2 and len(trials) == 3
    assert report["usage"]["known_objective_evaluations"] == 2001
    assert report["usage"]["live_api_attempts"] == 0
    with engine.repo.connect() as conn:
        evidence = _job_evidence(conn, job)["method_selection"]
    assert [p["phase"] for p in evidence["stages"]] == ["profile", "comparison", "comparison", "main", "verification"]
    assert evidence["comparison_winner"]["config_id"] == trials[-1].config_id
    assert evidence["profile"]["sample_count"] == 492
    assert evidence["result"]["selected"]["objective_value"] == -1.
