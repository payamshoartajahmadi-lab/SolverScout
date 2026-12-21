"""Exercise P5 admission through the actual API/engine with no computation/API calls."""

from copy import deepcopy
from importlib.metadata import PackageNotFoundError
import json
from pathlib import Path
from uuid import uuid4

import pytest

from p_mc_optimizer.agent import capabilities, storage as db
from p_mc_optimizer.agent.compute import local_runner
from p_mc_optimizer.agent.problems import numeric, scipy_solver, structured_solver

from test_dynamic_compute import call_tool
from test_dynamic_formulation import formulation, register, unpack
from test_engine import QUADRATIC, checked, reply, setup, start, tool
from test_local_workflow import select_local
from test_p1_config_identity import DE, PROBLEM, _catalog


FIXTURE = Path(__file__).parents[1] / "fixtures/agent_acceptance/dynamic/D04_tsp.json"
FINAL = {"kind": "final", "answer_type": "conceptual", "answer_markdown": "اطلاعات صورت‌بندی ثبت شد."}


@pytest.fixture(autouse=True)
def block_numeric_workers(monkeypatch):
    monkeypatch.setattr(numeric, "execute", lambda *_args, **_kwargs: pytest.fail("rejection reached numerical execution"))
    monkeypatch.setattr(local_runner, "execute", lambda *_args, **_kwargs: pytest.fail("rejection reached Python execution"))


def make_engine(tmp_path, model=None):
    engine, client = setup(tmp_path, model or (lambda _: pytest.fail("direct tool probe unexpectedly contacted the model")))
    select_local(client)
    return engine, client


def direct(engine, job, name, args, **limits):
    return call_tool(engine, job, name, args, **limits)


def rejected(result, code):
    assert result["status"] == "rejected", result
    assert result["error"]["code"] == code, result
    assert result["usage"]["compute_seconds"] == 0
    assert result["usage"]["objective_evaluations"] in (None, 0)
    return result


@pytest.mark.parametrize("bad_field, question_id", [("bounds", "bounds"), ("sense", "objective_sense")])
def test_ambiguous_formulation_waits_same_job_and_blocks_following_compute(tmp_path, bad_field, question_id):
    invalid = deepcopy(QUADRATIC)
    if bad_field == "bounds":
        invalid["variables"][0].update(lower=10, upper=-10)
    else:
        invalid["objectives"][0].pop("sense")
    calls = []

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("bad", "register_problem", {"problem": invalid}),
                                tool("must_stop", "run_solver", {"problem": QUADRATIC, "solver_id": scipy_solver.SLSQP})])
        if len(calls) == 2:
            assert any("بازه و جهت هدف" in (row.get("content") or "") for row in body["messages"])
            return reply(calls=[tool("corrected", "register_problem", {"problem": QUADRATIC})])
        return reply(content=FINAL)

    engine, client = make_engine(tmp_path, model)
    job = start(client, "مسئله را با اطلاعات موجود ثبت کن.", budget_overrides={"model_calls": 4})
    assert engine.run_one()
    waiting = checked(client.get(f"/agent/jobs/{job}"))
    assert waiting["job_id"] == job and waiting["status"] == "waiting_user", waiting
    assert question_id in {row["id"] for row in waiting["question"]["questions"]}
    assert len(calls) == 1 and not engine.run_one()
    with engine.repo.connect() as conn:
        rows = [json.loads(row["result"]) for row in conn.execute("SELECT result FROM agent_invocations WHERE job=?", (job,))]
        assert {row["tool"]: row["status"] for row in rows} == {"register_problem": "rejected", "run_solver": "rejected"}
        assert all(row["usage"]["compute_seconds"] == 0 for row in rows)
    checked(client.post(f"/agent/jobs/{job}/messages", json={"client_message_id": str(uuid4()),
        "message": "بازه و جهت هدف روشن است: از منفی ده تا مثبت ده و کمینه‌سازی."}), 202)
    assert engine.run_one()
    finished = checked(client.get(f"/agent/jobs/{job}"))
    assert finished["job_id"] == job and finished["status"] == "completed"
    assert finished["usage"]["known_objective_evaluations"] == finished["usage"]["live_api_attempts"] == 0


