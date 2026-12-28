"""P6 observation-only integration using existing P2/P5 fixture ledgers.

These tests do not dispatch a real solver, provider, or sampling worker.
"""

import json
import os
from copy import deepcopy
from pathlib import Path

import pytest

from p_mc_optimizer.agent import selector_observation, storage as db
from p_mc_optimizer.agent.problems import numeric, scipy_solver
from p_mc_optimizer.agent.compute import local_runner
from p_mc_optimizer import selector
from test_dynamic_compute import call_tool
from test_dynamic_formulation import register, unpack
from test_engine import QUADRATIC, checked, reply, result_of, setup, start, tool
from test_p1_config_identity import DE, _catalog
from test_p2_configuration_profile import PROBLEM, _sample, _solver


def _export(name, payload):
    root = os.environ.get("P6_EVIDENCE_DIR")
    if root:
        folder = Path(root)
        folder.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n")


def _freeze(monkeypatch, mode):
    monkeypatch.setattr(selector_observation, "freeze_settings",
                        lambda _: {"settings": {"mode": mode}, "error": None})


def _fixture_recommendation(real_observe, preferred):
    """Inject a labeled fictitious ranking solely to test isolation of P5 execution."""
    def observe(data_dir, routing, profile, **kwargs):
        base = real_observe(data_dir, routing, profile, **kwargs)
        candidates = [item for item in routing.get("eligible", []) if item.get("implementation_id") == DE]
        if profile is None or len(candidates) < 2:
            return base
        options = [{**{key: item[key] for key in ("solver_id", "implementation_id", "config_id", "catalog_hash", "version", "evaluation_accounting")},
                    "status": "SCORED", "score": 0.1 if item["config_id"] == preferred else 0.2,
                    "score_exact": "1/10" if item["config_id"] == preferred else "1/5", "support_count": 3}
                   for item in candidates]
        ranking = sorted(options, key=lambda row: (row["score"], row["config_id"]))
        return {**base, "status": "OBSERVED", "reason_code": None,
                "model_version": "synthetic-contract-fixture", "model_data_kind": "synthetic_contract",
                "model_manifest_sha256": "a" * 64, "training_sha256": "b" * 64,
                "profile_ref": profile["ref"], "profile_record_sha256": profile["sha256"],
                "profile_sha256": profile["configuration_profile"]["sha256"], "profile_status": "AVAILABLE",
                "scope": {"dimension": routing["evidence"]["variable_count"],
                          "total_fe": kwargs["budget_context"]["total_fe"], "profile_fe": 500,
                          "remaining_fe": routing["remaining_budget"]["objective_evaluations"],
                          "total_seconds": kwargs["budget_context"]["total_seconds"],
                          "remaining_seconds": routing["remaining_budget"]["compute_seconds"],
                          "environment_fingerprint": routing["environment_fingerprint"],
                          "evaluator_version": profile["configuration_profile"]["evaluator_version"],
                          "objective_sense": routing["evidence"]["objective_senses"][0]},
                "options": options, "ranking": ranking, "ties": [ranking[0]], "recommendation": ranking[0],
                "neighbors": [{"instance_id": f"fixture-{i}", "problem_math_hash": str(i) * 64,
                               "distance_squared": float(i), "source_refs": [f"fixture-row-{i}"]}
                              for i in (1, 2, 3)]}
    return observe


