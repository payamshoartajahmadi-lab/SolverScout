"""P7 through real agent admission/persistence with synthetic providers and workers.

No numerical worker, objective evaluator, live model API or Performance Matrix
is executed here. Worker values and charges are deliberately fixture values.
"""

from copy import deepcopy
from importlib.metadata import version
import json
import os
from pathlib import Path
from threading import Event, Thread
from types import SimpleNamespace

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.compute import local_runner
from p_mc_optimizer.agent.problems import mealpy_solver, numeric, scipy_solver

from test_engine import QUADRATIC, checked, reply, result_of, setup, start, tool
from test_p1_config_identity import DE, PROBLEM, _catalog


SLSQP, LP = scipy_solver.SLSQP, scipy_solver.LP
FINAL = {"kind": "final", "answer_type": "conceptual", "answer_markdown": "آزمون قرارداد با داده مصنوعی."}


def _export(case, payload, report=None, html=None):
    root = os.environ.get("P7_EVIDENCE_DIR")
    if not root:
        return
    folder = Path(root) / "agent_integration" / case
    folder.mkdir(parents=True, exist_ok=True)
    payload = {"data_kind": "synthetic_contract_fixture", "actual_api_calls": 0,
               "actual_solver_runs": 0, "fresh_objective_evaluations": 0, **payload}
    (folder / "summary.json").write_text(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    if report is not None:
        (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n")
    if html is not None:
        (folder / "report.html").write_text(html, encoding="utf-8")


def _forbid(*_args, **_kwargs):
    pytest.fail("a numerical worker or an unexpected model dispatch was reached")


@pytest.fixture(autouse=True)
def no_real_workers(monkeypatch):
    monkeypatch.setattr(mealpy_solver, "run_execution", _forbid)
    monkeypatch.setattr(numeric, "_execute_child", _forbid)
    monkeypatch.setattr(local_runner, "execute", _forbid)


def _fe_usage(count, seconds=0.01):
    return {"compute_seconds": seconds, "objective_evaluations": count,
            "evaluation_accounting": "metered" if count is not None else "unmetered"}


def _verified_worker(model, args, score_map, *, seconds=0.01):
    items = []
    for candidate in args["candidates"]:
        point = candidate["values"]
        expected = score_map[tuple(point[v.name] for v in model.variables)]
        assert candidate.get("reported_objective_values") == [expected]
        items.append({"status": "verified_feasible", "values": point, "objective_values": [expected],
                      "domains": [{"variable": v.name, "passed": True} for v in model.variables],
                      "constraints": [], "failed_constraint_count": 0,
                      "max_constraint_violation": 0.0, "errors": []})
    return {"status": "succeeded", "error": None,
            "data": {"verification_status": "verified_feasible", "candidates": items,
                     "preferred_index": 0}, "usage": _fe_usage(len(items), seconds)}


def _native_solve(args, values, score, *, count=7, optimal=False):
    return {"status": "succeeded", "error": None,
            "data": {"solver_id": args["solver_id"], "solver_version": version("scipy"), "parameters": args["parameters"],
                     "seed": args["seed"], "backend_status": "optimal" if optimal else "converged",
                     "optimality_status": "solver_reported_optimal" if optimal else "not_proven",
                     "termination_reason": "converged", "evaluation_limit": args.get("evaluation_limit"),
                     "candidates": [{"values": values, "reported_objective_values": [score]}]},
            "usage": _fe_usage(count)}


def _stage(phase, **kwargs):
    return {"phase": phase, **kwargs}


def _plan_args(ref, solver=DE, config=None, *, phase="main", evaluation_limit=3000, seconds=10, **stage):
    args = {"problem_ref": ref, "solver_id": solver, "evaluation_limit": evaluation_limit,
            "time_limit_seconds": seconds, "adaptive_stage": _stage(phase, **stage)}
    if config is not None:
        args["config_id"] = config
    return args


def _records(engine, job, kind):
    with engine.repo.connect() as conn:
        return db.refs(conn, job, kind)


def _final_for(ref, run, verifications):
    return {"kind": "final", "answer_type": "computed_result", "answer_markdown": "جواب مصنوعی بررسی شد.",
            "problem_ref": ref, "result_refs": run if isinstance(run, list) else [run],
            "verification_refs": verifications if isinstance(verifications, list) else [verifications]}


def _assert_ref_integrity(engine, job, records):
    with engine.repo.connect() as conn:
        for entry in records:
            record = db.get_ref(conn, job, entry["ref"], {entry["kind"]})
            assert record == entry
            assert db.digest({k: v for k, v in record.items() if k not in {"ref", "sha256", "kind"}}) == entry["sha256"]


def test_p7_main_can_reuse_the_exact_p2_qualified_representative(tmp_path, monkeypatch):
    from test_p2_configuration_profile import PROBLEM as PROFILE_PROBLEM, _sample, _solver

    stages, solves = _sample(monkeypatch), _solver(monkeypatch)
    calls, state = [], {}

    def verify(operation, problem, args, *_rest):
        assert operation == "verify_solution"
        return _verified_worker(problem, args, {(-1., 1.): -1.})

    monkeypatch.setattr(numeric, "_execute_child", verify)

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("register", "register_problem", {"problem": PROFILE_PROBLEM})])
        if len(calls) == 2:
            state["ref"] = result_of(body, "register")["data"]["problem_ref"]
            return reply(calls=[tool("profile", "profile_problem", {"problem_ref": state["ref"]})])
        if len(calls) == 3:
            profile = result_of(body, "profile")
            assert profile["status"] == "succeeded", profile
            state["profile"] = profile["data"]
            return reply(calls=[tool("cards", "list_capabilities", {"problem_ref": state["ref"], "query": DE})])
        if len(calls) == 4:
            card = next(row for row in result_of(body, "cards")["data"]["items"]
                        if row.get("config_id") == state["profile"]["effective_config_id"])
            args = _plan_args(state["ref"], card["id"], card["config_id"], evaluation_limit=500)
            args["profile_ref"] = state["profile"]["profile_ref"]
            return reply(calls=[tool("solve", "run_solver", args)])
        if len(calls) == 5:
            solved = result_of(body, "solve")
            assert solved["status"] == "succeeded", solved
            state["run"] = solved["data"]
            return reply(calls=[tool("check", "verify_solution", {"problem_ref": state["ref"],
                                                                   "target_ref": state["run"]["run_ref"]})])
        return reply(content=_final_for(state["ref"], state["run"]["run_ref"],
                                        result_of(body, "check")["data"]["verification_ref"]))

    engine, client = setup(tmp_path, model)
    _, _, alternate = _catalog(engine)
    job = start(client, "تحلیل اختیاری و نمایندهٔ تأییدشده P2", execution_policy="adaptive_v1",
                configuration_policy="ela_de_v1", search_allowed=False,
                budget_overrides={"objective_evaluations": 1001, "model_calls": 8})
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer", report
    assert [row["phase"] for row in report["facts"]["execution_trace"]["plans"]] == ["profile", "main", "verification"]
    assert len(stages) == 2 and len(solves) == 1 and solves[0].config_id == alternate
    assert state["run"]["config_id"] == alternate and state["run"]["profile_ref"] == state["profile"]["profile_ref"]
    assert report["usage"]["known_objective_evaluations"] == 1001
    assert report["usage"]["live_api_attempts"] == 0
    _export("p2-qualified-representative", {"mock_profile_fe": 500, "mock_main_fe": 500,
            "mock_verification_fe": 1, "effective_config_id": alternate}, report)