def test_nonlinear_constraint_lp_and_multiobjective_scalar_method_blocked(tmp_path):
    engine, client = make_engine(tmp_path)
    lp = deepcopy(QUADRATIC)
    lp["objectives"][0]["expression"] = "x"
    lp["constraints"] = [{"name": "quadratic", "lhs": "x*x", "relation": "le", "rhs": "4"}]
    job = start(client, "هدف خطی با قید غیرخطی")
    ref = unpack(register(engine, job, lp))["problem_ref"]
    page = direct(engine, job, "list_capabilities", {"query": scipy_solver.LP, "problem_ref": ref})
    assert page["status"] == "succeeded", page
    option, = [row for row in page["data"]["items"] if row["id"] == scipy_solver.LP]
    assert not option["available"] and option["reason_code"] == "UNSUPPORTED_PROBLEM_CAPABILITY"
    rejected(direct(engine, job, "run_solver", {"problem_ref": ref, "solver_id": scipy_solver.LP}),
             "UNSUPPORTED_PROBLEM_CAPABILITY")
    model = deepcopy(lp)
    model["objectives"].append({"name": "other", "sense": "maximize", "expression": "x*x"})
    successor = unpack(register(engine, job, model, ref))["problem_ref"]
    page = direct(engine, job, "list_capabilities", {"problem_ref": successor})
    assert page["data"]["routing"]["family"] == "multiobjective" and page["data"]["routing"]["recommended"] is None
    assert all(not row["available"] for row in page["data"]["items"] if row["kind"] == "registered_solver")
    rejected(direct(engine, job, "run_solver", {"problem_ref": successor, "solver_id": scipy_solver.SLSQP}),
             "UNSUPPORTED_PROBLEM_CAPABILITY")


def test_hard_fe_direct_hiGHS_and_python_cannot_skip_routing(tmp_path):
    engine, client = make_engine(tmp_path)
    job = start(client, "سقف سخت تابع هدف", budget_overrides={"objective_evaluations": 4})
    model = deepcopy(QUADRATIC)
    model["objectives"][0]["expression"] = "x"
    ref = unpack(register(engine, job, model))["problem_ref"]
    for solver in (scipy_solver.LP, scipy_solver.MILP):
        rejected(direct(engine, job, "run_solver", {"solver_id": solver, "problem_ref": ref}), "BUDGET_POLICY_INCOMPATIBLE")
    rejected(direct(engine, job, "run_python", {"problem_ref": ref, "purpose": "solve", "code": "raise AssertionError"}),
             "BUDGET_POLICY_INCOMPATIBLE")
    other = start(client, "سقف سخت در همان فراخوان")
    ref = unpack(register(engine, other, model))["problem_ref"]
    rejected(direct(engine, other, "run_solver", {"solver_id": scipy_solver.LP, "problem_ref": ref,
                                                    "evaluation_limit": 3}), "BUDGET_POLICY_INCOMPATIBLE")


def test_direct_supplied_limits_cannot_expand_frozen_job_budget(tmp_path, monkeypatch):
    engine, client = make_engine(tmp_path)
    job = start(client, "سقف زمان و ارزیابی", budget_overrides={"objective_evaluations": 2, "compute_seconds": 12,
        "verification_reserve_seconds": 3, "active_seconds": 8, "per_tool_seconds": 2})
    ref = unpack(register(engine, job, QUADRATIC))["problem_ref"]
    captured = []

    def record(operation, model, args, timeout, *_extra, **_more):
        captured.append((operation, args, timeout))
        return {"status": "rejected", "data": None, "error": {"code": "MOCK_STOP", "message_fa": "آزمون بدون محاسبه"},
                "usage": {"objective_evaluations": 0, "compute_seconds": 0, "evaluation_accounting": "not_applicable"}}

    monkeypatch.setattr(numeric, "execute", record)
    result = direct(engine, job, "run_solver", {"solver_id": scipy_solver.SLSQP, "problem_ref": ref,
                                                "time_limit_seconds": 7.0}, timeout=99, fe_remaining=9999)
    rejected(result, "MOCK_STOP")
    (operation, args, seconds), = captured
    assert operation == "run_solver" and args["evaluation_limit"] <= 2 and 0 < seconds <= 2


