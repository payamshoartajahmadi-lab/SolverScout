"""P7 recorded-point contract probes; every solver/verification result is synthetic."""

import json
import os
from pathlib import Path

import pytest

from p_mc_optimizer.agent import adaptive_binding as binding, routing_records, storage as db
from p_mc_optimizer.agent.contracts import Final, ToolResult, ToolUsage
from p_mc_optimizer.agent.problems import AgentProblem
from p_mc_optimizer.agent.problems.scipy_solver import SLSQP
from p_mc_optimizer.agent.report import check_final, snapshot
from p_mc_optimizer.agent.report_sections import render_adaptive_execution
from test_engine import checked, setup, start


DE = "mealpy:evolutionary_based.DE:OriginalDE"


def _no_provider(_):
    pytest.fail("The recorded-point acceptance must not contact the provider")


def _model(conn, job, *, revision=1):
    payload = AgentProblem.model_validate({
        "title": "Synthetic bound-point fixture",
        "variables": [{"name": name, "type": "real", "lower": -5., "upper": 5.} for name in ("z", "a")],
        "objectives": [{"name": "f", "sense": "minimize", "expression": "z**2+a**2"}],
    }).model_dump(mode="json")
    ref = db.add_ref(conn, job["job_id"], "problem", {"problem": payload, "revision": revision,
                     "input_bindings": [], "routing_requirement": "global_approximate"}, content_digest=db.digest(payload))
    job["active_problem_ref"] = ref
    db.update_job(conn, job)
    return db.get_ref(conn, job["job_id"], ref, {"problem"})


def _fields(model):
    return {"problem_ref": model["ref"], "problem_sha256": model["sha256"], "problem_revision": model["revision"]}


def _payload(record):
    return {key: value for key, value in record.items() if key not in {"ref", "kind", "sha256"}}


def _terminal(conn, job, invocation, tool, status, data, count, plan=None):
    result = ToolResult(invocation_id=invocation, tool=tool, status=status, data=data,
                        usage=ToolUsage(objective_evaluations=count, evaluation_accounting="metered",
                                        elapsed_seconds=.1, compute_seconds=.1)).model_dump(mode="json")
    arguments = {"execution_plan_ref": plan["ref"], "execution_plan_sha256": plan["sha256"]} if plan else {}
    conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 (invocation, job["job_id"], db.new_id(), invocation, tool, db.dump(arguments), status, 0, None,
                  db.dump(result), "fixture"))
    return result


def _stage(conn, job, model, phase, *, values=None, score=None, prior=None, source=None):
    invocation = db.new_id()
    card = ({"solver_id": DE, "implementation_id": DE, "version": "3.0.3", "config_id": "d" * 64,
             "catalog_hash": "c" * 64, "evaluation_accounting": "metered", "parameters": {"pop_size": 30}}
            if phase == "main" else {"solver_id": SLSQP, "version": "1.16.3", "evaluation_accounting": "metered"})
    ref = routing_records.record_decision(conn, job, model,
                                         classification={"family": "bounded_continuous", "eligible": [card]},
                                         decision="dispatch", proposed=card, invocation_id=invocation)
    routing = db.get_ref(conn, job["job_id"], ref, {"routing_decision"})
    plan_ref = db.add_ref(conn, job["job_id"], "execution_plan",
                          {"schema_version": "execution_plan.v1", "job_id": job["job_id"],
                           **_fields(model), "invocation_id": invocation, "phase": phase,
                           "routing_decision_ref": ref, "routing_decision_sha256": routing["sha256"],
                           "evaluation_contract": binding.evaluation_contract(model), "chosen": card,
                           "quota": 32, "seconds": 2, "seed": 1405, "ledger": {},
                           "prior_plan_ref": prior["ref"] if prior else None,
                           "prior_plan_sha256": prior["sha256"] if prior else None, "input_binding": source})
    plan = db.get_ref(conn, job["job_id"], plan_ref, {"execution_plan"})
    status, data, candidate, run = "failed", None, None, None
    if values is not None:
        status = "succeeded"
        run_ref = db.new_id()
        common = {**_fields(model), "execution_plan_ref": plan_ref, "execution_plan_sha256": plan["sha256"],
                  "invocation_id": invocation, "origin": "registered_solver"}
        candidate_ref = db.add_ref(conn, job["job_id"], "candidate",
                                   {**common, "values": values, "reported_objective_values": [score],
                                    "run_ref": run_ref, "variable_order": ["z", "a"], "status": "unknown"})
        db.add_ref(conn, job["job_id"], "run",
                   {**common, "solver_id": card["solver_id"], "solver_version": card["version"],
                    "config_id": card.get("config_id"), "catalog_hash": card.get("catalog_hash"),
                    "base_config_id": card.get("config_id"), "effective_config_id": card.get("config_id"),
                    "trusted": True, "status": status, "seed": 1405, "candidate_refs": [candidate_ref],
                    "evaluation_limit": 32, "reported_objective_values": [score], "backend_status": "best_found",
                    "parameters": card.get("parameters") or source["effective_parameters"]},
                   identity=run_ref)
        run = db.get_ref(conn, job["job_id"], run_ref, {"run"})
        candidate = db.get_ref(conn, job["job_id"], candidate_ref, {"candidate"})
        data = {**_payload(run), "run_ref": run_ref}
    result = _terminal(conn, job, invocation, "run_solver", status, data, 32 if values else 0, plan)
    db.add_ref(conn, job["job_id"], "execution_outcome",
               {"schema_version": "execution_outcome.v1", "job_id": job["job_id"],
                **_fields(model), "invocation_id": invocation, "phase": phase, "plan_ref": plan_ref,
                "plan_sha256": plan["sha256"], "status": status, "usage": result["usage"],
                "run_ref": run["ref"] if run else None, "run_sha256": run["sha256"] if run else None,
                "candidate_refs": [candidate["ref"]] if candidate else [], "settled": True,
                "termination_reason": "evaluation_budget" if candidate else "fixture_failure"})
    return plan, run, candidate