def test_p7_verification_tool_reserve_survives_intervening_request(tmp_path, monkeypatch):
    from test_p2_configuration_profile import PROBLEM as PROFILE_PROBLEM, _solver

    solves = _solver(monkeypatch)
    calls, state = [], {}

    def verify(operation, problem, args, *_rest):
        assert operation == "verify_solution"
        return _verified_worker(problem, args, {(-1., 1.): -1.})

    monkeypatch.setattr(numeric, "_execute_child", verify)

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("register", "register_problem", {"problem": PROFILE_PROBLEM})])
        if len(calls) == 2:
            state["ref"] = result_of(body, "register")["data"]["problem_ref"]
            return reply(calls=[tool("solve", "run_solver", _plan_args(state["ref"], DE, state["config"],
                                                                       evaluation_limit=500))])
        if len(calls) == 3:
            state["run"] = result_of(body, "solve")["data"]["run_ref"]
            return reply(calls=[tool("extra", "list_capabilities", {"problem_ref": state["ref"]})])
        if len(calls) == 4:
            rejection = result_of(body, "extra")
            assert rejection["status"] == "rejected" and rejection["error"]["code"] == "P7_VERIFICATION_RESERVE_REQUIRED"
            return reply(calls=[tool("verify", "verify_solution", {"problem_ref": state["ref"],
                                                                   "target_ref": state["run"]})])
        assert len(calls) == 5
        return reply(content=_final_for(state["ref"], state["run"], result_of(body, "verify")["data"]["verification_ref"]))

    engine, client = setup(tmp_path, model)
    _, state["config"], _ = _catalog(engine)
    job = start(client, "حل با سهم بررسی محفوظ", execution_policy="adaptive_v1", search_allowed=False,
                budget_overrides={"objective_evaluations": 501, "tool_invocations": 3, "model_calls": 6})
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer", report
    assert len(solves) == 1 and report["usage"]["tool_invocations"] == 3
    assert report["usage"]["unadmitted_tool_calls"] == 1 and report["usage"]["known_objective_evaluations"] == 501
    assert any(row["reason_code"] == "P7_VERIFICATION_RESERVE_REQUIRED"
               for row in report["facts"]["execution_trace"]["rejections"])
    _export("verification-slot-reserved", {"mock_fe": 501, "tool_invocations": 3, "unadmitted_tool_calls": 1}, report)


