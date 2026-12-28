"""Profile wire, approval, decision attribution and FE tests with local synthetic stages."""
from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pytest

from p_mc_optimizer.agent import configuration_profile as ela, storage as db
from p_mc_optimizer.agent.problems import mealpy_solver, numeric
from p_mc_optimizer.domain.models import EvaluationRecord
from p_mc_optimizer.selection.policies import derive_seed

from test_engine import QUADRATIC, checked, reply, result_of, setup, start, tool
from test_p1_config_identity import DE, _catalog

PROBLEM = {
    "variables": [{"name": name, "type": "real", "lower": -1, "upper": 1} for name in ("x", "y")],
    "objectives": [{"name": "f", "sense": "minimize", "expression": "x*y"}],
}


def _sample(monkeypatch, *, interrupted=False):
    stages = []

    def run(request, *, history_path, on_event, **_):
        stages.append(request)
        points = np.random.default_rng(request.seed).uniform(-1, 1, (request.evaluation_quota, 2))
        if interrupted and request.phase == "profile":
            points = points[:3]
        rows = []
        for sequence, point in enumerate(points.tolist(), 1):
            assert on_event({"kind": "started", "sequence": sequence})
            result = point[0] * point[1]
            rows.append(EvaluationRecord(
                job_id=request.job_id, execution_id=request.execution_id, trial_id=None, attempt_id=None,
                stage_execution_id=request.execution_id, evaluation_id=str(uuid4()), sequence=sequence,
                phase=request.phase, evaluation_kind="objective", x=point, objective_raw=result,
                score_for_minimization=result, status="successful", evaluation_seconds=0.,
                problem_math_hash=request.revision.problem_math_hash, evaluator_version="1.0",
            ))
        raw = "".join(row.model_dump_json() + "\n" for row in rows).encode()
        history_path.write_bytes(raw)
        complete = len(rows) == request.evaluation_quota
        return SimpleNamespace(
            execution_status="completed" if complete else "unknown_outcome",
            history_complete=complete, history_sha256=sha256(raw).hexdigest(),
            started_evaluations=len(rows), error=None,
        )

    monkeypatch.setattr(ela, "run_execution", run)
    return stages


def _solver(monkeypatch):
    solves = []

    def solve(request, **_):
        solves.append(request.trial)
        return SimpleNamespace(best=SimpleNamespace(x=[-1., 1.], objective_raw=-1.),
                               execution_status="completed", error=None, termination_reason="evaluation_budget",
                               history_complete=True, history_sha256="b" * 64,
                               successful_evaluations=500, started_evaluations=500)

    def verify(operation, _, args, *rest):
        assert operation == "verify_solution"
        assert args["candidates"][0]["values"] == {"x": -1., "y": 1.}
        return {"status": "succeeded", "error": None, "data": {
            "verification_status": "verified_feasible",
            "candidates": [{"status": "verified_feasible", "objective_values": [-1.]}],
        }, "usage": {"objective_evaluations": 1, "evaluation_accounting": "metered"}}

    monkeypatch.setattr(mealpy_solver, "run_execution", solve)
    monkeypatch.setattr(numeric, "_execute_child", verify)
    return solves


def _final():
    return reply(content={"kind": "final", "answer_type": "conceptual", "answer_markdown": "پایان."})


def _profile_call(identity, ref):
    return reply(calls=[tool(identity, "profile_problem", {"problem_ref": ref, "time_limit_seconds": 30})])


