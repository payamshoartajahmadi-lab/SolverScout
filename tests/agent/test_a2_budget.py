"""One ledger for discovery, model state, admission and settlement, with mock workers."""
import json

import pytest

from p_mc_optimizer.agent import adaptive_execution as execution, configuration_profile as ela, storage as db
from p_mc_optimizer.agent.problems import numeric, scipy_solver

from test_engine import QUADRATIC, checked, reply, result_of, setup, start, tool
from test_p5_dispatch_guards import direct, make_engine, register, rejected, unpack
from test_p7_adaptive_integration import _final_for, _native_solve, _verified_worker


@pytest.mark.parametrize(("requested", "granted"), [(None, 12), (6, 6), (13, 12), (30, 12)])
def test_direct_solve_leaves_one_check_before_clipping_the_request(tmp_path, monkeypatch, requested, granted):
    balances, workers, state = [], [], {}

    def worker(operation, problem, args, _start, timeout, *_):
        workers.append((operation, args["evaluation_limit"], timeout))
        if operation == "run_solver":
            return _native_solve(args, {"x": 3.0}, 2.0, count=granted)
        return _verified_worker(problem, args, {(3.0,): 2.0})

    def model(body):
        context = next(row["content"] for row in body["messages"]
                       if row["role"] == "user" and row["content"].startswith("وضعیت ثبت‌شده"))
        balances.append(json.loads(context.split("\n", 1)[1])["remaining"])
        if len(balances) == 1:
            args = {"solver_id": scipy_solver.SLSQP, "problem": QUADRATIC}
            if requested is not None:
                args["evaluation_limit"] = requested
            return reply(calls=[tool("solve", "run_solver", args)])
        if len(balances) == 2:
            state.update(result_of(body, "solve")["data"])
            return reply(calls=[tool("check", "verify_solution", {"problem_ref": state["problem_ref"],
                                                                   "target_ref": state["run_ref"]})])
        return reply(content=_final_for(state["problem_ref"], state["run_ref"],
                                        result_of(body, "check")["data"]["verification_ref"]))

    monkeypatch.setattr(numeric, "_execute_child", worker)
    engine, client = setup(tmp_path, model)
    job = start(client, "حل و سپس بررسی مستقل", budget_overrides={
        "objective_evaluations": 13, "compute_seconds": 20, "verification_reserve_seconds": 5})
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer"
    assert [(op, fe) for op, fe, _ in workers] == [("run_solver", granted), ("verify_solution", 13 - granted)]
    assert workers[0][2] == 15 and workers[1][2] > 15
    assert [r["objective_evaluations"] for r in balances] == [13, 13 - granted, 12 - granted]
    assert [r["solver_objective_evaluations"] for r in balances] == [12, 12 - granted, max(0, 11 - granted)]
    assert balances[0]["compute_seconds"] == 20 and balances[0]["solver_seconds"] == 15
    dispatched = next(row for row in report["facts"]["routing_decision"]["decisions"] if row["decision"] == "dispatch")
    assert dispatched["remaining_budget"]["objective_evaluations"] == 13
    assert dispatched["remaining_budget"]["solver_objective_evaluations"] == granted
    assert report["usage"]["known_objective_evaluations"] == granted + 1
    assert report["usage"]["live_api_attempts"] == 0


def test_last_fe_is_available_to_check_only(tmp_path, monkeypatch):
    monkeypatch.setattr(numeric, "execute", lambda *_a, **_kw: pytest.fail("worker reached"))
    engine, client = make_engine(tmp_path)
    job = start(client, "فقط یک ارزیابی", budget_overrides={"objective_evaluations": 1})
    ref = unpack(register(engine, job, QUADRATIC))["problem_ref"]
    page = unpack(direct(engine, job, "list_capabilities", {"problem_ref": ref}))
    assert page["routing"]["recommended"] is None
    rejected(direct(engine, job, "run_solver", {"solver_id": scipy_solver.SLSQP, "problem_ref": ref}),
             "BUDGET_EXHAUSTED")
    with engine.repo.connect() as conn:
        assert engine.executor.remaining_budget(conn, engine.get(job), {"tool": "verify_solution"})["objective_evaluations"] == 1


def test_older_verification_and_current_reservation_do_not_consume_the_next_reserve(tmp_path):
    engine, client = make_engine(tmp_path)
    identity = start(client, "صورت‌بندی جدید")
    job = {"job_id": identity, "budget": {"compute_seconds": 30, "active_seconds": 24,
           "verification_reserve_seconds": 7}, "active_seconds": 3,
           "unknown_active_seconds_charged": 5, "unknown_compute_seconds_charged": 10}
    with engine.repo.transaction() as conn:
        db.add_ref(conn, identity, "verification", {"problem_ref": "older-revision"})
        conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
            "self", identity, db.new_id(), "self", "run_solver", "{}", "reserved", 9, 0, None, "now"))
        book = execution.ledger(conn, job)
        assert book["reserved_seconds"] == book["reserved_active_seconds"] == 9
        assert book["free_compute_seconds"] == 11 and book["free_active_seconds"] == 7
        assert execution.remaining_budget(book, job["budget"])["solver_seconds"] == 0
        available = engine.executor.remaining_budget(conn, job, {"id": "self", "tool": "run_solver", "fe_remaining": 17})
        assert available["compute_seconds"] == 9 and available["objective_evaluations"] == 17
        assert available["evaluation_coverage"] == "complete"
        check = engine.executor.remaining_budget(conn, job, {"id": "self", "tool": "verify_solution"})
        assert check["compute_seconds"] == 16 and check["objective_evaluations"] is None


@pytest.mark.parametrize("total", [1001, 2001])
def test_profile_and_discovery_see_full_fe_and_interrupted_sampling_is_charged_once(tmp_path, total):
    engine, client = make_engine(tmp_path)
    identity = start(client, "نمونه‌گیری")
    job = {"job_id": identity, "configuration_policy": ela.POLICY, "budget": {"objective_evaluations": total}}
    with engine.repo.transaction() as conn:
        for name in ("list_capabilities", ela.TOOL):
            assert engine.executor.remaining_budget(conn, job, {"tool": name})["objective_evaluations"] == total
        job["profile_sampling"] = {"invocation_id": "sampling", "known_started": 11}
        conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
            "sampling", identity, db.new_id(), "profile", ela.TOOL, "{}", "outcome_unknown", 10, 0, None, "now"))
        book = execution.ledger(conn, job)
        usage = engine.usage(conn, job)
        assert book["free_fe"] == total - ela.PROFILE_FE
        assert usage["known_profile_objective_evaluations"] == book["known_fe"] == 11
        assert usage["unknown_profile_objective_evaluations"] == book["unknown_fe_charged"] == 489
        assert usage["evaluation_coverage"] == "partial"
        assert execution.remaining_budget(book, job["budget"])["solver_objective_evaluations"] == 0
        assert "usage" not in book
