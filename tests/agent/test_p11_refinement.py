"""P11-06/07 replay stored synthetic points. No provider, worker or objective calls."""
import json
import os
from pathlib import Path

import pytest

from p_mc_optimizer.agent import adaptive_binding as binding, adaptive_execution as ae, routing_records, storage as db
from p_mc_optimizer.agent.problems.scipy_solver import SLSQP
from p_mc_optimizer.agent.report import check_final
from p_mc_optimizer.agent.report_sections import render_adaptive_execution
from test_engine import checked, setup
from test_p7_binding import _fields, _final, _fixture, _model, _no_provider, _payload, _stage, _verify


def _request(candidate):
    return {"solver_id": SLSQP, "parameters": {},
            "adaptive_stage": {"phase": "refinement", "source_candidate_ref": candidate["ref"]}}


def _main(conn, job):
    model = _model(conn, job)
    plan, run, point = _stage(conn, job, model, "main", values={"a": 2., "z": 1.}, score=5.)
    check = _verify(conn, job, model, run, point, 5.)
    source = binding.prepare_refinement(conn, job, model, _request(point), plan)
    assert source["source_verification_ref"] == check and source["source_candidate_sha256"] == point["sha256"]
    assert source["variable_order"] == ["z", "a"] and source["x0"] == [1., 2.]
    return model, plan, run, point, check, source


def _export(case, report):
    if folder := os.environ.get("P11_CONTROL_OUTPUT"):
        path = Path(folder)
        path.mkdir(parents=True, exist_ok=True)
        sample = {"data_kind": "synthetic_contract", "status": report["status"],
                  "termination_reason": report["termination_reason"],
                  "real_usage": {"worker_calls": 0, "api_calls": 0, "objective_evaluations": 0},
                  "facts": {key: report["facts"][key] for key in ("execution_trace", "result_binding")}}
        (path / f"refinement-{case}.json").write_text(
            json.dumps(sample, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n", encoding="utf-8")


@pytest.mark.parametrize("case,values,score,reason", [
    ("better", {"z": 1., "a": 0.}, 1., "REFINEMENT_IMPROVED"),
    ("equal", {"z": 2., "a": 1.}, 5., "PREVIOUS_NOT_WORSE"),
    ("worse", {"z": 2., "a": 2.}, 8., "PREVIOUS_NOT_WORSE"),
    ("invalid", {"z": 0., "a": 0.}, 0., "REFINEMENT_UNVERIFIED"),
])
def test_p11_06_only_a_verified_improvement_changes_the_source(tmp_path, case, values, score, reason):
    engine, client, identity = _fixture(tmp_path)
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, identity)
        model, main, run, point, check, source = _main(conn, job)
        previous = binding.result_binding(conn, job, model)[0]["selected"]
        refined, newer, other = _stage(conn, job, model, "refinement", values=values, score=score,
                                       prior=main, source=source)
        # Even the lower reported value must have no effect until independently checked.
        assert binding.result_binding(conn, job, model)[0]["selected"] == previous
        second = _verify(conn, job, model, newer, other, score, valid=case != "invalid")
        result, _, verified = binding.result_binding(conn, job, model)
        assert result["previous"] == previous and result["refinement_decision"] == reason
        assert len(verified) == (1 if case == "invalid" else 2)
        best = result["selected"]
        if case == "better":
            assert best == result["refinement"] and best != previous
            assert best["plan_ref"] == refined["ref"] and best["run_sha256"] == newer["sha256"]
            assert best["candidate_sha256"] == other["sha256"] and best["verification_ref"] == second
        else:
            assert best == previous and best["candidate_ref"] == point["ref"]
        final = _final(model, newer, second) if case == "better" else _final(model, run, check)
        check_final(conn, identity, final, require_verification=True)
        if case in {"equal", "worse"}:
            with pytest.raises(db.RefError) as error:
                check_final(conn, identity, _final(model, newer, second), require_verification=True)
            assert error.value.code == "P7_BEST_RESULT_REQUIRED"
        engine.finish(conn, job, "completed", "final_answer", final)
    report = checked(client.get(f"/agent/jobs/{identity}/report"))
    assert report["facts"]["result_binding"] == result
    assert report["usage"]["model_calls"] == report["usage"]["live_api_attempts"] == 0
    if case == "better":
        _export(case, report)


@pytest.mark.parametrize("case", ["wrong_order", "out_of_bounds", "invalid_check"])
def test_p11_06_no_refinement_from_invalid_source_even_with_matching_hashes(tmp_path, case):
    engine, _, identity = _fixture(tmp_path)
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, identity)
        model = _model(conn, job)
        values = {"z": 6. if case == "out_of_bounds" else 1., "a": 2.}
        main, run, point = _stage(conn, job, model, "main", values=values, score=5.)
        if case == "wrong_order":
            changed = {**_payload(point), "variable_order": ["a", "z"]}
            conn.execute("UPDATE agent_refs SET payload=?, digest=? WHERE ref=?",
                         (db.dump(changed), db.digest(changed), point["ref"]))
            point = db.get_ref(conn, identity, point["ref"], {"candidate"})
        # The check refers to the current (possibly reordered) point, not a stale hash.
        _verify(conn, job, model, run, point, 5., valid=case != "invalid_check")
        assert binding.result_binding(conn, job, model)[0]["selected"] is None
        with pytest.raises(db.RefError) as error:
            binding.prepare_refinement(conn, job, model, _request(point), main)
        assert error.value.code == "P7_REFINEMENT_SOURCE_INVALID"


