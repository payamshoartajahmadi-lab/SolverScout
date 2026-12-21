"""P5 evidence and history checks using durable fixtures, without solver or API execution."""

import json
from hashlib import sha256

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.contracts import Final
from p_mc_optimizer.agent.problems.models import AgentProblem
from p_mc_optimizer.agent.report import snapshot
from p_mc_optimizer.agent.report_sections import render_routing_decision
from p_mc_optimizer.agent.routing_records import record_decision, record_outcome, routing_decisions

from test_engine import checked, setup, start


def _no_provider(_):
    pytest.fail("routing evidence tests must not invoke a model")


def _records(conn, job):
    body = b"worker,job1\nA,2\n"
    artifact = db.add_ref(conn, job["job_id"], "artifact", {
        "name": "costs.csv", "size": len(body), "media_type": "text/csv", "storage_name": "fixture.csv",
    }, content_digest=sha256(body).hexdigest())
    model = AgentProblem.model_validate({
        "title": "تولید صحیح",
        "variables": [{"name": "x", "type": "integer", "lower": 0, "upper": 2}],
        "objectives": [{"name": "f", "sense": "maximize", "expression": "3*x"}],
        "constraints": [{"name": "c", "lhs": "x", "relation": "le", "rhs": "2"}],
        "data_refs": [artifact],
    }).model_dump(mode="json")
    ref = db.add_ref(conn, job["job_id"], "problem", {"problem": model, "revision": 1}, content_digest=db.digest(model))
    card = {"solver_id": "scipy.milp.highs", "version": "fixture-version", "parameter_schema": {},
            "evaluation_accounting": "unmetered", "verification_support": ["expression"], "reason_codes": []}
    denied = {"solver_id": "scipy.linprog.highs", "version": "fixture-version",
              "reason_codes": ["UNSUPPORTED_DECISION_TYPE"]}
    classification = {"family": "mixed_integer_linear",
                      "evidence": {"variable_type_counts": {"integer": 1}, "affine_objectives": True,
                                   "affine_constraints": True},
                      "eligible": [card], "excluded": [denied],
                      "recommended": card, "reason_codes": []}
    decision = record_decision(conn, job, {"ref": ref}, classification=classification, decision="dispatch",
                               proposed=card, invocation_id="solve", remaining={"compute_seconds": 10})
    return ref, artifact, decision, classification


def _run(conn, job_id, model_ref):
    candidate = db.add_ref(conn, job_id, "candidate", {
        "problem_ref": model_ref, "invocation_id": "solve", "values": {"x": 2},
        "reported_objective_values": [6.0], "origin": "registered_solver",
    })
    run = db.add_ref(conn, job_id, "run", {
        "problem_ref": model_ref, "invocation_id": "solve", "solver_id": "scipy.milp.highs",
        "solver_version": "fixture-version", "parameters": {"presolve": False},
        "backend_status": "optimal", "optimality_status": "solver_reported_optimal",
        "candidate_refs": [candidate], "status": "succeeded", "trusted": True,
        "reported_objective_values": [6.0], "origin": "registered_solver",
        "usage": {"objective_evaluations": None, "evaluation_accounting": "unmetered"},
    })
    result = {"tool": "run_solver", "status": "succeeded", "data": {"run_ref": run},
              "usage": {"objective_evaluations": None, "evaluation_accounting": "unmetered",
                        "compute_seconds": 0.1}}
    outcome = record_outcome(conn, job_id, "solve", result)
    assert record_outcome(conn, job_id, "solve", {**result, "usage": {"elapsed_seconds": 0.2}}) == outcome
    return candidate, run


def _verify(conn, job_id, model_ref, candidate, run, *, invocation="verify", candidate_sha=None):
    original = db.get_ref(conn, job_id, candidate, {"candidate"})
    verification = db.add_ref(conn, job_id, "verification", {
        "problem_ref": model_ref, "invocation_id": invocation, "target_ref": run,
        "candidate_refs": [candidate], "verification_status": "verified_feasible",
        "candidates": [{"candidate_ref": candidate, "candidate_sha256": candidate_sha or original["sha256"],
                        "status": "verified_feasible", "validation_status": "passed",
                        "verification_level": "registered_expression", "feasible": True,
                        "objective_values": [6.0]}],
    })
    result = {"tool": "verify_solution", "status": "succeeded", "data": {"verification_ref": verification},
              "usage": {"objective_evaluations": 1, "evaluation_accounting": "metered"}}
    outcome = record_outcome(conn, job_id, invocation, result)
    return verification, outcome