@pytest.mark.parametrize("mode", ["default", "off", "fixed", "adaptive_direct"])
def test_p7_01_direct_and_explicit_fixed_path_preserve_p5(tmp_path, monkeypatch, mode):
    calls, workers, state = [], [], {}

    def worker(operation, problem, args, *_rest):
        workers.append((operation, deepcopy(args)))
        if operation == "run_solver":
            assert args["solver_id"] == SLSQP
            assert args.get("evaluation_limit") == 12 and args["seed"] == 1405
            assert args["parameters"].get("x0") is None
            return _native_solve(args, {"x": 3.0}, 2.0, count=5)
        return _verified_worker(problem, args, {(3.0,): 2.0})

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("legacy", "run_solver", {"problem": QUADRATIC, "solver_id": SLSQP,
                                                                "evaluation_limit": 12})])
        if len(calls) == 2:
            data = result_of(body, "legacy")["data"]
            state.update(problem=data["problem_ref"], run=data["run_ref"])
            return reply(calls=[tool("verify", "verify_solution", {"problem_ref": state["problem"],
                                                                    "target_ref": state["run"]})])
        verified = result_of(body, "verify")["data"]["verification_ref"]
        return reply(content=_final_for(state["problem"], state["run"], verified))

    monkeypatch.setattr(numeric, "_execute_child", worker)
    engine, client = setup(tmp_path, model)
    kwargs = {} if mode == "default" else {"execution_policy": "off" if mode == "off" else "adaptive_v1"}
    if mode == "fixed":
        kwargs["fixed_method_requested"] = True
    job = start(client, "مسیر مستقیم با SLSQP را اجرا کن.", search_allowed=False,
                budget_overrides={"objective_evaluations": 13, "model_calls": 5}, **kwargs)
    assert engine.run_one()
    endpoint = f"/agent/jobs/{job}/report"
    report = checked(client.get(endpoint))
    assert report["termination_reason"] == "final_answer", report
    assert report["facts"]["selected"]["candidate"]["values"] == {"x": 3.0}
    assert report["facts"]["selected"]["check"]["objective_values"] == [2.0]
    assert report["usage"]["known_objective_evaluations"] == 6
    assert report["usage"]["live_api_attempts"] == 0
    assert len(calls) == 3 and [operation for operation, _ in workers] == ["run_solver", "verify_solution"]
    assert not any(row.get("phase") in {"comparison", "main", "refinement"}
                   for row in _records(engine, job, "execution_plan"))
    _export("direct-" + mode, {"model_fixture_calls": len(calls), "worker_sequence": [op for op, _ in workers],
                               "mock_ledger_FE": report["usage"]["known_objective_evaluations"]}, report)


def test_p7_01_lp_human_approval_preserves_exact_route(tmp_path, monkeypatch):
    linear = deepcopy(QUADRATIC)
    linear["objectives"][0]["expression"] = "x"
    calls, workers, state = [], [], {}

    def worker(operation, problem, args, *_rest):
        workers.append((operation, deepcopy(args)))
        if operation == "run_solver":
            assert args["solver_id"] == LP and args.get("evaluation_limit") is None
            return _native_solve(args, {"x": -10.0}, -10.0, count=None, optimal=True)
        return _verified_worker(problem, args, {(-10.0,): -10.0})

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("lp", "run_solver", {"problem": linear, "solver_id": LP})])
        if len(calls) == 2:
            data = result_of(body, "lp")["data"]
            state.update(problem=data["problem_ref"], run=data["run_ref"])
            return reply(calls=[tool("verify", "verify_solution", {"problem_ref": state["problem"],
                                                                    "target_ref": state["run"]})])
        return reply(content=_final_for(state["problem"], state["run"], result_of(body, "verify")["data"]["verification_ref"]))

    monkeypatch.setattr(numeric, "_execute_child", worker)
    engine, client = setup(tmp_path, model)
    job = start(client, "مسئله خطی؛ روش دقیق و تأیید انسانی.", execution_policy="adaptive_v1",
                review_formulation=True, search_allowed=False, budget_overrides={"model_calls": 5})
    assert engine.run_one()
    pending_job = checked(client.get(f"/agent/jobs/{job}"))
    assert pending_job["status"] == "waiting_review" and not workers
    assert pending_job["usage"]["tool_invocations"] == pending_job["usage"]["reserved_compute_seconds"] == 0
    assert not _records(engine, job, "execution_plan")
    pending = pending_job["review"]["pending"]
    approval = {key: pending[key] for key in ("review_id", "problem_ref", "problem_sha256")}
    checked(client.post(f"/agent/jobs/{job}/review", json=approval | {"decision": "approve"}), 202)
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer", report
    assert report["facts"]["problem"]["ref"] == pending["problem_ref"]
    assert report["facts"]["problem"]["sha256"] == pending["problem_sha256"]
    assert report["facts"]["selected"]["run"]["solver_id"] == LP
    assert report["facts"]["selected"]["check"]["objective_values"] == [-10.0]
    assert [op for op, _ in workers] == ["run_solver", "verify_solution"] and len(calls) == 3
    assert not any(row.get("phase") in {"comparison", "main", "refinement"}
                   for row in _records(engine, job, "execution_plan"))
    _export("lp-human-approval", {"approval": approval, "workers_before_approval": 0,
                                 "mock_worker_sequence": [op for op, _ in workers]}, report)


