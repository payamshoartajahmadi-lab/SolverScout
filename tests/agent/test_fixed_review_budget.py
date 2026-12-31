"""Fixed-method review, real local SLSQP and isolated model transport."""
import json

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.llm import credentials

from test_a4_alias_workflow import SavedFixtureKeyring
from test_a4_review_protocol import BUDGET, CONFIRMATION, REQUEST, REVISION
from test_engine import QUADRATIC, checked, reply, result_of, setup, start, tool
from test_formulation_review import assert_waiting, decision
from test_local_workflow import select_local
from test_model_refs import _state

METHOD = "scipy.minimize.slsqp"
LIMITS = BUDGET | {"model_calls": 9, "active_seconds": 600}


def _names(body):
    return {row["function"]["name"] for row in body.get("tools", [])}


@pytest.mark.parametrize("repairs", [False, True], ids=["direct-card", "confirmation-and-stale-card"])
def test_review_reissues_card_and_preserves_verification_and_final(tmp_path, monkeypatch, repairs):
    keyring = SavedFixtureKeyring()
    monkeypatch.setattr(credentials, "_keyring_backend", lambda: keyring)
    calls, cards = [], []

    def solve(name, version, card):
        return reply(calls=[tool(name, "run_solver", {
            "problem_ref": version, "card_ref": card, "evaluation_limit": 100, "time_limit_seconds": 30,
            "parameters": {"x0": [0], "ftol": 1e-6, "maxiter": 100}, "seed": 1405,
        })])

    def model(body):
        calls.append(body)
        n = len(calls)
        state = _state(body)
        budget = state["fixed_method_budget"]
        assert state["remaining"]["model_calls"] == 10 - n
        assert budget["calls_after_solve_required"] == 2 and budget["calls_after_check_required"] == 1
        if n <= 4:
            assert "reviewed_method_card" not in state
        if n == 1:
            return reply(calls=[tool("register", "register_problem", {"problem": QUADRATIC})])
        if n == 2:
            return reply(calls=[tool("list", "list_capabilities", {"problem_ref": "problem_1", "query": METHOD})])
        if n == 3:
            cards.append(next(row["card_ref"] for row in result_of(body, "list")["data"]["items"]
                              if row["id"] == METHOD))
            return solve("proposal", "problem_1", cards[0])
        if n == 4:
            assert result_of(body, "proposal")["error"]["code"] == "FORMULATION_REVISION_REQUESTED"
            updated = QUADRATIC | {"variables": [QUADRATIC["variables"][0] | {"upper": 1}]}
            return reply(calls=[tool("change", "register_problem", {
                "problem": updated, "supersedes_ref": state["active_problem_alias"]})])
        assert state["active_problem_alias"] == "problem_2"
        if n <= solve_turn:
            card = state["reviewed_method_card"]
            assert card == result_of(body, "change")["data"]["reviewed_method_card"]
            assert card["card_ref"] != cards[0] and card["id"] == METHOD
            assert card["problem_alias"] == "problem_2" and card["revision"] == 2
            assert card["problem_ref"] == state["active_problem_ref"]
            assert budget["optional_turns_before_solve"] == 7 - n
            if repairs:
                if n == 5:
                    return reply(content=CONFIRMATION)
                if n == 6:
                    assert "FORMULATION_REVIEW_REQUIRED" in json.dumps(body["messages"])
                    return solve("stale", "problem_2", cards[0])
                error = result_of(body, "stale")["error"]
                assert error["code"] == "INVALID_CARD_REFERENCE" and error["details"]["reviewed_method_card"] == card
                assert "list_capabilities" not in _names(body)
            assert "run_solver" in _names(body) and budget["can_solve"]
            return solve("solve", "problem_2", card["card_ref"])
        assert "reviewed_method_card" not in state
        run = result_of(body, "solve")["data"]
        assert run["problem_ref"] == second["problem_ref"] and run["run_alias"] == "run_1"
        if n == solve_turn + 1:
            if repairs:
                assert _names(body) == {"verify_solution"} and not budget["can_solve"]
            return reply(calls=[tool("verify", "verify_solution", {
                "problem_ref": "problem_2", "target_ref": run["run_alias"]})])
        assert n == solve_turn + 2
        if repairs:
            assert "tools" not in body and "tool_choice" not in body
            assert state["final_response_reserved"] and not budget["can_verify"]
        verify = result_of(body, "verify")["data"]
        assert verify["verification_status"] == "verified_feasible"
        return reply(content={"kind": "final", "answer_type": "computed_result",
                              "answer_markdown": "آزمون آفلاین گزارش با بررسی مستقل.",
                              "problem_ref": "problem_2", "result_refs": ["run_1"],
                              "verification_refs": [verify["verification_alias"]]})

    solve_turn = 7 if repairs else 5
    engine, client = setup(tmp_path, model, storage_mode="os_keyring")
    select_local(client)
    job = start(client, REQUEST, review_formulation=True, fixed_method_requested=True,
                execution_policy="adaptive_v1", search_allowed=False, web_allowed=False, budget_overrides=LIMITS)
    route = f"/agent/jobs/{job}"
    assert engine.run_one()
    first = assert_waiting(client, job, calls=3, tools=2)["review"]["pending"]
    assert first["reviewed_method"] == {"solver_id": METHOD, "config_id": None}
    checked(client.post(route + "/review", json=decision(first, "revise", REVISION)), 202)
    assert engine.run_one()
    waiting = assert_waiting(client, job, calls=solve_turn, tools=3 + int(repairs))
    second = waiting["review"]["pending"]
    assert second["revision"] == 2 and second["problem_sha256"] != first["problem_sha256"]
    assert waiting["usage"]["known_objective_evaluations"] == waiting["usage"]["compute_seconds"] == 0
    assert not engine.run_one()
    engine, client = setup(tmp_path, model, init=False)
    engine.recover()
    assert client.post(route + "/review", json=decision(first)).status_code == 409
    checked(client.post(route + "/review", json=decision(second)), 202)
    assert engine.run_one() and not engine.run_one()
    report = checked(client.get(route + "/report"))
    assert report["termination_reason"] == "final_answer" and report["narrative_origin"] == "llm"
    assert report["final"]["problem_ref"] == second["problem_ref"]
    selected = report["facts"]["selected"]
    assert selected["candidate"]["values"]["x"] == pytest.approx(1, abs=1e-6)
    assert selected["check"]["objective_values"] == pytest.approx([6], abs=1e-6)
    assert report["usage"]["model_calls"] == len(calls) == solve_turn + 2
    assert report["usage"]["live_api_attempts"] == 0
    assert 1 < report["usage"]["known_objective_evaluations"] <= 101
    with engine.repo.connect() as conn:
        plans = db.refs(conn, job, "execution_plan")
        assert [(p["phase"], p["future_model_calls"], p["future_tools"]) for p in plans] == [
            ("direct", 2, 1), ("verification", 1, 0)]
        assert all(p["problem_ref"] == second["problem_ref"] for p in plans)
        assert conn.execute("SELECT count(*) FROM agent_invocations WHERE job=? AND tool='list_capabilities'",
                            (job,)).fetchone()[0] == 1
    assert checked(client.get(route + "/report")) == report