def test_p5_12_saved_routing_records_match_ui_html_and_json_after_restart(tmp_path):
    engine, client = setup(tmp_path / "workspace", _no_provider)
    identity = start(client, "مدل صحیح را بررسی کن.")
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, identity)
        ref, artifact, decision, classification = _records(conn, job)
        before = db.get_ref(conn, identity, decision, {"routing_decision"})
        assert record_decision(conn, job, {"ref": ref}, classification={"family": "unknown"},
                               decision="rejected", invocation_id="solve") == decision
        assert before["input_bindings"][0]["artifact_ref"] == artifact
        assert before["input_bindings"][0]["snapshot_sha256"] == db.get_ref(conn, identity, artifact, {"artifact"})["sha256"]
        assert before["problem_sha256"] == db.get_ref(conn, identity, ref, {"problem"})["sha256"]
        assert before["environment_fingerprint"] == job["runtime_environment"]["fingerprint"]
        assert before["proposed"]["solver_id"] == classification["recommended"]["solver_id"]
        assert not {"actual", "run_ref", "candidate_refs", "verification_ref", "usage"}.intersection(before)

        candidate, run = _run(conn, identity, ref)
        verification, outcome = _verify(conn, identity, ref, candidate, run)
        assert outcome
        assert db.get_ref(conn, identity, decision, {"routing_decision"}) == before
        saved = routing_decisions(conn, identity)
        assert len(saved["decisions"]) == 1 and len(saved["outcomes"]) == 2
        dispatch, check = saved["outcomes"]
        assert dispatch["decision_sha256"] == check["decision_sha256"] == before["sha256"]
        assert dispatch["actual"]["parameters"] == {"presolve": False}
        assert dispatch["run_ref"] == run and dispatch["candidate_refs"] == [candidate]
        assert check["verification_ref"] == verification and check["checks"][0]["candidate_ref"] == candidate

        final = Final(kind="final", answer_type="computed_result", answer_markdown="نمونهٔ ذخیره‌شده",
                      problem_ref=ref, result_refs=[run], verification_refs=[verification])
        job.update(status="completed", termination_reason="final_answer")
        job["report"] = snapshot(conn, job, engine.usage(conn, job), final)
        db.update_job(conn, job)
        assert job["report"]["facts"]["routing_decision"] == saved
        original = conn.execute("SELECT document FROM agent_jobs WHERE id=?", (identity,)).fetchone()[0]

    route = f"/agent/jobs/{identity}/report"
    first_json = checked(client.get(route))
    first_html = client.get(route + "?format=html").text
    restarted, reopened = setup(tmp_path / "workspace", _no_provider, init=False)
    restarted.recover()
    report = checked(reopened.get(route))
    assert report == first_json
    assert reopened.get(route + "?format=html").text == first_html
    section = render_routing_decision(report["facts"])
    assert section in first_html
    assert all(value in section for value in ("انتخاب مسیر حل", "scipy.milp.highs", "fixture-version",
                                               "scipy.linprog.highs", "presolve", verification, run))
    assert report["usage"]["live_api_attempts"] == 0
    assert report["usage"]["model_call_records"] == 0
    assert report["usage"]["tool_invocations"] == 0

    from streamlit.testing.v1 import AppTest

    archive = tmp_path / "saved.json"
    archive.write_text(json.dumps(report, ensure_ascii=False), encoding="utf-8")
    page = AppTest.from_string(
        "import json\nfrom pathlib import Path\nfrom p_mc_optimizer.ui.agent_views import answer_view\n"
        f"answer_view(json.loads(Path({str(archive)!r}).read_text(encoding='utf-8')))\n"
    ).run()
    assert not page.exception
    assert section in [element.proto.body for element in page.get("html")]
    with restarted.repo.connect() as conn:
        assert conn.execute("SELECT document FROM agent_jobs WHERE id=?", (identity,)).fetchone()[0] == original
        assert routing_decisions(conn, identity) == saved


def test_p5_routing_record_does_not_attribute_other_or_tampered_verification(tmp_path):
    engine, client = setup(tmp_path, _no_provider)
    identity = start(client, "کنترل پیوند بررسی با جواب")
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, identity)
        ref, _, decision, _ = _records(conn, job)
        candidate, run = _run(conn, identity, ref)
        unrelated = db.add_ref(conn, identity, "candidate", {"problem_ref": ref, "values": {"x": 1}})
        _, other = _verify(conn, identity, ref, unrelated, unrelated, invocation="unrelated")
        assert other is None
        _, mismatch = _verify(conn, identity, ref, candidate, run, invocation="tampered", candidate_sha="0" * 64)
        result = db.get_ref(conn, identity, mismatch, {"routing_outcome"})
        assert result["checks"] == [] and result["verification_status"] == "binding_mismatch"
        assert result["decision_ref"] == decision
        assert len(routing_decisions(conn, identity)["decisions"]) == 1