@pytest.mark.parametrize("refinement_outcome", ["better", "worse", "failed"])
def test_p7_equal_comparison_main_and_verified_refinement(tmp_path, monkeypatch, refinement_outcome):
    calls, trials, native, state = [], [], [], {}
    scores = {(3.0, 2.0): 4.0, (1.0, 3.0): 1.0, (1.0, 1.0): 1.0, (1.0, 2.0): 0.0}

    def catalog_worker(request, **_):
        trial = request.trial
        trials.append(trial)
        index = len(trials)
        position = ((3.0, 2.0), (1.0, 3.0), (1.0, 1.0))[index - 1]
        used = 500 if index <= 2 else 2700
        assert trial.evaluation_quota == (500 if index <= 2 else 3000)
        return SimpleNamespace(best=SimpleNamespace(x=list(position), objective_raw=scores[position]),
                               execution_status="completed", error=None, termination_reason="evaluation_budget",
                               history_complete=True, history_sha256="a" * 64,
                               successful_evaluations=used, started_evaluations=used)

    def native_worker(operation, problem, args, *_rest):
        native.append((operation, deepcopy(args)))
        if operation == "run_solver":
            assert args["solver_id"] == SLSQP and args["parameters"]["x0"] == [1.0, 1.0]
            assert args["evaluation_limit"] == 100
            if refinement_outcome == "failed":
                return {"status": "failed", "data": None,
                        "error": {"code": "FIXTURE_REFINEMENT_FAILED", "message_fa": "شکست مصنوعی پالایش."},
                        "usage": _fe_usage(10)}
            if refinement_outcome == "worse":
                return _native_solve(args, {"x": 3.0, "y": 2.0}, 4.0, count=10)
            return _native_solve(args, {"x": 1.0, "y": 2.0}, 0.0, count=10)
        return _verified_worker(problem, args, scores)

    def model(body):
        calls.append(body)
        index = len(calls)
        if index == 1:
            return reply(calls=[tool("register", "register_problem", {"problem": PROBLEM,
                                                                      "routing_requirement": "auto"})])
        if index == 2:
            state["ref"] = result_of(body, "register")["data"]["problem_ref"]
            return reply(calls=[tool("cards", "list_capabilities", {"problem_ref": state["ref"], "query": DE})])
        if index == 3:
            cards = result_of(body, "cards")["data"]["items"]
            assert {row["config_id"] for row in cards if row["available"]} == {state["a"], state["b"]}
            return reply(calls=[tool("a", "run_solver", _plan_args(state["ref"], config=state["a"], phase="comparison",
                                 evaluation_limit=500, peer_solver_id=DE, peer_config_id=state["b"]))])
        if index == 4:
            assert result_of(body, "a")["status"] == "succeeded", result_of(body, "a")
            return reply(calls=[tool("b", "run_solver", _plan_args(state["ref"], config=state["b"], phase="comparison",
                                 evaluation_limit=500, peer_solver_id=DE, peer_config_id=state["a"]))])
        if index == 5:
            assert result_of(body, "b")["status"] == "succeeded", result_of(body, "b")
            return reply(calls=[tool("main", "run_solver", _plan_args(state["ref"], config=state["b"], basis="comparison"))])
        if index == 6:
            solved = result_of(body, "main")
            assert solved["status"] == "succeeded", solved
            state["main"] = solved["data"]
            return reply(calls=[tool("vm", "verify_solution", {"problem_ref": state["ref"], "target_ref": state["main"]["run_ref"]})])
        if index == 7:
            vm = result_of(body, "vm")
            assert vm["status"] == "succeeded", vm
            state["vm"] = vm["data"]["verification_ref"]
            source, = state["main"]["candidate_refs"]
            return reply(calls=[tool("refine", "run_solver", _plan_args(state["ref"], solver=SLSQP,
                                 phase="refinement", evaluation_limit=100, source_candidate_ref=source))])
        if index == 8:
            refined = result_of(body, "refine")
            if refinement_outcome == "failed":
                assert refined["status"] == "failed" and refined["error"]["code"] == "FIXTURE_REFINEMENT_FAILED", refined
                return reply(content=_final_for(state["ref"], state["main"]["run_ref"], state["vm"]))
            assert refined["status"] == "succeeded", refined
            state["refined"] = refined["data"]
            return reply(calls=[tool("vr", "verify_solution", {"problem_ref": state["ref"], "target_ref": state["refined"]["run_ref"]})])
        if index == 9:
            state["vr"] = result_of(body, "vr")["data"]["verification_ref"]
            if refinement_outcome == "worse":
                # Independently verified but worse: deliberate bad final selection
                # must be refused and the earlier best point preserved.
                return reply(content=_final_for(state["ref"], state["refined"]["run_ref"], state["vr"]))
            return reply(content=_final_for(state["ref"], [state["main"]["run_ref"], state["refined"]["run_ref"]],
                                            [state["vm"], state["vr"]]))
        assert index == 10 and refinement_outcome == "worse"
        assert any("P7_BEST_RESULT_REQUIRED" in (row.get("content") or "") for row in body["messages"])
        return reply(content=_final_for(state["ref"], state["main"]["run_ref"], state["vm"]))

    monkeypatch.setattr(mealpy_solver, "run_execution", catalog_worker)
    monkeypatch.setattr(numeric, "_execute_child", native_worker)
    engine, client = setup(tmp_path, model)
    _, state["a"], state["b"] = _catalog(engine)
    job = start(client, "مقایسهٔ دو تنظیم واجد صلاحیت، حل اصلی و یک پالایش محلی.", execution_policy="adaptive_v1",
                search_allowed=False, budget_overrides={"objective_evaluations": 6000, "model_calls": 12})
    assert engine.run_one()
    endpoint = f"/agent/jobs/{job}/report"
    report = checked(client.get(endpoint))
    assert report["termination_reason"] == "final_answer", report
    expected_calls = {"better": 9, "worse": 10, "failed": 8}[refinement_outcome]
    expected_fe = 3711 if refinement_outcome == "failed" else 3712
    expected_native = ["verify_solution", "run_solver"] + ([] if refinement_outcome == "failed" else ["verify_solution"])
    assert len(calls) == expected_calls and len(trials) == 3
    assert [trial.config_id for trial in trials] == [state["a"], state["b"], state["b"]]
    assert [trial.seed for trial in trials[:2]] == [1405, 1405]
    assert [trial.configuration_snapshot["pop_size"] for trial in trials] == [30, 40, 40]
    assert [op for op, _ in native] == expected_native
    plans, outcomes = _records(engine, job, "execution_plan"), _records(engine, job, "execution_outcome")
    _assert_ref_integrity(engine, job, plans + outcomes)
    solve_plans = [row for row in plans if row.get("phase") in {"comparison", "main", "refinement"}]
    assert [row["phase"] for row in solve_plans] == ["comparison", "comparison", "main", "refinement"]
    assert report["usage"]["known_objective_evaluations"] == expected_fe
    assert report["usage"]["reserved_compute_seconds"] == 0
    assert report["usage"]["live_api_attempts"] == 0
    result_binding = report["facts"]["result_binding"]
    assert result_binding["schema_version"] == "result_binding.v1" and result_binding["status"] == "VERIFIED"
    improves = refinement_outcome == "better"
    expected_run = state["refined"]["run_ref"] if improves else state["main"]["run_ref"]
    expected_verification = state["vr"] if improves else state["vm"]
    assert result_binding["selected"]["phase"] == ("refinement" if improves else "main")
    assert result_binding["selected"]["run_ref"] == expected_run
    assert result_binding["selected"]["objective_value"] == (0.0 if improves else 1.0)
    assert result_binding["selected"]["verification_ref"] == expected_verification
    assert report["facts"]["selected"]["run"]["ref"] == expected_run
    html = client.get(endpoint + "?format=html").text
    reopened, reader = setup(tmp_path, _forbid, init=False)
    reopened.recover()
    assert checked(reader.get(endpoint)) == report
    assert reader.get(endpoint + "?format=html").text == html
    assert not reopened.run_one() and len(calls) == expected_calls and len(trials) == 3 and len(native) == len(expected_native)
    _export("equal-comparison-refinement-" + refinement_outcome, {"mock_model_calls": len(calls),
        "mock_ledger_FE": report["usage"]["known_objective_evaluations"], "execution_plans": plans,
        "execution_outcomes": outcomes, "selected_binding": result_binding,
        "warm_start_received": native[1][1]["parameters"]["x0"], "reopened_report_equal": True}, report, html)