@pytest.mark.parametrize(("turns", "slots", "tool_name", "reason"), [
    (2, 10, "run_solver", "FIXED_METHOD_RESERVE_REQUIRED"),
    (4, 1, "run_solver", "FIXED_METHOD_RESERVE_REQUIRED"),
    (3, 10, "list_capabilities", "FIXED_METHOD_RESERVE_REQUIRED"),
    (2, 10, "register_problem", "FIXED_METHOD_RESERVE_REQUIRED"),
    (1, 10, "verify_solution", "FINAL_RESPONSE_RESERVED"),
])
def test_fixed_reserve_enforced_even_if_model_ignores_offered_tools(tmp_path, turns, slots, tool_name, reason):
    calls = []

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            assert tool_name not in _names(body)
            args = {"problem": QUADRATIC, "solver_id": METHOD} if tool_name == "run_solver" else {}
            return reply(calls=[tool("ignored", tool_name, args)])
        assert result_of(body, "ignored")["error"]["code"] == reason
        return reply(content={"kind": "final", "answer_type": "partial_result",
                              "answer_markdown": "سهم کافی برای بررسی و گزارش باقی نمانده است."})

    engine, client = setup(tmp_path, model)
    job = start(client, REQUEST, review_formulation=True, fixed_method_requested=True,
                budget_overrides=LIMITS | {"model_calls": turns, "tool_invocations": slots})
    assert engine.run_one()
    state = checked(client.get(f"/agent/jobs/{job}"))
    assert state["status"] == "completed" and not state["review"]["pending"]
    assert state["usage"]["known_objective_evaluations"] == state["usage"]["tool_invocations"] == 0
    assert state["usage"]["unadmitted_tool_calls"] == 1
    assert state["usage"]["model_calls"] == len(calls) == min(2, turns)
    assert state["usage"]["live_api_attempts"] == 0
    assert state["termination_reason"] == ("budget_exhausted" if turns == 1 else "final_answer")