def _verify(conn, job, model, run, candidate, score, *, valid=True):
    invocation = db.new_id()
    plan_ref = db.add_ref(conn, job["job_id"], "execution_plan",
                         {"schema_version": "execution_plan.v1", "job_id": job["job_id"], **_fields(model),
                          "invocation_id": invocation, "phase": "verification",
                          "evaluation_contract": binding.evaluation_contract(model), "quota": 1, "seconds": 2})
    plan = db.get_ref(conn, job["job_id"], plan_ref, {"execution_plan"})
    check = {"candidate_ref": candidate["ref"], "candidate_sha256": candidate["sha256"],
             "values": candidate["values"], "status": "verified_feasible" if valid else "invalid_candidate",
             "objective_values": [score],
             "domains": [{"variable": name, "kind": "bound", "relation": relation,
                          "lhs": candidate["values"][name], "rhs": bound, "passed": valid}
                         for name in ("z", "a") for relation, bound in (("ge", -5.), ("le", 5.))],
             "constraints": [], "errors": []}
    record = {**_fields(model), "target_ref": run["ref"], "invocation_id": invocation,
              "execution_plan_ref": plan_ref, "execution_plan_sha256": plan["sha256"],
              "candidate_refs": [candidate["ref"]], "candidates": [check], "verification_status": check["status"]}
    ref = db.add_ref(conn, job["job_id"], "verification", record)
    result = _terminal(conn, job, invocation, "verify_solution", "succeeded", {**record, "verification_ref": ref}, 1, plan)
    db.add_ref(conn, job["job_id"], "execution_outcome",
               {"schema_version": "execution_outcome.v1", "job_id": job["job_id"], **_fields(model),
                "invocation_id": invocation, "phase": "verification", "plan_ref": plan_ref,
                "plan_sha256": plan["sha256"], "status": "succeeded", "usage": result["usage"],
                "verification_ref": ref, "verification_sha256": db.digest(record),
                "candidate_refs": [candidate["ref"]], "settled": True})
    return ref


def _final(model, run, verification):
    return Final(kind="final", answer_type="computed_result", answer_markdown="نمونهٔ مصنوعی",
                 problem_ref=model["ref"], result_refs=[run["ref"]], verification_refs=[verification])


def _fixture(tmp_path):
    engine, client = setup(tmp_path, _no_provider)
    identity = start(client, "نمونهٔ قراردادی مصنوعی", execution_policy="adaptive_v1",
                     budget_overrides={"objective_evaluations": 1000})
    return engine, client, identity


def _export(case, report, html, source):
    if not (destination := os.environ.get("P7_EVIDENCE_DIR")):
        return
    folder = Path(destination) / "binding_controls" / case
    folder.mkdir(parents=True, exist_ok=True)
    for name, value in (("report.json", report), ("result_binding.json", report["facts"]["result_binding"]),
                        ("input_binding.json", source)):
        (folder / name).write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    trace = report["facts"]["execution_trace"]
    by_ref = {row["ref"]: row for row in [*trace["plans"], *trace["outcomes"], *trace["rejections"]]}
    records = [by_ref[row["ref"]] for row in trace["sequence"]]
    (folder / "execution_trace.jsonl").write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records),
                                                 encoding="utf-8")
    (folder / "report.html").write_text(html, encoding="utf-8")
    (folder / "fixture.json").write_text(json.dumps({"data_kind": "synthetic_contract", "solver_calls": 0,
                                                        "objective_evaluations": 0, "api_calls": 0}) + "\n")