@pytest.mark.parametrize(("case", "expected"), [
    ("selector", "P7_SELECTOR_INACTIVE"), ("progress", "P7_PROGRESS_DISABLED"),
    ("startup", "P7_STARTUP_BUDGET"), ("fixed", "P7_FIXED_OR_EXACT"),
    ("off", "P7_DISABLED"), ("disabled_config", "CATALOG_QUALIFICATION_REQUIRED"),
])
def test_p7_rejects_unauthorised_stage_before_worker(tmp_path, case, expected):
    calls, state = [], {}

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("register", "register_problem", {"problem": PROBLEM,
                                                                      "routing_requirement": "global_approximate"})])
        if len(calls) == 2:
            state["ref"] = result_of(body, "register")["data"]["problem_ref"]
            args = _plan_args(state["ref"], config=state["b"], evaluation_limit=1 if case == "startup" else 500,
                              basis=case if case in {"selector", "progress"} else "explicit")
            return reply(calls=[tool("bad", "run_solver", args)])
        bad = result_of(body, "bad")
        assert bad["status"] == "rejected" and bad["error"]["code"] == expected, bad
        assert bad["usage"]["objective_evaluations"] in (None, 0) and bad["usage"]["compute_seconds"] == 0
        state["bad"] = bad
        return reply(content=FINAL)

    engine, client = setup(tmp_path, model)
    store, _, state["b"] = _catalog(engine)
    if case == "disabled_config":
        store.set_configuration_availability(state["b"], expected_disabled=False, disabled=True)
    job = start(client, "آزمون منفی پذیرش مرحله.", execution_policy="off" if case == "off" else "adaptive_v1",
                fixed_method_requested=case == "fixed", search_allowed=False,
                budget_overrides={"objective_evaluations": 6000, "model_calls": 6})
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer" and len(calls) == 3
    assert report["usage"]["known_objective_evaluations"] == report["usage"]["live_api_attempts"] == 0
    assert not _records(engine, job, "run")
    _export("rejected-" + case, {"expected_error": expected, "result": state["bad"]}, report)