def test_p5_denied_catalog_option_preserves_exact_id_and_budget_without_run(tmp_path):
    engine, client = setup(tmp_path, _no_provider)
    identity = start(client, "سقف ارزیابی قطعی", budget_overrides={"objective_evaluations": 50})
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, identity)
        actual = {"solver_id": "mealpy:fixture:DE", "implementation_id": "mealpy:fixture:DE",
                  "config_id": "a" * 64, "catalog_hash": "b" * 64, "version": "fixture",
                  "evaluation_accounting": "metered"}
        offered = {**actual, "config_id": "c" * 64}
        ref = record_decision(conn, job, None, classification={"family": "unknown", "eligible": [actual],
                              "excluded": [], "reason_codes": []}, decision="rejected", proposed=offered,
                              invocation_id="rejected", remaining={"objective_evaluations": 50},
                              reason_codes=["CATALOG_CONFIG_NOT_FOUND"])
        record_outcome(conn, identity, "rejected", {
            "tool": "run_solver", "status": "rejected",
            "error": {"code": "CATALOG_CONFIG_NOT_FOUND"}, "usage": {"objective_evaluations": 0},
        })
        evidence = routing_decisions(conn, identity)
        row, = evidence["decisions"]
        outcome, = evidence["outcomes"]
        assert row["hard_fe"] and row["remaining_budget"]["objective_evaluations"] == 50
        assert row["eligible"][0]["config_id"] == actual["config_id"]
        assert row["proposed"]["config_id"] == offered["config_id"]
        assert row["proposed"]["implementation_id"] == offered["implementation_id"]
        assert row["proposed"]["catalog_hash"] == offered["catalog_hash"]
        assert outcome["decision_ref"] == ref and outcome["run_ref"] is None
        assert outcome["actual"] is None and outcome["usage"]["objective_evaluations"] == 0
        assert not db.refs(conn, identity, "run")


def test_assignment_report_renders_file_check_and_independent_scope():
    from p_mc_optimizer.agent.report_sections import render_assignment_check
    from p_mc_optimizer.agent.workspace_read import verification_summary

    digest = "d" * 64
    check = {
        "status": "verified_feasible", "values": {"x_0_0": 1.0}, "objective_values": [7.0],
        "domains": [{"passed": True}], "constraints": [{"passed": True}],
        "assignment_verification": {
            "status": "verified_feasible", "validation_status": "passed",
            "verification_level": "registered_assignment", "feasible": True,
            "artifact_sha256": digest, "cost_unit": "ریال",
            "objective_values": [7.0],
            "assignments": [{"row_id": "نیروی یک", "column_id": "کار سه", "cost": 7.0}],
            "checks": [{"name": "one_per_row", "passed": True}, {"name": "one_per_column", "passed": True}],
        },
    }
    summary = verification_summary(check)
    assert summary["validation_status"] == "passed" and summary["feasible"] is True
    assert summary["verification_level"] == "expression_and_assignment_file"
    assert summary["optimality_evidence"] == "none"
    section = render_assignment_check(check)
    assert all(value in section for value in (digest, "نیروی یک", "کار سه", "7.0", "ریال",
                                              "دقیقاً یک تخصیص در هر سطر", "دقیقاً یک تخصیص در هر ستون"))
    check["assignment_verification"]["feasible"] = False
    check["status"] = "invalid_candidate"
    assert verification_summary(check)["feasible"] is False


def _global_result(conn, job_id, problem_ref, invocation, *, solver="scipy.milp.highs",
                   gap=0.0, status="succeeded", backend="optimal", optimality="solver_reported_optimal",
                   trusted=True, candidate_invocation=None, objective=6.0):
    run_ref = db.new_id()
    candidate = db.add_ref(conn, job_id, "candidate", {
        "problem_ref": problem_ref, "invocation_id": candidate_invocation or invocation,
        "run_ref": run_ref, "values": {"x": 2}, "reported_objective_values": [objective],
    })
    db.add_ref(conn, job_id, "run", {
        "problem_ref": problem_ref, "invocation_id": invocation, "solver_id": solver,
        "solver_version": "fixture-version", "mip_gap": gap, "backend_status": backend,
        "optimality_status": optimality, "candidate_refs": [candidate], "status": status,
        "trusted": trusted, "origin": "registered_solver",
    }, identity=run_ref)
    verification = db.add_ref(conn, job_id, "verification", {
        "problem_ref": problem_ref, "target_ref": run_ref, "candidate_refs": [candidate],
        "candidates": [{"candidate_ref": candidate, "status": "verified_feasible",
                        "validation_status": "passed", "verification_level": "registered_expression",
                        "feasible": True, "objective_values": [objective]}],
    })
    return candidate, run_ref, verification


