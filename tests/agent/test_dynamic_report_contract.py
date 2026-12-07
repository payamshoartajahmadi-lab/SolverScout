from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.contracts import Final
from p_mc_optimizer.agent.report import check_final, snapshot

import pytest

from test_engine import setup, start


def _records(conn, job):
    model = db.add_ref(conn, job, "problem", {"problem": {
        "schema_version": "agent.executable_problem/1",
        "objectives": [{"name": "cost", "sense": "minimize"}],
    }, "revision": 1})
    candidates = [
        db.add_ref(conn, job, "candidate", {"problem_ref": model, "solution": {"q": index}})
        for index in range(3)
    ]
    run = db.add_ref(conn, job, "run", {"problem_ref": model, "candidate_refs": candidates})
    verification = db.add_ref(conn, job, "verification", {
        "problem_ref": model, "target_ref": run, "candidate_refs": candidates,
        "candidates": [{"candidate_ref": ref, "validation_status": state, "feasible": state == "passed",
                        "verification_level": "generated_evaluator", "objective_values": [cost]}
                       for ref, state, cost in zip(candidates, ("failed", "passed", "passed"), (0, 2, 2), strict=True)],
    })
    return model, run, candidates, verification


def test_final_requires_pass_for_explicit_candidate_and_stable_tie(tmp_path):
    engine, client = setup(tmp_path, lambda _: pytest.fail("test must not send a model request"))
    job_id = start(client, "آزمون قرارداد")
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, job_id)
        job.update(status="completed", termination_reason="final_answer")
        model, run, candidates, verification = _records(conn, job_id)
        fields = {"kind": "final", "answer_type": "computed_result", "answer_markdown": "جواب",
                  "problem_ref": model, "result_refs": [run], "verification_refs": [verification]}
        for refs, verifications in (([run, candidates[0]], [verification]), ([run], [])):
            final = Final.model_validate(fields | {"result_refs": refs, "verification_refs": verifications})
            with pytest.raises(db.RefError) as error:
                check_final(conn, job_id, final, require_verification=True)
            assert error.value.code == "VERIFICATION_REQUIRED"
            assert error.value.details["field_path"] == "verification_refs"

        final = Final.model_validate(fields)
        check_final(conn, job_id, final, require_verification=True)
        answer = snapshot(conn, job, {"model_calls": 0}, final)["facts"]["presentation"]
        assert answer["presented_candidate_ref"] == candidates[1]
        assert answer["validation_status"] == "passed"
        assert answer["verification_level"] == "generated_evaluator"
        assert answer["optimality_evidence"] == "none"
        assert "درستی معنایی" in answer["verification_limit_fa"]
        assert answer["solution"] == {"q": 1}
        final = Final.model_validate(fields | {"answer_type": "partial_result", "result_refs": [candidates[0]]})
        check_final(conn, job_id, final, require_verification=True)
        answer = snapshot(conn, job, {}, final)["facts"]["presentation"]
        assert answer["presented_candidate_ref"] is None
        assert answer["validation_status"] == "failed"

        final = Final(kind="final", answer_type="conceptual", answer_markdown="مشخصات روش")
        check_final(conn, job_id, final, require_verification=True)
        assert snapshot(conn, job, {}, final)["facts"]["presentation"]["presented_candidate_ref"] is None