def test_p7_06_unequal_pilot_never_admits_winner(tmp_path, monkeypatch):
    calls, trials, state = [], [], {}

    def catalog_worker(request, **_):
        trials.append(request.trial)
        assert len(trials) == 1 and request.trial.evaluation_quota == 500
        return SimpleNamespace(best=SimpleNamespace(x=[1.0, 1.0], objective_raw=1.0),
                               execution_status="completed", error=None, termination_reason="evaluation_budget",
                               history_complete=True, history_sha256="a" * 64,
                               successful_evaluations=500, started_evaluations=500)

    def model(body):
        calls.append(body)
        index = len(calls)
        if index == 1:
            return reply(calls=[tool("register", "register_problem", {"problem": PROBLEM,
                                                                      "routing_requirement": "global_approximate"})])
        if index == 2:
            state["ref"] = result_of(body, "register")["data"]["problem_ref"]
            return reply(calls=[tool("a", "run_solver", _plan_args(state["ref"], config=state["a"], phase="comparison",
                                 evaluation_limit=500, peer_solver_id=DE, peer_config_id=state["b"]))])
        if index == 3:
            assert result_of(body, "a")["status"] == "succeeded", result_of(body, "a")
            return reply(calls=[tool("unequal", "run_solver", _plan_args(state["ref"], config=state["b"], phase="comparison",
                                 evaluation_limit=499, peer_solver_id=DE, peer_config_id=state["a"]))])
        if index == 4:
            result = result_of(body, "unequal")
            assert result["status"] == "rejected" and result["error"]["code"] == "P7_COMPARISON_MISMATCH", result
            state["unequal"] = result
            return reply(calls=[tool("fake_winner", "run_solver", _plan_args(state["ref"], config=state["a"], basis="comparison"))])
        result = result_of(body, "fake_winner")
        assert result["status"] == "rejected" and result["error"]["code"] == "P7_COMPARISON_INCOMPLETE", result
        state["fake_winner"] = result
        return reply(content=FINAL)

    monkeypatch.setattr(mealpy_solver, "run_execution", catalog_worker)
    engine, client = setup(tmp_path, model)
    _, state["a"], state["b"] = _catalog(engine)
    job = start(client, "آزمون پایلوت نابرابر.", execution_policy="adaptive_v1", search_allowed=False,
                budget_overrides={"objective_evaluations": 6000, "model_calls": 10})
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer"
    assert len(trials) == len(_records(engine, job, "run")) == 1
    assert report["usage"]["known_objective_evaluations"] == 500
    _export("unequal-comparison", {"mock_ledger_FE": 500, "unequal": state["unequal"],
                                  "fake_winner": state["fake_winner"]}, report)


@pytest.mark.parametrize("cap", ["fe", "tools", "model"])
def test_p7_09_frozen_independent_budgets_reserve_verification_and_final(tmp_path, cap):
    calls, state = [], {}
    overrides = {"objective_evaluations": 6000, "model_calls": 6, "tool_invocations": 10}
    if cap == "fe":
        # The requested solve fits alone, but no FE remains for independent verification.
        overrides["objective_evaluations"] = 500
    elif cap == "tools":
        overrides["tool_invocations"] = 2
    elif cap == "model":
        overrides["model_calls"] = 2

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("register", "register_problem", {"problem": PROBLEM,
                                                                      "routing_requirement": "global_approximate"})])
        if len(calls) == 2:
            state["ref"] = result_of(body, "register")["data"]["problem_ref"]
            return reply(calls=[tool("blocked", "run_solver", _plan_args(state["ref"], config=state["config"], evaluation_limit=500))])
        result = result_of(body, "blocked")
        assert result["status"] == "rejected", result
        return reply(content=FINAL)

    engine, client = setup(tmp_path, model)
    _, state["config"], _ = _catalog(engine)
    job = start(client, "آزمون ذخیره مستقل بودجه.", execution_policy="adaptive_v1", search_allowed=False,
                budget_overrides=overrides)
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert not _records(engine, job, "run")
    assert report["usage"]["known_objective_evaluations"] == report["usage"]["live_api_attempts"] == 0
    attempts = [row for row in report["facts"]["steps"] if row["tool"] == "run_solver"]
    assert len(attempts) == 1 and attempts[0]["status"] == "rejected", report
    assert attempts[0]["error"]["code"] in {"P7_BUDGET_EXHAUSTED", "BUDGET_EXHAUSTED", "P7_STARTUP_BUDGET"}, attempts
    _export("reserve-" + cap, {"frozen_budget": overrides, "mock_model_calls": len(calls), "result": attempts[0]}, report)