def _replay(path, monkeypatch, mode, real_observe, *, positive=False, corrupt=False):
    _freeze(monkeypatch, mode)
    stages, solves = _sample(monkeypatch), _solver(monkeypatch)
    calls = []
    state = {}

    def model(body):
        # Shadow records must never be exposed to the decision-making model.
        text = json.dumps(body, ensure_ascii=False)
        assert "selector_decision.v1" not in text and "synthetic-contract-fixture" not in text
        calls.append(body)
        index = len(calls)
        if index == 1:
            return reply(calls=[tool("register", "register_problem", {"problem": PROBLEM,
                                                                      "routing_requirement": "global_approximate"})])
        if index == 2:
            state["ref"] = result_of(body, "register")["data"]["problem_ref"]
            return reply(calls=[tool("profile", "profile_problem", {"problem_ref": state["ref"]})])
        if index == 3:
            assert result_of(body, "profile")["data"]["new_objective_evaluations"] == 500
            return reply(calls=[tool("cards", "list_capabilities", {"problem_ref": state["ref"], "query": DE})])
        if index == 4:
            cards = result_of(body, "cards")["data"]["items"]
            assert any(row.get("config_id") == state["selected"] and row["available"] for row in cards)
            return reply(calls=[tool("solve", "run_solver", {"problem_ref": state["ref"], "solver_id": DE,
                "config_id": state["selected"], "seed": 1405, "evaluation_limit": 501, "time_limit_seconds": 10})])
        if index == 5:
            solved = result_of(body, "solve")
            assert solved["status"] == "succeeded", solved
            state["run"] = solved["data"]["run_ref"]
            return reply(calls=[tool("verify", "verify_solution", {"problem_ref": state["ref"], "target_ref": state["run"]})])
        assert index == 6
        verified = result_of(body, "verify")["data"]
        return reply(content={"kind": "final", "answer_type": "computed_result", "answer_markdown": "جواب fixture بررسی شد.",
                              "problem_ref": state["ref"], "result_refs": [state["run"]],
                              "verification_refs": [verified["verification_ref"]]})

    engine, client = setup(path, model)
    _, state["selected"], alternate = _catalog(engine)
    if corrupt:
        def broken(*args, **kwargs):
            raise ValueError("test-only corrupted selector artifact")
        monkeypatch.setattr(selector, "observe", broken)
    elif positive:
        monkeypatch.setattr(selector, "observe", _fixture_recommendation(real_observe, alternate))
    else:
        monkeypatch.setattr(selector, "observe", real_observe)
    job = start(client, "تنظیم مشخص DE با جمعیت ۳۰ را اجرا کن.", configuration_policy="ela_de_v1",
                search_allowed=False, budget_overrides={"objective_evaluations": 1001, "model_calls": 8})
    assert engine.run_one()
    endpoint = f"/agent/jobs/{job}/report"
    report = checked(client.get(endpoint))
    assert report["termination_reason"] == "final_answer", report
    assert len(stages) == 2 and len(solves) == 1 and len(calls) == 6
    trial, = solves
    assert trial.config_id == state["selected"] and trial.seed == 1405
    usage = report["usage"]
    ledger = {key: usage[key] for key in ("model_calls", "tool_invocations", "python_invocations", "search_invocations",
                                        "known_objective_evaluations", "known_profile_objective_evaluations",
                                        "known_solver_objective_evaluations", "known_verification_objective_evaluations",
                                        "live_api_attempts")}
    assert ledger["live_api_attempts"] == 0 and ledger["known_objective_evaluations"] == 1001
    trace = {"stages": [{"phase": item.phase, "seed": item.seed, "evaluations": item.evaluation_quota} for item in stages],
             "solver": {"implementation_id": trial.implementation_id, "config_id": trial.config_id,
                        "seed": trial.seed, "evaluation_quota": trial.evaluation_quota,
                        "parameters": trial.configuration_snapshot},
             "ledger": ledger, "answer": report["facts"]["selected"]["check"]["objective_values"]}
    shadow = report["facts"].get("selector_decision")
    if mode == "off":
        assert not shadow or not shadow["decisions"]
    else:
        assert shadow and shadow["decisions"], report
        decision = next(item for item in shadow["decisions"] if item.get("decision") == "dispatch" or
                        item["routing_decision_ref"] == next(x["ref"] for x in report["facts"]["routing_decision"]["decisions"] if x["decision"] == "dispatch"))
        assert decision["applied"] is False and decision["objective_evaluations"] == 0
        if positive:
            assert decision["status"] == "OBSERVED", decision
            assert decision["recommendation"]["config_id"] == alternate != trial.config_id
        elif corrupt:
            assert decision["status"] == "ABSTAINED" and decision["reason_code"] == "SELECTOR_EVIDENCE_UNAVAILABLE", decision
        else:
            assert decision["status"] == "ABSTAINED" and not decision.get("recommendation"), decision
            assert decision["reason_code"] == "NO_AUTHORIZED_TRAINING_DATA", decision
            assert decision["profile_status"] == "AVAILABLE", decision
        outcomes = [item for item in shadow["outcomes"] if item.get("decision_ref") == decision["ref"]]
        assert {item["phase"] for item in outcomes} == {"dispatch", "verification"}, shadow
        if positive:
            dispatch = next(item for item in outcomes if item["phase"] == "dispatch")
            assert dispatch["actual"]["config_id"] == trial.config_id
            assert dispatch["recommendation_matches_execution"] is False
    # Historical report access must not call observation or a model.
    html = client.get(endpoint + "?format=html").text
    monkeypatch.setattr(selector, "observe", lambda *a, **k: pytest.fail("reopened report inferred again"))
    reader, reopened = setup(path, lambda _: pytest.fail("reopened report contacted model"), init=False)
    reader.recover()
    assert checked(reopened.get(endpoint)) == report
    assert reopened.get(endpoint + "?format=html").text == html
    assert len(calls) == 6 and len(solves) == 1 and len(stages) == 2
    return trace, report, html