def _global_model(conn, job, *, requirement="global_optimality_required"):
    model = AgentProblem.model_validate({
        "title": "نمونهٔ صحیح", "variables": [{"name": "x", "type": "integer", "lower": 0, "upper": 2}],
        "objectives": [{"name": "f", "sense": "maximize", "expression": "3*x"}],
    }).model_dump(mode="json")
    ref = db.add_ref(conn, job["job_id"], "problem", {"problem": model, "revision": 1,
                     "routing_requirement": requirement}, content_digest=db.digest(model))
    job["active_problem_ref"] = ref
    db.update_job(conn, job)
    return ref


def test_global_optimality_final_requires_exact_verified_run_not_merely_feasible(tmp_path):
    from p_mc_optimizer.agent.report import check_final

    engine, client = setup(tmp_path, _no_provider)
    identity = start(client, "تضمین بهینگی لازم است")
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, identity)
        ref = _global_model(conn, job)
        certified = _global_result(conn, identity, ref, "exact")
        failures = [
            _global_result(conn, identity, ref, "nonzero-gap", gap=0.01),
            _global_result(conn, identity, ref, "unrecorded-gap", gap=None),
            _global_result(conn, identity, ref, "untrusted", trusted=False),
            _global_result(conn, identity, ref, "local", solver="scipy.minimize.slsqp", gap=None),
            _global_result(conn, identity, ref, "timeout", status="partial", backend="limit_reached",
                           optimality="not_proven", gap=None, objective=7.0),
            _global_result(conn, identity, ref, "wrong-invocation", candidate_invocation="other"),
        ]

        def final(record, answer_type="computed_result"):
            return Final(kind="final", answer_type=answer_type, answer_markdown="شاهد قرارداد",
                         problem_ref=ref, result_refs=[record[0]], verification_refs=[record[2]])

        check_final(conn, identity, final(certified))
        for record in failures:
            with pytest.raises(db.RefError) as error:
                check_final(conn, identity, final(record))
            assert error.value.code == "GLOBAL_OPTIMALITY_REQUIRED"
            check_final(conn, identity, final(record, "partial_result"))

        # The report selects the certified candidate, even if a different
        # deliberately contradictory stored fixture claims a better objective.
        mixed = Final(kind="final", answer_type="computed_result", answer_markdown="نمونهٔ قراردادی",
                      problem_ref=ref, result_refs=[certified[1], failures[4][1]],
                      verification_refs=[certified[2], failures[4][2]])
        check_final(conn, identity, mixed)
        job.update(status="completed", termination_reason="final_answer")
        report = snapshot(conn, job, engine.usage(conn, job), mixed)
        assert report["facts"]["presentation"]["presented_candidate_ref"] == certified[0]
        assert report["facts"]["presentation"]["optimality_evidence"] == "registered_solver_report"


def test_routing_summary_references_generated_metadata_without_copying_input(tmp_path):
    engine, client = setup(tmp_path, _no_provider)
    identity = start(client, "محاسبه")
    marker = "PRIVATE_EVALUATOR_SOURCE_FIXTURE"
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, identity)
        ref = _global_model(conn, job, requirement="auto")
        record_decision(conn, job, {"ref": ref}, classification={"family": "executable_general"},
                        decision="dispatch", invocation_id="python", proposed={"solver_id": "run_python"})
        db.add_ref(conn, identity, "run", {
            "problem_ref": ref, "invocation_id": "python", "solver_id": "python.generated",
            "candidate_refs": [], "solver_metadata": {"name": "fixture", "parameters": {"payload": marker}},
        })
        record_outcome(conn, identity, "python", {"tool": "run_python", "status": "succeeded", "usage": {}})
        routing = routing_decisions(conn, identity)
        assert routing["outcomes"][0]["actual"]["generated_method_metadata_recorded"] is True
        assert marker not in json.dumps(routing)
