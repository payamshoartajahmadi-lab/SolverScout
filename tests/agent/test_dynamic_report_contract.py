from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.contracts import Final
from p_mc_optimizer.agent.report import check_final, snapshot

import pytest

from test_engine import checked, setup, start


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


@pytest.mark.parametrize("origin", ("registered_legacy", "registered_historical_lp", "registered_recorded", "generated"))
def test_saved_report_exports_enrich_display_with_recorded_evidence_only(tmp_path, origin):
    engine, client = setup(tmp_path, lambda _: pytest.fail("opening an archive must not send a model request"))
    identity = start(client, "آزمون دانلود گزارش")
    archive = {
        "job_id": identity, "status": "completed", "termination_reason": "final_answer",
        "narrative_origin": "deterministic_fallback", "answer_markdown": "شاهد ذخیره‌شده",
        "usage": {"evaluation_coverage": "partial", "known_objective_evaluations": 0},
    }
    generated = origin == "generated"
    run = {"ref": "run", "kind": "run", "candidate_refs": ["candidate"], "problem_ref": "model",
           "status": "succeeded", "reported_objective_values": [17 if generated else 160]}
    if generated:
        run.update(solver_id="python.generated", solver_metadata={"name": "finite enumeration", "library": "stdlib"},
                   backend="local_process", trusted=False)
        steps = [{"tool": name, "status": "succeeded", "usage": {"observed_evaluator_calls": count}}
                 for name, count in (("run_python", 9), ("verify_solution", 1))]
    else:
        run.update(solver_id="scipy.milp.highs", trusted=True, optimality_status="solver_reported_optimal")
        if origin == "registered_recorded":
            run.update(solver_version="1.16.3", parameters={"presolve": False}, objective_bound=160.0,
                       mip_gap=0.0, nodes=1)
        if origin == "registered_historical_lp":
            run.update(solver_id="scipy.linprog.highs", objective_bound=0.0, mip_gap=0.0, nodes=0)
        steps = []
    archive["facts"] = {
        "problem_ref": "model", "records": [run], "steps": steps,
        "presentation": {"representation": "agent.executable_problem/1" if generated else "agent.problem/1",
                         "presented_candidate_ref": "candidate", "validation_label_fa": "بررسی شد",
                         "optimality_evidence": "generated_program_report" if generated else "registered_solver_report",
                         "candidate_statuses": [{"candidate_ref": "candidate", "optimality_evidence": "none"}],
                         "methods": [{"ref": "run", "name": run["solver_id"]}]},
    }
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, identity)
        db.update_job(conn, {**job, "status": "completed", "report": archive})
        original = conn.execute("SELECT document FROM agent_jobs WHERE id=?", (identity,)).fetchone()[0]

    route = f"/agent/jobs/{identity}/report"
    report = checked(client.get(route))
    html = client.get(route + "?format=html").text
    assert report["facts"]["records"] == archive["facts"]["records"]
    assert report["usage"] == archive["usage"]
    presentation = report["facts"]["presentation"]
    assert presentation["usage"]["total_objective_evaluations"] is None
    method, = presentation["methods"]
    assert method["solve_code_sha256"] is method["helper_version"] is method["runtime_fingerprint"] is None
    assert ("historical_lp_metadata" in method) == (origin == "registered_historical_lp")
    assert ("محدودیت فرادادهٔ تاریخی" in html) == (origin == "registered_historical_lp")
    if generated:
        assert (method["name"], method["library"], method["method_origin"], method["execution_path"]) == (
            "finite enumeration", "stdlib", "generated_program", "python.generated",
        )
        assert presentation["usage"]["observed_solve_callbacks"] == 9
        assert presentation["usage"]["observed_verification_callbacks"] == 1
        assert all(value in html for value in ("finite enumeration", "stdlib", "منشأ نام و کتابخانه", "نامعلوم"))
    else:
        assert presentation["optimality_evidence"] == presentation["candidate_statuses"][0]["optimality_evidence"]
        assert presentation["optimality_evidence"] == "registered_solver_report"
        if origin == "registered_recorded":
            assert method["solver_version"] == "1.16.3" and method["parameters"] == {"presolve": False}
            assert all(value in html for value in ("نسخهٔ کتابخانهٔ حل‌گر", "1.16.3", "پارامترهای مؤثر", "presolve"))
        else:
            assert "solver_version" not in method and "parameters" not in method
            assert "پارامترهای مؤثر" not in html
    with engine.repo.connect() as conn:
        assert conn.execute("SELECT document FROM agent_jobs WHERE id=?", (identity,)).fetchone()[0] == original