def _reserve_interrupted(conn, job, model, main, source):
    identity, invocation = job["job_id"], db.new_id()
    card = {"solver_id": SLSQP, "version": "1.16.3", "evaluation_accounting": "metered"}
    route = routing_records.record_decision(conn, job, model, invocation_id=invocation, decision="dispatch",
                                           classification={"family": "bounded_continuous", "eligible": [card]},
                                           proposed=card)
    conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 (invocation, identity, "fixture", "refine", "run_solver", "{}", "reserved", 2, 0, None, "fixture"))
    plan = {"schema_version": "execution_plan.v1", "job_id": identity, "phase": "refinement",
            **_fields(model), "invocation_id": invocation, "evaluation_contract": binding.evaluation_contract(model),
            "routing_decision_ref": route, "routing_decision_sha256": db.get_ref(conn, identity, route, {"routing_decision"})["sha256"],
            "chosen": card, "quota": 32, "seconds": 2, "seed": 1405, "input_binding": source,
            "prior_plan_ref": main["ref"], "prior_plan_sha256": main["sha256"]}
    return ae._store_plan(conn, job, ae._row(conn, identity, invocation), plan)


def test_p11_06_07_recover_ambiguous_refinement_without_dispatch(tmp_path):
    engine, client, identity = _fixture(tmp_path)
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, identity)
        job["status"] = "running"
        model, main, run, _, check, source = _main(conn, job)
        best = binding.result_binding(conn, job, model)[0]["selected"]
        reserved = _reserve_interrupted(conn, job, model, main, source)
        before = ae.ledger(conn, job)
        assert before["reserved_fe"] == 32 and before["unknown_fe_charged"] == 0
    # Crash just after reservation. Use the actual restart path, without dispatching a tool.
    engine.recover()
    endpoint = f"/agent/jobs/{identity}/report"
    report = checked(client.get(endpoint))
    html = client.get(endpoint + "?format=html").text
    assert report["status"] == "interrupted" and report["termination_reason"] == "tool_outcome_unknown"
    assert report["usage"]["model_calls"] == report["usage"]["live_api_attempts"] == 0
    facts = report["facts"]
    trace = facts["execution_trace"]
    book = trace["ledger"]
    assert book["coverage"] == "partial" and book["total_fe"] is None
    assert book["known_fe"] == before["known_fe"] == 33 and book["free_fe"] == before["free_fe"]
    assert book["reserved_fe"] == 0 and book["unknown_fe_charged"] == 32
    assert book["unresolved"] == [reserved["invocation_id"]]
    with pytest.raises(db.RefError) as error:
        ae._budget_guard(book, fe=1, seconds=1, verify_fe=1, verify_seconds=10, tools=1, models=2)
    assert error.value.code == "P7_RESERVATION_CONFLICT"
    assert facts["result_binding"]["selected"] == best and facts["selected"]["run"]["ref"] == run["ref"]
    assert facts["result_binding"]["refinement_decision"] == "REFINEMENT_UNVERIFIED"
    outcome, = [r for r in trace["outcomes"] if r["plan_ref"] == reserved["ref"]]
    assert not outcome["settled"] and outcome["status"] == "outcome_unknown" and outcome["run_ref"] is None
    section = render_adaptive_execution(facts)
    assert section in html and run["ref"] in section and check in section and best["candidate_ref"] in section
    restarted, reopened = setup(tmp_path, _no_provider, init=False)
    restarted.recover()
    assert checked(reopened.get(endpoint)) == report and reopened.get(endpoint + "?format=html").text == html
    with restarted.repo.connect() as conn:
        job = db.get_job(conn, identity)
        assert binding.execution_trace(conn, job) == trace
        assert binding.result_binding(conn, job, model)[0] == facts["result_binding"]
        assert db.refs(conn, identity, "run") == [run]
        assert len(trace["plans"]) == len(trace["outcomes"]) == book["tool_used"] == 3
    _export("interrupted", report)
