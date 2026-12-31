"""Saved assistant evidence. The SQLite inputs here contain only synthetic records."""

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.assistant import _job_evidence, _selection_evidence
from p_mc_optimizer.agent.workspace_read import presentation_from_report
from scripts import p11_replay as scenario


@pytest.mark.parametrize("kind", ["run", "verification"])
def test_assistant_excludes_changed_content_without_losing_other_stages(kind):
    facts = scenario.read_case(scenario.policy(), pilots=True)
    records = [row for row in facts["records"] if row["kind"] == kind]
    if kind == "run":
        # This pilot is independent of the selected main run.
        records[0].update(solver_id="invalid-method", reported_objective_values=[-123])
        index = 0
    else:
        records[0].update(verification_status="invalid-status")
        index = -1
    before = db.dump(facts)
    selection = _selection_evidence(facts, scenario.JOB)
    assert db.dump(facts) == before
    assert kind not in selection["stages"][index]
    assert "invalid-" not in db.dump(selection)
    assert selection["stages"][index]["usage"]["objective_evaluations"] == (500 if kind == "run" else 1)
    assert selection["stages"][-2]["run"]["solver_id"] == scenario.DE
    if kind == "run":
        assert selection["result"]["selected"]["objective_value"] == 99.1
    else:
        assert not selection.get("result", {}).get("selected")


@pytest.mark.parametrize("source", ["plan", "outcome", "unsettled", "other_problem", "other_plan", "step"])
def test_assistant_requires_the_settled_chain_for_the_current_invocation(source):
    facts = scenario.read_case(scenario.policy())
    trace = facts["execution_trace"]
    plan, outcome = trace["plans"][0], trace["outcomes"][0]
    run = next(row for row in facts["records"] if row["kind"] == "run")
    if source == "plan":
        plan["quota"] += 1
    elif source == "outcome":
        outcome["usage"]["objective_evaluations"] += 1
    elif source == "unsettled":
        outcome.update(settled=False, status="outcome_unknown")
    elif source == "step":
        facts["steps"] = [dict(invocation_id=run["invocation_id"], tool="run_solver", status="failed")]
    else:
        # Even intact digests cannot make a run from a different revision or plan eligible.
        if source == "other_problem":
            run["problem_revision"] += 1
        else:
            run["execution_plan_ref"] = "other"
        for record in [run, outcome]:
            record["sha256"] = db.digest({k: v for k, v in record.items() if k not in {"kind", "ref", "sha256"}})
            if record is run:
                outcome["run_sha256"] = record["sha256"]
    selection = _selection_evidence(facts, scenario.JOB)
    assert not any(stage.get("run") for stage in selection.get("stages", []))
    assert not selection.get("result", {}).get("selected")


def test_assistant_cannot_reintroduce_damaged_run_via_answer_presentation():
    with scenario.fixture() as conn:
        job = db.get_job(conn, scenario.JOB)
        facts = scenario.read_case(scenario.policy())
        facts["workspace"] = {"submitted": {"text": "synthetic", "files": []}}
        next(r for r in facts["records"] if r["kind"] == "run").update(solver_id="invalid-method")
        job["report"] = dict(job_id=scenario.JOB, termination_reason="final_answer", narrative_origin="llm",
                             answer_markdown="synthetic", facts=facts,
                             usage=dict(evaluation_coverage="complete", known_objective_evaluations=301))
        db.update_job(conn, job)
        state = _job_evidence(conn, scenario.JOB)
        assert "invalid-method" not in db.dump(state)
        assert state["usage"]["total_objective_evaluations"] == 301
        assert not state.get("method")


def test_selected_copy_cannot_change_the_identity_of_the_verified_stage():
    facts = scenario.read_case(scenario.policy())
    for row in (facts["selected"], facts["result_binding"]["selected"]):
        row.update(phase="refinement", plan_ref="unrelated")
    info = _selection_evidence(facts, scenario.JOB)
    assert not info.get("result", {}).get("selected")
    assert info["stages"][0]["run"]["solver_id"] == scenario.DE


@pytest.mark.parametrize("change", [
    "clean", "objective", "solution", "candidate", "validation", "missing_selected",
    "missing_binding", "problem", "active_ref",
])
def test_chat_checks_the_presented_copy_and_adaptive_problem_before_use(change):
    with scenario.fixture() as conn:
        job = db.get_job(conn, scenario.JOB)
        facts = scenario.read_case(scenario.policy())
        facts["workspace"] = {"submitted": {"text": "synthetic", "files": []}}
        view = facts["presentation"] = presentation_from_report(facts, {}, "final_answer")
        if change == "objective":
            view["objective_values"] = [-123]
        elif change == "solution":
            view["solution"] = {"a": 234}
        elif change == "candidate":
            view["presented_candidate_ref"] = "foreign"
        elif change == "validation":
            view["feasible"] = False
        elif change in ("missing_selected", "missing_binding"):
            if change == "missing_selected":
                facts["result_binding"].pop("selected")
            else:
                facts.pop("result_binding")
            next(r for r in facts["records"] if r["kind"] == "run").update(solver_id="invalid-method")
        elif change == "problem":
            facts["problem"]["problem"]["objectives"][0]["expression"] = "foreign_expression"
        elif change == "active_ref":
            job["active_problem_ref"] = "newer-version"
        job["report"] = dict(job_id=scenario.JOB, termination_reason="final_answer", narrative_origin="llm",
                             answer_markdown="saved answer", facts=facts,
                             usage=dict(evaluation_coverage="complete", known_objective_evaluations=301))
        db.update_job(conn, job)
        before = db.get_job(conn, scenario.JOB)
        state = _job_evidence(conn, scenario.JOB)
        assert db.get_job(conn, scenario.JOB) == before
        assert state["usage"]["total_objective_evaluations"] == 301
        if change == "clean":
            assert state["validation_status"] == "passed"
            assert state["objective_values"] == [99.1]
            assert state["solution"] == {"a": 0.0, "z": 9.91}
            return
        assert state["validation_status"] == "unavailable"
        assert not {"method", "objective_values", "solution", "narrative", "feasible"}.intersection(state)
        assert "invalid-method" not in db.dump(state)
        if change in ("problem", "active_ref"):
            assert not state.get("formulation") and not state.get("method_selection")