def test_p7_09_refinement_preserves_new_verification_time_reserve(tmp_path, monkeypatch):
    calls, trials, state = [], [], {}

    def catalog_worker(request, **_):
        trials.append(request.trial)
        return SimpleNamespace(best=SimpleNamespace(x=[1.0, 1.0], objective_raw=1.0),
                               execution_status="completed", error=None, termination_reason="evaluation_budget",
                               history_complete=True, history_sha256="a" * 64,
                               successful_evaluations=500, started_evaluations=500)

    def verify_only(operation, problem, args, *_rest):
        assert operation == "verify_solution", "refinement consumed the saved verification reserve"
        # The synthetic verification has a known 11-second cost. The next stage
        # does not have another full verification reserve of ten seconds left.
        return _verified_worker(problem, args, {(1.0, 1.0): 1.0}, seconds=11.0)

    def model(body):
        calls.append(body)
        i = len(calls)
        if i == 1:
            return reply(calls=[tool("register", "register_problem", {"problem": PROBLEM})])
        if i == 2:
            state["ref"] = result_of(body, "register")["data"]["problem_ref"]
            return reply(calls=[tool("main", "run_solver", _plan_args(state["ref"], config=state["config"],
                                 evaluation_limit=500, seconds=5))])
        if i == 3:
            main = result_of(body, "main")
            assert main["status"] == "succeeded", main
            state["main"] = main["data"]
            return reply(calls=[tool("vm", "verify_solution", {"target_ref": main["data"]["run_ref"], "problem_ref": state["ref"]})])
        if i == 4:
            vm = result_of(body, "vm")
            assert vm["status"] == "succeeded", vm
            state["vm"] = vm["data"]["verification_ref"]
            return reply(calls=[tool("refine", "run_solver", _plan_args(state["ref"], solver=SLSQP, phase="refinement",
                                 evaluation_limit=100, seconds=2, source_candidate_ref=state["main"]["candidate_refs"][0]))])
        result = result_of(body, "refine")
        assert result["status"] == "rejected" and result["error"]["code"] == "P7_BUDGET_EXHAUSTED", result
        state["rejection"] = result
        return reply(content=_final_for(state["ref"], state["main"]["run_ref"], state["vm"]))

    monkeypatch.setattr(mealpy_solver, "run_execution", catalog_worker)
    monkeypatch.setattr(numeric, "_execute_child", verify_only)
    engine, client = setup(tmp_path, model)
    _, state["config"], _ = _catalog(engine)
    job = start(client, "بودجهٔ زمانی بررسی باید حفظ شود.", execution_policy="adaptive_v1", search_allowed=False,
                budget_overrides={"objective_evaluations": 6000, "model_calls": 8, "compute_seconds": 20,
                                  "verification_reserve_seconds": 10})
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer", report
    assert len(trials) == 1 and len(calls) == 5
    assert report["usage"]["known_objective_evaluations"] == 501
    assert report["facts"]["result_binding"]["selected"]["phase"] == "main"
    _export("refinement-verification-reserve", {"mock_ledger_FE": 501, "result": state["rejection"],
                                                "verification_cost_seconds_fixture": 11}, report)


@pytest.mark.parametrize("stop", ["cancelled", "deadline"])
def test_p7_09_cancel_or_spent_active_budget_never_dispatches(tmp_path, stop):
    calls, state = [], {}

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("register", "register_problem", {"problem": PROBLEM})])
        state["ref"] = result_of(body, "register")["data"]["problem_ref"]
        if stop == "cancelled":
            engine.cancel(job)
        else:
            # Fixture simulates elapsed active work reaching the original cap
            # while the second model response was in flight.
            with engine.repo.transaction() as conn:
                current = db.get_job(conn, job)
                current["active_seconds"] = current["budget"]["active_seconds"]
                db.update_job(conn, current)
        return reply(calls=[tool("should_not_run", "run_solver", _plan_args(state["ref"], config=state["config"]))])

    engine, client = setup(tmp_path, model)
    _, state["config"], _ = _catalog(engine)
    job = start(client, "آزمون توقف پیش از اعزام.", execution_policy="adaptive_v1", search_allowed=False,
                budget_overrides={"objective_evaluations": 6000, "model_calls": 8})
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["usage"]["known_objective_evaluations"] == report["usage"]["live_api_attempts"] == 0
    assert not _records(engine, job, "run") and not _records(engine, job, "execution_plan")
    if stop == "cancelled":
        assert report["termination_reason"] == "user_cancelled"
    else:
        assert report["termination_reason"] in {"active_time_budget", "active_budget", "job_budget_exhausted", "budget_exhausted", "active_time_limit"}, report["termination_reason"]
    _export("stopped-" + stop, {"termination_reason": report["termination_reason"], "mock_model_calls": len(calls)}, report)