@pytest.mark.parametrize("review", [False, True])
def test_p2_agent_profile_approval_reuse_and_explicit_attribution(tmp_path, monkeypatch, review):
    stages, solves = _sample(monkeypatch), _solver(monkeypatch)
    calls, state = [], {}

    def model(body):
        calls.append(body)
        index = len(calls)
        assert "profile_problem" in {item["function"]["name"] for item in body["tools"]}
        if index == 1:
            return reply(calls=[tool("form", "register_problem", {"problem": PROBLEM})])
        if index == 2:
            state["ref"] = result_of(body, "form")["data"]["problem_ref"]
            return _profile_call("first", state["ref"])
        if index == 3:
            first = result_of(body, "first")
            assert first["status"] == "succeeded", first
            data = first["data"]
            assert data["effective_config_id"] == alternate
            assert data["new_objective_evaluations"] == 500
            assert data["interaction_strength"] >= .30 and data["quadratic_model_r2"] >= .95
            state["profile"] = data["profile_ref"]
            return _profile_call("reuse", state["ref"])
        if index == 4:
            reused = result_of(body, "reuse")["data"]
            assert reused["reused"] and reused["profile_ref"] == state["profile"]
            assert reused["new_objective_evaluations"] == 0
            return reply(calls=[tool("cards", "list_capabilities", {"query": DE, "problem_ref": state["ref"]})])
        if index == 5:
            listed = result_of(body, "cards")["data"]
            assert listed["configuration_profile"]["profile_ref"] == state["profile"]
            card, = [x for x in listed["items"] if x.get("config_id") == alternate]
            return reply(calls=[tool("solve", "run_solver", {
                "problem_ref": state["ref"], "profile_ref": state["profile"], "solver_id": card["id"],
                "config_id": card["config_id"], "seed": 1405, "evaluation_limit": 500,
            })])
        if index == 6:
            result = result_of(body, "solve")
            assert result["status"] == "succeeded", result
            run = result["data"]
            assert run["profile_ref"] == state["profile"]
            state["run"] = run["run_ref"]
            return reply(calls=[tool("check", "verify_solution", {
                "problem_ref": state["ref"], "target_ref": run["run_ref"],
            })])
        assert index == 7
        verification = result_of(body, "check")["data"]
        return reply(content={"kind": "final", "answer_type": "computed_result", "answer_markdown": "بررسی شد.",
                              "problem_ref": state["ref"], "result_refs": [state["run"]],
                              "verification_refs": [verification["verification_ref"]]})

    engine, client = setup(tmp_path, model)
    _, _, alternate = _catalog(engine)
    job = start(client, "تحلیل آزمایشی", configuration_policy="ela_de_v1", review_formulation=review,
                budget_overrides={"objective_evaluations": 1001})
    base = f"/agent/jobs/{job}"
    assert engine.run_one()
    if review:
        waiting = checked(client.get(base))
        assert waiting["status"] == "waiting_review" and len(calls) == 2
        assert waiting["usage"]["known_objective_evaluations"] == 0 and not stages
        pending = waiting["review"]["pending"]
        decision = {key: pending[key] for key in ("review_id", "problem_ref", "problem_sha256", "revision")}
        checked(client.post(f"{base}/review", json={**decision, "decision": "approve"}), 202)
        assert len(calls) == 2 and engine.run_one()
    completed = checked(client.get(f"{base}/report"))
    assert completed["termination_reason"] == "final_answer", completed
    assert [row.phase for row in stages] == ["preflight", "profile"]
    assert [row.evaluation_quota for row in stages] == [8, 492]
    assert all(row.seed == derive_seed(1405, row.revision.problem_math_hash, row.phase) for row in stages)
    assert len(solves) == 1 and solves[0].config_id == alternate and solves[0].seed == 1405
    usage = completed["usage"]
    assert usage["known_profile_objective_evaluations"] == 500
    assert usage["known_solver_objective_evaluations"] == 500
    assert usage["known_verification_objective_evaluations"] == 1
    assert usage["known_objective_evaluations"] == 1001
    assert completed["facts"]["configuration_decision"]["mapping"][DE] == alternate
    assert completed["facts"]["selected"]["run"]["profile_ref"] == state["profile"]
    reopened, reader = setup(tmp_path, lambda _: pytest.fail("read-only access dispatched a model call"), init=False)
    assert checked(reader.get(f"{base}/report")) == completed
    assert checked(reader.get(base))["usage"]["known_objective_evaluations"] == 1001
    assert not reopened.run_one() and len(calls) == 7


@pytest.mark.parametrize("selected", ["foreign_profile", "wrong_config", "independent_default", "independent_scipy"])
def test_p2_agent_honors_independent_choice_and_rejects_misattribution(tmp_path, monkeypatch, selected):
    stages = _sample(monkeypatch)
    numeric_dispatches = []

    def execute(operation, _, args, *_args, **kwargs):
        numeric_dispatches.append((operation, args, kwargs["catalog_binding"]))
        return {"status": "succeeded", "error": None, "data": {"solver_id": args["solver_id"], "candidates": []},
                "usage": {"objective_evaluations": 1, "evaluation_accounting": "metered"}}

    monkeypatch.setattr(numeric, "execute", execute)
    calls, saved = [], {}

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("form", "register_problem", {"problem": PROBLEM})])
        if len(calls) == 2:
            saved["ref"] = result_of(body, "form")["data"]["problem_ref"]
            return _profile_call("profile", saved["ref"])
        if len(calls) == 3:
            profile = result_of(body, "profile")["data"]
            args = {"problem_ref": saved["ref"], "solver_id": DE}
            if selected == "foreign_profile":
                args.update(profile_ref=str(uuid4()), config_id=alternate)
            elif selected == "wrong_config":
                args.update(profile_ref=profile["profile_ref"], config_id=default)
            elif selected == "independent_scipy":
                args["solver_id"] = "scipy.minimize.slsqp"
            return reply(calls=[tool("solve", "run_solver", args)])
        output = result_of(body, "solve")
        if selected in {"foreign_profile", "wrong_config"}:
            assert output["status"] == "rejected" and output["error"]["code"].startswith("PROFILE_"), output
        else:
            assert output["status"] == "succeeded" and "profile_ref" not in output["data"]
        return _final()

    engine, client = setup(tmp_path, model)
    _, default, alternate = _catalog(engine)
    job = start(client, "تحلیل آزمایشی", configuration_policy="ela_de_v1")
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer", report
    assert len(stages) == 2
    if selected in {"foreign_profile", "wrong_config"}:
        assert not numeric_dispatches
    else:
        (_, args, binding), = numeric_dispatches
        assert args["seed"] == 1405
        if selected == "independent_default":
            assert binding["config_id"] == default
        else:
            assert binding is None