@pytest.mark.parametrize("case", ["improved", "worse", "failed", "invalid"])
def test_p7_08_verified_origin_preserved_and_history_read(tmp_path, monkeypatch, case):
    engine, client, identity = _fixture(tmp_path / "workspace")
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, identity)
        model = _model(conn, job)
        main, first_run, first = _stage(conn, job, model, "main", values={"a": 2., "z": 1.}, score=5.)
        first_check = _verify(conn, job, model, first_run, first, 5.)
        args = {"solver_id": SLSQP, "parameters": {}, "adaptive_stage": {"phase": "refinement",
                "source_candidate_ref": first["ref"]}}
        source = binding.prepare_refinement(conn, job, model, args, main)
        assert source["variable_order"] == ["z", "a"] and source["x0"] == [1., 2.]
        assert source["source_candidate_sha256"] == first["sha256"]
        second_score = 1. if case == "improved" else 8.
        refined, second_run, second = _stage(conn, job, model, "refinement",
                                            values=None if case == "failed" else ({"z": 1., "a": 0.} if case == "improved"
                                                                                  else {"z": 2., "a": 2.}),
                                            score=second_score, prior=main, source=source)
        second_check = _verify(conn, job, model, second_run, second, second_score, valid=case != "invalid") if second else None
        expected_run, expected_check = (second_run, second_check) if case == "improved" else (first_run, first_check)
        wrong_run, wrong_check = (first_run, first_check) if case == "improved" else (second_run, second_check)
        if wrong_run and case != "invalid":
            with pytest.raises(db.RefError) as error:
                check_final(conn, identity, _final(model, wrong_run, wrong_check), require_verification=True)
            assert error.value.code == "P7_BEST_RESULT_REQUIRED"
        final = _final(model, expected_run, expected_check)
        check_final(conn, identity, final, require_verification=True)
        job.update(status="completed" if case != "failed" else "interrupted",
                   termination_reason="final_answer" if case != "failed" else "runtime_shutdown")
        # During interruption there is no final answer from the model.
        job["report"] = snapshot(conn, job, engine.usage(conn, job), final if case != "failed" else None)
        db.update_job(conn, job)
        report = job["report"]
        facts = report["facts"]
        assert facts["selected"]["run"]["ref"] == expected_run["ref"]
        row = facts["result_binding"]
        assert row["selected"]["verification_ref"] == expected_check and row["selected"]["run_ref"] == expected_run["ref"]
        assert row["selected"]["plan_ref"] == (refined["ref"] if case == "improved" else main["ref"])
        assert row["refinement_decision"] == {"improved": "REFINEMENT_IMPROVED", "worse": "PREVIOUS_NOT_WORSE",
                                              "failed": "REFINEMENT_UNVERIFIED", "invalid": "REFINEMENT_UNVERIFIED"}[case]
        assert facts["presentation"]["objective_values"] == [1. if case == "improved" else 5.]
        original_job = conn.execute("SELECT document FROM agent_jobs WHERE id=?", (identity,)).fetchone()[0]
        ledger = tuple(tuple(row) for row in conn.execute("SELECT id,status,result,reserved FROM agent_invocations WHERE job=? ORDER BY rowid", (identity,)))
    endpoint = f"/agent/jobs/{identity}/report"
    saved = checked(client.get(endpoint))
    html = client.get(endpoint + "?format=html").text
    section = render_adaptive_execution(saved["facts"])
    assert section in html and expected_run["ref"] in section and expected_check in section
    from streamlit.testing.v1 import AppTest

    archive = tmp_path / "saved.json"
    archive.write_text(json.dumps(saved, ensure_ascii=False))
    app = AppTest.from_string("import json\nfrom pathlib import Path\nfrom p_mc_optimizer.ui.agent_views import answer_view\n"
                              f"answer_view(json.loads(Path({str(archive)!r}).read_text()))\n").run()
    assert not app.exception
    ui = next(element.proto.body for element in app.get("html") if "اجرای تطبیقی در بودجهٔ ثابت" in element.proto.body)
    assert section == ui
    # Reopening only reads the settled snapshot.
    monkeypatch.setattr(binding, "prepare_refinement", lambda *_args, **_kwargs: pytest.fail("History selected a warm start"))
    restarted, reopened = setup(tmp_path / "workspace", _no_provider, init=False)
    assert checked(reopened.get(endpoint)) == saved
    assert reopened.get(endpoint + "?format=html").text == html
    with restarted.repo.connect() as conn:
        assert conn.execute("SELECT document FROM agent_jobs WHERE id=?", (identity,)).fetchone()[0] == original_job
        assert tuple(tuple(row) for row in conn.execute("SELECT id,status,result,reserved FROM agent_invocations WHERE job=? ORDER BY rowid", (identity,))) == ledger
    _export(case, saved, html, source)