def test_hard_fe_with_historical_unknown_usage_disallows_fresh_compute(tmp_path):
    engine, client = make_engine(tmp_path)
    job = start(client, "شمار نامعلوم", budget_overrides={"objective_evaluations": 5})
    ref = unpack(register(engine, job, QUADRATIC))["problem_ref"]
    old_result = {"usage": {"objective_evaluations": None, "evaluation_accounting": "unmetered", "compute_seconds": 0}}
    with engine.repo.transaction() as conn:
        conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
            db.new_id(), job, db.new_id(), "prior-record", "run_solver", "{}", "succeeded", 0, 0,
            db.dump(old_result), "2026-01-01T00:00:00+00:00"))
    rejected(direct(engine, job, "run_solver", {"solver_id": scipy_solver.SLSQP, "problem_ref": ref}),
             "BUDGET_POLICY_INCOMPATIBLE")


def test_optional_addon_missing_is_visible_and_direct_dispatch_refused(tmp_path, monkeypatch):
    # Explicitly simulate base installation, even when running the suite in an add-on environment.
    for module in (numeric, capabilities):
        real_version = module.version
        def absent(name, original=real_version):
            if name == "ortools":
                raise PackageNotFoundError(name)
            return original(name)
        monkeypatch.setattr(module, "version", absent)
    engine, client = make_engine(tmp_path)
    upload = checked(client.post("/agent/artifacts", files={"file": (FIXTURE.name, FIXTURE.read_bytes())}), 201)["artifact_ref"]
    job = start(client, "مسیر", upload_refs=[upload])
    model = formulation(solution_schema={"type": "object", "properties": {"route": {"type": "array", "maxItems": 20,
                          "items": {"type": "integer"}}}, "required": ["route"], "additionalProperties": False},
              objectives=[{"name": "distance", "sense": "minimize", "label_fa": "هزینه"}],
              checks=[{"name": name, "kind": "predicate", "description_fa": name}
                      for name in ("route_closed", "visits_once", "known_nodes")],
              data_refs=["input_1"], verification={"checker_id": "routing.tsp_cycle.v1", "input_alias": "input_1"})
    ref = unpack(register(engine, job, model))["problem_ref"]
    page = direct(engine, job, "list_capabilities", {"problem_ref": ref, "query": structured_solver.ROUTING_SOLVER})
    assert page["status"] == "succeeded", page
    option, = [row for row in page["data"]["items"] if row["id"] == structured_solver.ROUTING_SOLVER]
    assert option["available"] is False and option["reason_code"] == "DEPENDENCY_UNAVAILABLE"
    rejected(direct(engine, job, "run_solver", {"solver_id": structured_solver.ROUTING_SOLVER, "problem_ref": ref}),
             "DEPENDENCY_UNAVAILABLE")


def test_disabled_catalog_pair_not_replaced_by_default(tmp_path):
    engine, client = make_engine(tmp_path)
    store, first, second = _catalog(engine)  # synthetic qualification records only
    job = start(client, "دو پیکربندی مجزا")
    ref = unpack(register(engine, job, PROBLEM))["problem_ref"]
    page = direct(engine, job, "list_capabilities", {"problem_ref": ref, "query": DE})
    entries = [row for row in page["data"]["items"] if row["id"] == DE]
    assert {row["config_id"] for row in entries if row["available"]} == {first, second}
    store.set_configuration_availability(second, expected_disabled=False, disabled=True)
    rejected(direct(engine, job, "run_solver", {"solver_id": DE, "config_id": second, "problem_ref": ref}),
             "CATALOG_QUALIFICATION_REQUIRED")


def test_expired_deadline_keeps_run_status_without_starting_worker(monkeypatch):
    from time import monotonic
    from p_mc_optimizer.agent.problems import AgentProblem, numeric

    monkeypatch.setattr(numeric.subprocess, "Popen", lambda *a, **k: pytest.fail("expired deadline spawned worker"))
    problem = AgentProblem.model_validate({"variables": [{"name": "x", "type": "real", "lower": 0}],
                                          "objectives": [{"name": "f", "sense": "maximize", "expression": "x"}]})
    result = numeric._execute_child("run_solver", problem, {"solver_id": "scipy.linprog.highs", "seed": 1405},
                                    monotonic() - 1, 0.01, lambda: False, None)
    assert result["status"] == "timed_out"
    assert result["data"]["backend_status"] == "unknown"
    assert result["data"]["worker_started"] is False and result["data"]["candidates"] == []
    assert result["usage"]["objective_evaluations"] == 0