@pytest.mark.parametrize("kind", ["off", "incompatible", "low_budget", "interrupted", "changed_review"])
def test_p2_agent_profile_guard_and_no_hidden_resampling(tmp_path, monkeypatch, kind):
    stages = _sample(monkeypatch, interrupted=kind == "interrupted")
    calls, saved = [], {}

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            offered = {x["function"]["name"] for x in body["tools"]}
            assert ("profile_problem" in offered) == (kind != "off")
            return reply(calls=[tool("form", "register_problem", {"problem": QUADRATIC if kind == "incompatible" else PROBLEM})])
        if len(calls) == 2:
            saved["ref"] = result_of(body, "form")["data"]["problem_ref"]
            return _profile_call("profile", saved["ref"])
        if kind == "interrupted" and len(calls) == 3:
            return _profile_call("retry", saved["ref"])
        data = result_of(body, "retry" if kind == "interrupted" else "profile")
        assert data["status"] == "rejected", data
        assert data["error"]["code"] == {
            "off": "CONFIGURATION_POLICY_DISABLED", "incompatible": "UNSUPPORTED_PROBLEM_CAPABILITY",
            "low_budget": "PROFILE_EVALUATION_BUDGET_REQUIRED", "interrupted": "PROFILE_SAMPLING_ALREADY_USED",
            "changed_review": "FORMULATION_REVIEW_CALL_CHANGED",
        }[kind]
        return _final()

    engine, client = setup(tmp_path, model)
    job = start(client, "آزمون محدودیت", configuration_policy="off" if kind == "off" else "ela_de_v1",
                review_formulation=kind == "changed_review",
                budget_overrides={"objective_evaluations": 1000 if kind == "low_budget" else 1001})
    base = f"/agent/jobs/{job}"
    assert engine.run_one()
    if kind == "changed_review":
        waiting = checked(client.get(base))
        assert waiting["status"] == "waiting_review" and not stages
        pending = waiting["review"]["pending"]
        with engine.repo.transaction() as conn:
            row = conn.execute("SELECT payload FROM agent_messages WHERE job=? AND id=?",
                               (job, pending["assistant_message_id"])).fetchone()
            payload = json.loads(row["payload"])
            args = {"problem_ref": pending["problem_ref"], "time_limit_seconds": 5}
            payload["tool_calls"][0]["function"]["arguments"] = db.dump(args)
            conn.execute("UPDATE agent_messages SET payload=? WHERE job=? AND id=?",
                         (db.dump(payload), job, pending["assistant_message_id"]))
        approval = {key: pending[key] for key in ("review_id", "problem_ref", "problem_sha256", "revision")}
        checked(client.post(f"{base}/review", json={**approval, "decision": "approve"}), 202)
        assert engine.run_one()
    if kind == "interrupted":
        status = checked(client.get(base))
        assert status["status"] == "interrupted"
        assert status["usage"]["known_objective_evaluations"] == 11
        assert status["usage"]["unknown_profile_objective_evaluations"] == 489
        assert status["usage"]["evaluation_coverage"] == "partial"
        engine.resume(job)
        assert engine.run_one()
        assert len(stages) == 2
    else:
        assert not stages
        assert "profile_sampling" not in engine.get(job)
    assert checked(client.get(f"{base}/report"))["termination_reason"] == "final_answer"