def test_p7_03_and_10_process_loss_active_owner_and_no_replay_dispatch(tmp_path, monkeypatch):
    class SimulatedProcessLoss(BaseException):
        pass

    calls, trials, state = [], [], {}
    entered, release = Event(), Event()

    def catalog_worker(request, **_):
        trials.append(request.trial)
        assert len(trials) == 1, "duplicate or post-loss computation was dispatched"
        entered.set()
        assert release.wait(10), "test controller never released the mock worker"
        raise SimulatedProcessLoss

    def model(body):
        calls.append(body)
        i = len(calls)
        if i == 1:
            return reply(calls=[tool("register", "register_problem", {"problem": PROBLEM})])
        if i == 2:
            state["ref"] = result_of(body, "register")["data"]["problem_ref"]
            return reply(calls=[tool("main", "run_solver", _plan_args(state["ref"], config=state["config"]))])
        if i == 3:
            return reply(calls=[tool("retry", "run_solver", _plan_args(state["ref"], config=state["config"]))])
        retry = result_of(body, "retry")
        assert retry["status"] == "rejected" and retry["error"]["code"] in {
            "BUDGET_POLICY_INCOMPATIBLE", "P7_RESERVATION_CONFLICT", "P7_STAGE_LIMIT", "TOOL_OUTCOME_UNKNOWN"}, retry
        state["retry"] = retry
        return reply(content=FINAL)

    monkeypatch.setattr(mealpy_solver, "run_execution", catalog_worker)
    engine, client = setup(tmp_path, model)
    _, state["config"], _ = _catalog(engine)
    job = start(client, "آزمون قطع فرایند بعد از رزرو.", execution_policy="adaptive_v1", search_allowed=False,
                budget_overrides={"objective_evaluations": 6000, "model_calls": 8})
    competing_job = start(client, "مدعی دوم.", execution_policy="adaptive_v1", search_allowed=False)
    failures = []

    def run():
        try:
            engine.run_one()
        except BaseException as exc:
            failures.append(exc)

    thread = Thread(target=run)
    thread.start()
    try:
        assert entered.wait(10), failures
        plan, = _records(engine, job, "execution_plan")
        assert plan["phase"] == "main" and plan["quota"] == 3000
        with engine.repo.connect() as conn:
            row = conn.execute("SELECT status,reserved,result,arguments FROM agent_invocations WHERE job=? AND id=?",
                               (job, plan["invocation_id"])).fetchone()
            assert row["status"] == "reserved" and row["reserved"] > 0 and row["result"] is None
            assert json.loads(row["arguments"])["execution_plan_ref"] == plan["ref"]
        contender, contender_client = setup(tmp_path, _forbid, init=False)
        assert not contender.run_one(), "second engine claimed a worker while the first held a reservation"
        assert checked(contender_client.get(f"/agent/jobs/{competing_job}"))["status"] == "queued"
    finally:
        release.set()
        thread.join(timeout=10)
    assert not thread.is_alive() and len(failures) == 1 and isinstance(failures[0], SimulatedProcessLoss), failures
    assert len(trials) == 1 and not _records(engine, job, "run")
    engine.recover()
    endpoint = f"/agent/jobs/{job}/report"
    interrupted = checked(client.get(endpoint))
    assert interrupted["status"] == "interrupted" and interrupted["termination_reason"] == "tool_outcome_unknown"
    assert interrupted["usage"]["known_objective_evaluations"] == 0 and interrupted["usage"]["evaluation_coverage"] == "partial"
    assert interrupted["usage"]["reserved_compute_seconds"] > 0
    original_plan, = _records(engine, job, "execution_plan")
    assert original_plan == plan
    # Reopening an interrupted history has no model/solver side effects.
    reader, reopened = setup(tmp_path, _forbid, init=False)
    assert checked(reopened.get(endpoint)) == interrupted
    assert reopened.get(endpoint + "?format=html").text == client.get(endpoint + "?format=html").text
    assert not reader.run_one()
    # The mock process is known to have ended, but its objective count is unknown.
    # Reconciliation must keep the FE coverage partial and block any new costly stage.
    monkeypatch.setattr(numeric, "reconcile", lambda *_: True)
    checked(client.post(f"/agent/jobs/{job}/resume"), 202)
    assert engine.run_one()
    report = checked(client.get(endpoint))
    assert len(trials) == 1 and not _records(engine, job, "run")
    assert report["usage"]["evaluation_coverage"] == "partial"
    assert report["usage"]["known_objective_evaluations"] == report["usage"]["live_api_attempts"] == 0
    assert report["usage"]["reserved_compute_seconds"] == 0
    assert report["usage"]["unknown_compute_seconds_charged"] > 0
    assert state.get("retry") is not None, report
    assert _records(engine, job, "execution_plan") == [plan]
    _export("interrupted-active-reservation", {"plan": plan, "interrupted_usage": interrupted["usage"],
        "resumed_usage": report["usage"], "result_of_retry": state["retry"], "worker_attempts_fixture": 1,
        "competing_job_not_dispatched": True, "historical_report_equal": True,
        "outcomes": _records(engine, job, "execution_outcome")}, report)
