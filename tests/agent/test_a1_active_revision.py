"""Final answers must belong to the active revision. All numerical records are synthetic."""
import sqlite3

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.contracts import AgentProblem, Final
from p_mc_optimizer.agent.formulations import register_problem
from p_mc_optimizer.agent.report import check_final, snapshot
from p_mc_optimizer.agent.workspace_read import report_view


@pytest.fixture
def job_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    job = {"job_id": "job", "status": "completed", "termination_reason": "final_answer",
           "profile": {"model": "fixture", "revision": 1}, "require_verification_for_computed_results": True}
    conn.execute("INSERT INTO agent_jobs VALUES(?,?,?)", ("job", job["status"], db.dump(job)))
    try:
        yield conn, job
    finally:
        conn.close()


def _register(conn, job, center, *, requirement="auto"):
    problem = AgentProblem.model_validate({
        "title": "Synthetic", "variables": [{"name": "x", "type": "real", "lower": 0, "upper": 3}],
        "objectives": [{"name": "f", "sense": "minimize", "expression": f"(x-{center})**2"}],
    }).model_dump(mode="json")
    register_problem(conn, job, problem, job.get("active_problem_ref"), {"invocation_id": db.new_id()}, None,
                     routing_requirement=requirement)
    return job["active_problem_ref"]


def _answer(conn, problem, center):
    candidate = db.add_ref(conn, "job", "candidate", {"problem_ref": problem, "values": {"x": center}})
    run = db.add_ref(conn, "job", "run", {"problem_ref": problem, "candidate_refs": [candidate]})
    check = db.add_ref(conn, "job", "verification", {
        "problem_ref": problem, "target_ref": run, "candidate_refs": [candidate],
        "candidates": [{"candidate_ref": candidate, "status": "verified_feasible", "objective_values": [0.]}],
    })
    return Final(kind="final", answer_type="computed_result", answer_markdown="fixture",
                 problem_ref=problem, result_refs=[run], verification_refs=[check])


@pytest.mark.parametrize("answer_type", ["computed_result", "partial_result", "conceptual"])
@pytest.mark.parametrize("policy", ["off", "adaptive_v1"])
def test_direct_answer_rejects_consistent_superseded_evidence(job_db, policy, answer_type):
    conn, job = job_db
    job["execution_policy"] = policy
    old = _answer(conn, _register(conn, job, 1), 1)
    check_final(conn, "job", old, require_verification=True)
    current = _answer(conn, _register(conn, job, 2), 2)
    check_final(conn, "job", current, require_verification=True)
    with pytest.raises(db.RefError) as error:
        check_final(conn, "job", old.model_copy(update={"answer_type": answer_type}), require_verification=True)
    assert error.value.code == "FINAL_REVISION_MISMATCH"
    assert error.value.details["field_path"] == "problem_ref"
    assert error.value.details["expected"] == current.problem_ref


def test_new_report_preserves_active_revision_and_historical_view(job_db):
    conn, job = job_db
    old = _answer(conn, _register(conn, job, 1), 1)
    archive = snapshot(conn, job, {}, old)
    active = _register(conn, job, 2)
    for kind in ("conceptual", "partial_result"):
        answer = Final(kind="final", answer_type=kind, answer_markdown="fixture")
        check_final(conn, "job", answer, require_verification=True)
        assert snapshot(conn, job, {}, answer)["facts"]["problem_ref"] == active
    for final in (None, old):
        facts = snapshot(conn, job, {}, final)["facts"]
        assert facts["problem_ref"] == facts["workspace"]["active_problem_ref"] == active
        assert facts["selected"] is None
        assert facts["presentation"]["presented_candidate_ref"] is None
    assert report_view(archive)["facts"]["presentation"]["solution"] == {"x": 1}


def test_inline_legacy_problem_without_active_ref_is_supported(job_db):
    conn, job = job_db
    ref = db.add_ref(conn, "job", "problem", {"revision": 1, "problem": {"objectives": [{"sense": "minimize"}]}})
    final = _answer(conn, ref, 1)
    check_final(conn, "job", final, require_verification=True)
    assert snapshot(conn, job, {}, final)["facts"]["problem_ref"] == ref


def test_adaptive_revision_diagnostic_preserved(job_db):
    conn, job = job_db
    job["execution_policy"] = "adaptive_v1"
    old = _answer(conn, _register(conn, job, 1), 1)
    db.add_ref(conn, "job", "execution_plan", {"phase": "main", "problem_ref": old.problem_ref})
    active = _register(conn, job, 2)
    with pytest.raises(db.RefError) as error:
        check_final(conn, "job", old, require_verification=True)
    assert error.value.code == "P7_FINAL_REVISION_MISMATCH"
    assert error.value.details["expected_problem_ref"] == active


def test_return_to_same_expression_does_not_restore_old_identity(job_db):
    conn, job = job_db
    old = _answer(conn, _register(conn, job, 1), 1)
    _register(conn, job, 2)
    active = _register(conn, job, 1)
    assert active != old.problem_ref
    with pytest.raises(db.RefError) as error:
        check_final(conn, "job", old)
    assert error.value.code == "FINAL_REVISION_MISMATCH"


def test_stale_answer_cannot_bypass_a_new_global_requirement(job_db):
    conn, job = job_db
    old = _answer(conn, _register(conn, job, 1), 1)
    active = _register(conn, job, 2, requirement="global_optimality_required")
    with pytest.raises(db.RefError) as error:
        check_final(conn, "job", old, require_verification=True)
    assert error.value.code == "FINAL_REVISION_MISMATCH"
    assert error.value.details["expected"] == active