def test_p2_agent_revision_before_approval_leaves_the_single_sampling_reservation_unused(tmp_path, monkeypatch):
    stages = _sample(monkeypatch)
    calls, state = [], {}
    revised = {**PROBLEM, "objectives": [{"name": "f", "sense": "minimize", "expression": "x*y+1"}]}

    def model(body):
        calls.append(body)
        index = len(calls)
        if index == 1:
            return reply(calls=[tool("before", "register_problem", {"problem": PROBLEM})])
        if index == 2:
            state["prior"] = result_of(body, "before")["data"]["problem_ref"]
            return _profile_call("prior_probe", state["prior"])
        if index == 3:
            return reply(calls=[tool("new", "register_problem", {
                "problem": revised, "supersedes_ref": state["prior"],
            })])
        if index == 4:
            state["active"] = result_of(body, "new")["data"]["problem_ref"]
            return _profile_call("new_probe", state["active"])
        result = result_of(body, "new_probe")
        assert result["status"] == "succeeded", result
        assert result["data"]["problem_ref"] == state["active"] and result["data"]["problem_revision"] == 2
        return _final()

    engine, client = setup(tmp_path, model)
    job = start(client, "نسخهٔ معتبر را تحلیل کن", configuration_policy="ela_de_v1", review_formulation=True)
    base = f"/agent/jobs/{job}"
    assert engine.run_one()
    pending = checked(client.get(base))["review"]["pending"]
    fields = ("review_id", "problem_ref", "problem_sha256", "revision")
    checked(client.post(f"{base}/review", json={
        **{key: pending[key] for key in fields}, "decision": "revise", "comment": "یک واحد به تابع هدف اضافه کن.",
    }), 202)
    assert engine.run_one()
    newer = checked(client.get(base))
    pending = newer["review"]["pending"]
    assert pending["problem_ref"] == state["active"] and pending["revision"] == 2
    assert not stages and "profile_sampling" not in engine.get(job)
    checked(client.post(f"{base}/review", json={
        **{key: pending[key] for key in fields}, "decision": "approve",
    }), 202)
    assert len(calls) == 4 and engine.run_one()
    assert len(stages) == 2 and checked(client.get(base))["usage"]["known_profile_objective_evaluations"] == 500


def test_p2_agent_revised_active_problem_does_not_inherit_the_spent_profile(tmp_path, monkeypatch):
    stages = _sample(monkeypatch)
    calls, state = [], {}
    revised = {**PROBLEM, "objectives": [{"name": "f", "sense": "minimize", "expression": "x*y+1"}]}

    def model(body):
        calls.append(body)
        index = len(calls)
        if index == 1:
            return reply(calls=[tool("before", "register_problem", {"problem": PROBLEM})])
        if index == 2:
            state["prior"] = result_of(body, "before")["data"]["problem_ref"]
            return _profile_call("first", state["prior"])
        if index == 3:
            assert result_of(body, "first")["status"] == "succeeded"
            return reply(calls=[tool("new", "register_problem", {
                "problem": revised, "supersedes_ref": state["prior"],
            })])
        if index == 4:
            state["active"] = result_of(body, "new")["data"]["problem_ref"]
            return _profile_call("again", state["active"])
        assert result_of(body, "again")["error"]["code"] == "PROFILE_SAMPLING_ALREADY_USED"
        return _final()

    engine, client = setup(tmp_path, model)
    job = start(client, "نسخهٔ اصلاح شده را تحلیل کن", configuration_policy="ela_de_v1")
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer"
    assert report["facts"]["problem_ref"] == state["active"]
    assert "configuration_profile" not in report["facts"]
    assert len(stages) == 2 and report["usage"]["known_profile_objective_evaluations"] == 500


def test_p2_active_policy_still_allows_a_direct_one_dimensional_solve(tmp_path, monkeypatch):
    from test_engine import PRODUCTION

    stages = _sample(monkeypatch)
    captures = []

    def numeric_call(operation, problem, args, *_args, **_kwargs):
        captures.append((operation, problem["variables"], args))
        return {"status": "succeeded", "error": None, "data": {"solver_id": args["solver_id"], "candidates": []},
                "usage": {"evaluation_accounting": "not_applicable"}}

    monkeypatch.setattr(numeric, "execute", numeric_call)
    calls = []

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("one", "run_solver", {"problem": QUADRATIC, "solver_id": "scipy.minimize.slsqp"})])
        if len(calls) == 2:
            assert result_of(body, "one")["status"] == "succeeded"
            return reply(calls=[tool("milp", "run_solver", {"problem": PRODUCTION, "solver_id": "scipy.milp.highs"})])
        assert result_of(body, "milp")["status"] == "succeeded"
        return _final()

    engine, client = setup(tmp_path, model)
    identity = start(client, "حل مستقیم", configuration_policy="ela_de_v1")
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{identity}/report"))
    assert report["termination_reason"] == "final_answer"
    assert not stages and "profile_sampling" not in engine.get(identity)
    assert [(entry[0], entry[2]["solver_id"], entry[2]["seed"]) for entry in captures] == [
        ("run_solver", "scipy.minimize.slsqp", 1405), ("run_solver", "scipy.milp.highs", 1406),
    ]