def test_p7_07_reject_manual_vector_wrong_order_revision_and_candidate(tmp_path):
    engine, _, identity = _fixture(tmp_path)
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, identity)
        model = _model(conn, job)
        plan, run, candidate = _stage(conn, job, model, "main", values={"a": 2., "z": 1.}, score=5.)
        _verify(conn, job, model, run, candidate, 5.)
        args = {"solver_id": SLSQP, "parameters": {}, "adaptive_stage": {"phase": "refinement",
                "source_candidate_ref": candidate["ref"]}}
        assert binding.prepare_refinement(conn, job, model, args, plan)["x0"] == [1., 2.]
        attempts = [
            ({**args, "parameters": {"x0": [2., 1.]}}, plan),
            ({**args, "parameters": {"maxiter": 500}}, plan),
            ({**args, "adaptive_stage": {**args["adaptive_stage"], "source_candidate_ref": db.new_id()}}, plan),
            (args, {**plan, "evaluation_contract": {**plan["evaluation_contract"], "variable_order": ["a", "z"]}}),
        ]
        for request, previous in attempts:
            with pytest.raises(db.RefError) as error:
                binding.prepare_refinement(conn, job, model, request, previous)
            assert error.value.code == "P7_REFINEMENT_SOURCE_INVALID"
        # Even a resealed saved point with changed order cannot acquire a verification for the old hash.
        modified = {**_payload(candidate), "variable_order": ["a", "z"]}
        conn.execute("UPDATE agent_refs SET payload=?, digest=? WHERE ref=?", (db.dump(modified), db.digest(modified), candidate["ref"]))
        with pytest.raises(db.RefError) as error:
            binding.prepare_refinement(conn, job, model, args, plan)
        assert error.value.code == "P7_REFINEMENT_SOURCE_INVALID"
        conn.execute("UPDATE agent_refs SET payload=?, digest=? WHERE ref=?",
                     (db.dump(_payload(candidate)), candidate["sha256"], candidate["ref"]))
        changed = _model(conn, job, revision=2)
        assert changed["sha256"] == model["sha256"] and changed["ref"] != model["ref"]
        with pytest.raises(db.RefError) as error:
            binding.prepare_refinement(conn, job, changed, args, plan)
        assert error.value.code == "P7_REFINEMENT_SOURCE_INVALID"


def test_p7_rejects_resealed_verification_outcome_with_wrong_binding(tmp_path):
    engine, _, identity = _fixture(tmp_path)
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, identity)
        model = _model(conn, job)
        plan, run, candidate = _stage(conn, job, model, "main", values={"a": 2., "z": 1.}, score=5.)
        check_ref = _verify(conn, job, model, run, candidate, 5.)
        assert binding.result_binding(conn, job, model)[0]["selected"]["verification_ref"] == check_ref
        outcome = next(row for row in db.refs(conn, identity, "execution_outcome") if row["phase"] == "verification")
        # A self-consistent digest cannot authorize a different verification hash.
        bad = {**_payload(outcome), "verification_sha256": "0" * 64}
        conn.execute("UPDATE agent_refs SET payload=?, digest=? WHERE ref=?", (db.dump(bad), db.digest(bad), outcome["ref"]))
        result, selected, good = binding.result_binding(conn, job, model)
        assert result["status"] == "NO_VERIFIED_CANDIDATE" and selected is None and not good
        final = _final(model, run, check_ref)
        with pytest.raises(db.RefError) as error:
            check_final(conn, identity, final, require_verification=True)
        assert error.value.code == "P7_VERIFICATION_REQUIRED"
        request = {"solver_id": SLSQP, "parameters": {},
                   "adaptive_stage": {"phase": "refinement", "source_candidate_ref": candidate["ref"]}}
        with pytest.raises(db.RefError) as error:
            binding.prepare_refinement(conn, job, model, request, plan)
        assert error.value.code == "P7_REFINEMENT_SOURCE_INVALID"