def test_p6_observation_replay_preserves_p5_execution_and_ledger(tmp_path, monkeypatch):
    original = selector.observe
    baseline, off_report, _ = _replay(tmp_path / "off", monkeypatch, "off", original)
    missing, missing_report, _ = _replay(tmp_path / "missing", monkeypatch, "observe", original)
    shadow, observed_report, html = _replay(tmp_path / "fixture", monkeypatch, "observe", original, positive=True)
    broken, broken_report, _ = _replay(tmp_path / "broken", monkeypatch, "observe", original, corrupt=True)
    assert baseline == missing == shadow == broken
    _export("replay-comparison.json", {"data_kind": "synthetic_contract_fixture", "actual_api_calls": 0,
        "actual_solver_runs": 0, "fresh_objective_evaluations": 0,
        "off": baseline, "observe_missing": missing, "observe_fixture_recommendation": shadow,
        "observe_corruption": broken, "equal": True,
        "note": "All FE and worker counts in the compared ledger are mocked P2/P5 fixture values."})
    _export("selector_decision.json", observed_report["facts"]["selector_decision"])
    _export("selector-abstention.json", missing_report["facts"]["selector_decision"])
    _export("selector-corruption.json", broken_report["facts"]["selector_decision"])
    _export("fixture-report.json", observed_report)
    if os.environ.get("P6_EVIDENCE_DIR"):
        (Path(os.environ["P6_EVIDENCE_DIR"]) / "fixture-report.html").write_text(html, encoding="utf-8")


def test_p6_observation_does_not_override_exact_route_or_hard_fe(tmp_path, monkeypatch):
    from test_local_workflow import select_local

    def forbidden(*args, **kwargs):
        pytest.fail("P5 rejection or list request dispatched a worker")

    monkeypatch.setattr(numeric, "execute", forbidden)
    monkeypatch.setattr(local_runner, "execute", forbidden)
    _freeze(monkeypatch, "observe")
    engine, client = setup(tmp_path, forbidden)
    select_local(client)
    linear = deepcopy(QUADRATIC)
    linear["objectives"][0]["expression"] = "x"
    job = start(client, "مدل خطی حقیقی", search_allowed=False)
    ref = unpack(register(engine, job, linear))["problem_ref"]
    listed = call_tool(engine, job, "list_capabilities", {"problem_ref": ref})
    assert listed["data"]["routing"]["recommended"]["solver_id"] == scipy_solver.LP
    with engine.repo.connect() as conn:
        decision, = db.refs(conn, job, "selector_decision")
        assert decision["status"] == "ABSTAINED" and decision.get("recommendation") is None
    capped = start(client, "سقف سخت FE", search_allowed=False, budget_overrides={"objective_evaluations": 5})
    ref = unpack(register(engine, capped, linear))["problem_ref"]
    result = call_tool(engine, capped, "run_solver", {"problem_ref": ref, "solver_id": scipy_solver.LP})
    assert result["status"] == "rejected" and result["error"]["code"] == "BUDGET_POLICY_INCOMPATIBLE"
    with engine.repo.connect() as conn:
        decision, = db.refs(conn, capped, "selector_decision")
        assert decision["status"] == "ABSTAINED" and decision.get("recommendation") is None


def test_p6_settings_freeze_off_and_corruption_do_not_change_p5(tmp_path, monkeypatch):
    from test_local_workflow import select_local

    def forbidden(*args, **kwargs):
        pytest.fail("settings test dispatched numerical or provider work")

    monkeypatch.setattr(numeric, "execute", forbidden)
    monkeypatch.setattr(local_runner, "execute", forbidden)
    engine, client = setup(tmp_path, forbidden)
    select_local(client)
    # The current installation has no observed model. Frozen observe is safe and
    # a later off switch affects only new jobs.
    selector.save_settings(engine.repo.data_dir, {"mode": "observe"})
    observe_job = start(client, "مسئله آزمایشی", search_allowed=False)
    selector.save_settings(engine.repo.data_dir, {"mode": "off"})
    off_job = start(client, "مسئله آزمایشی", search_allowed=False)
    # Invalid settings (including an activation request) cannot block P5.
    (engine.repo.data_dir / "selector" / "settings.json").write_text('{"mode":"active"}', encoding="utf-8")
    invalid_job = start(client, "مسئله آزمایشی", search_allowed=False)
    linear = deepcopy(QUADRATIC)
    linear["objectives"][0]["expression"] = "x"
    for key in (observe_job, off_job, invalid_job):
        ref = unpack(register(engine, key, linear))["problem_ref"]
        result = call_tool(engine, key, "list_capabilities", {"problem_ref": ref})
        assert result["status"] == "succeeded"
        assert result["data"]["routing"]["recommended"]["solver_id"] == scipy_solver.LP
    with engine.repo.connect() as conn:
        observed, = db.refs(conn, observe_job, "selector_decision")
        invalid, = db.refs(conn, invalid_job, "selector_decision")
        assert observed["status"] == "ABSTAINED" and observed["mode"] == "observe"
        assert not db.refs(conn, off_job, "selector_decision")
        assert invalid["status"] == "ABSTAINED" and invalid["reason_code"] == "SELECTOR_SETTINGS_INVALID"
        assert all(not db.refs(conn, key, "run") for key in (observe_job, off_job, invalid_job))
