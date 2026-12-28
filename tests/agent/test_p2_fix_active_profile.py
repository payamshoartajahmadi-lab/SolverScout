"""Agent ELA admission uses the job's explicitly registered active revision."""

from uuid import uuid4

import pytest

from p_mc_optimizer.agent import configuration_profile as ela, storage as db
from p_mc_optimizer.agent.formulations import register_problem
from p_mc_optimizer.agent.problems import AgentProblem
from p_mc_optimizer.agent.problems.mealpy_solver import bind_catalog_configuration

from test_engine import checked, reply, result_of, setup, start, tool
from test_p1_config_identity import DE, _catalog
from test_p2_configuration_profile import PROBLEM, _final, _profile_call, _sample, _solver


def _read_invocation(conn, job_id, call_id):
    return conn.execute(
        "SELECT status, reserved, ordinal FROM agent_invocations WHERE job=? AND call_id=?",
        (job_id, call_id),
    ).fetchone()


def test_p2_fix_implicit_profile_rejection_preserves_the_single_ticket(tmp_path, monkeypatch):
    stages, solves = _sample(monkeypatch), _solver(monkeypatch)
    calls, state = [], {}

    def model(body):
        calls.append(body)
        index = len(calls)
        if index == 1:
            return reply(calls=[tool("inline", "run_solver", {
                "problem": PROBLEM, "solver_id": DE, "evaluation_limit": 500,
            })])
        if index == 2:
            inline = result_of(body, "inline")
            assert inline["status"] == "succeeded", inline
            state["implicit_ref"] = inline["data"]["problem_ref"]
            return _profile_call("implicit_probe", state["implicit_ref"])
        if index == 3:
            probe = result_of(body, "implicit_probe")
            state["implicit_result"] = probe
            if probe["status"] != "rejected":
                return _final()
            with engine.repo.connect() as conn:
                job = db.get_job(conn, job_id)
                state["after_rejection"] = (
                    job["active_problem_ref"], job.get("profile_sampling"), job["ordinal"],
                    engine.usage(conn, job)["known_objective_evaluations"],
                    tuple(_read_invocation(conn, job_id, "implicit_probe")),
                )
            return reply(calls=[tool("registered", "register_problem", {"problem": PROBLEM})])
        if index == 4:
            state["active_ref"] = result_of(body, "registered")["data"]["problem_ref"]
            return _profile_call("active_probe", state["active_ref"])
        if index == 5:
            profile = result_of(body, "active_probe")
            assert profile["status"] == "succeeded", profile
            state["profile_ref"] = profile["data"]["profile_ref"]
            return _profile_call("reuse", state["active_ref"])
        assert index == 6
        reused = result_of(body, "reuse")
        assert reused["status"] == "succeeded", reused
        assert reused["data"]["profile_ref"] == state["profile_ref"]
        assert reused["data"]["reused"] and reused["data"]["new_objective_evaluations"] == 0
        return _final()

    engine, client = setup(tmp_path, model)
    _, default, alternate = _catalog(engine)
    job_id = start(client, "حل مستقیم و سپس تحلیل نسخهٔ ثبت‌شده", configuration_policy="ela_de_v1",
                   budget_overrides={"objective_evaluations": 1501})
    assert engine.run_one()
    probe = state["implicit_result"]
    assert probe["status"] == "rejected", (
        probe["status"], probe.get("usage"), [stage.phase for stage in stages],
    )
    assert probe["error"]["code"] == "ACTIVE_PROBLEM_REQUIRED"
    assert probe["error"]["details"]["field_path"] == "problem_ref"
    assert "register_problem" in probe["error"]["details"]["repair_hint"]
    assert state["after_rejection"] == (None, None, 1, 500, ("rejected", 0.0, None))
    assert state["active_ref"] != state["implicit_ref"]
    assert [stage.phase for stage in stages] == ["preflight", "profile"]
    assert all(stage.revision.problem_id == state["active_ref"] for stage in stages)
    assert len(solves) == 1 and solves[0].config_id == default

    reopened, reader = setup(tmp_path, lambda _: pytest.fail("Reopening dispatched an unexpected model call"), init=False)
    report = checked(reader.get(f"/agent/jobs/{job_id}/report"))
    assert report["termination_reason"] == "final_answer"
    assert report["usage"]["known_profile_objective_evaluations"] == 500
    assert report["usage"]["known_objective_evaluations"] == 1000
    with reopened.repo.connect() as conn:
        job = db.get_job(conn, job_id)
        args = {"problem_ref": state["active_ref"], "profile_ref": state["profile_ref"],
                "solver_id": DE, "config_id": alternate}
        proposed, reused = ela.prepare_sampling(conn, job, args, reopened.executor.artifact_path)
        assert proposed == {} and reused["profile_ref"] == state["profile_ref"]
        assert reused["new_objective_evaluations"] == 0
        binding = bind_catalog_configuration(args, reopened.repo.data_dir, connection=conn)
        attributed = ela.bind_recommendation(conn, job, args, binding, reopened.executor.artifact_path)
        decision = report["facts"]["configuration_decision"]
        assert attributed == {"profile_ref": state["profile_ref"], "problem_ref": state["active_ref"],
                              "problem_revision": 2, "decision_sha256": decision["sha256"]}
    assert len(calls) == 6 and len(stages) == 2 and len(solves) == 1


def test_p2_fix_rejects_stale_registered_and_foreign_profile_references(tmp_path, monkeypatch):
    stages = _sample(monkeypatch)
    calls, references = [], {}

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[
                tool(call_id, "profile_problem", {"problem_ref": references[call_id]})
                for call_id in ("stale", "foreign")
            ])
        for call_id, code in (("stale", "MODEL_REVISION_CONFLICT"), ("foreign", "INVALID_REFERENCE")):
            result = result_of(body, call_id)
            assert result["status"] == "rejected" and result["error"]["code"] == code, result
        return _final()

    engine, client = setup(tmp_path, model)
    job_id = start(client, "نسخهٔ فعال را حفظ کن", configuration_policy="ela_de_v1")
    foreign_id = start(client, "کار دیگر", configuration_policy="ela_de_v1")

    def register(identity, problem, supersedes=None):
        with engine.repo.transaction() as conn:
            result = register_problem(
                conn, db.get_job(conn, identity), AgentProblem.model_validate(problem).model_dump(mode="json"),
                supersedes, {"invocation_id": str(uuid4())}, engine.executor.artifact_path,
            )
        return result["problem_ref"]

    references["stale"] = register(job_id, PROBLEM)
    references["foreign"] = register(foreign_id, PROBLEM)
    revised = {**PROBLEM, "objectives": [{"name": "f", "sense": "minimize", "expression": "x*y+1"}]}
    active = register(job_id, revised, references["stale"])
    assert engine.run_one()
    assert checked(client.get(f"/agent/jobs/{job_id}/report"))["termination_reason"] == "final_answer"
    with engine.repo.connect() as conn:
        job = db.get_job(conn, job_id)
        assert job["active_problem_ref"] == active and "profile_sampling" not in job
        assert job["ordinal"] == engine.usage(conn, job)["known_objective_evaluations"] == 0
        assert all(tuple(_read_invocation(conn, job_id, call_id)) == ("rejected", 0.0, None)
                   for call_id in references)
    assert not stages and len(calls) == 2
