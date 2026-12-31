"""An amended problem must not inherit the previous revision's comparison."""
import pytest

from p_mc_optimizer.agent import storage as db

from test_a2_cards import _cards, _done, _page
from test_assistant_automatic import _state
from test_engine import checked, reply, result_of, setup, start, tool
from test_p1_config_identity import PROBLEM, _catalog
from test_p2_configuration_profile import _solver


@pytest.mark.parametrize("mode", ["pair", "two_turn", "one_pilot"])
def test_revision_clears_model_comparison_but_keeps_history_and_cost(tmp_path, monkeypatch, mode):
    trials, calls, state = _solver(monkeypatch), [], {}
    revised = {**PROBLEM, "objectives": [{**PROBLEM["objectives"][0], "expression": "x**2+y**2"}]}
    limits = {"evaluation_limit": 500, "time_limit_seconds": 10}
    count = 1 if mode == "one_pilot" else 2

    def model(body):
        calls.append(body)
        turn = len(calls)
        if turn == 1:
            return reply(calls=[tool("r", "register_problem", {"problem": PROBLEM})])
        if turn == 2:
            state["ref"] = result_of(body, "r")["data"]["problem_ref"]
            return _page(state["ref"])
        if turn == 3:
            cards = _cards(body)
            state["tokens"] = [cards[first], cards[second]]
            if mode == "pair":
                return reply(calls=[tool("pair", "run_solver", {"problem_ref": state["ref"], "comparison": {
                    "card_refs": state["tokens"], "reason": "مقایسهٔ دو اندازهٔ جمعیت", **limits}})])
        if turn == 3 or (turn == 4 and mode == "two_turn"):
            return reply(calls=[tool(f"pilot{turn}", "run_solver", {
                "problem_ref": state["ref"], "card_ref": state["tokens"][turn - 3], **limits,
                "adaptive_stage": {"phase": "comparison", "peer_card_ref": state["tokens"][4 - turn]}})])
        if turn == 4 + int(mode == "two_turn"):
            state["before"] = _state(body)["adaptive_execution"]
            return reply(calls=[tool("update", "register_problem", {
                "problem": revised, "supersedes_ref": state["ref"]})])
        assert turn == 5 + int(mode == "two_turn")
        state["new_ref"] = result_of(body, "update")["data"]["problem_ref"]
        state["after"] = _state(body)
        return _done()

    engine, client = setup(tmp_path, model)
    _, first, second = _catalog(engine)
    job = start(client, "ویرایش تابع پس از مقایسه", execution_policy="adaptive_v1", search_allowed=False,
                budget_overrides={"objective_evaluations": 1501})
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer" and report["usage"]["live_api_attempts"] == 0
    assert state["new_ref"] != state["ref"] and state["after"]["latest_problem"]["ref"] == state["new_ref"]
    assert [t.config_id for t in trials] == [first, second][:count]
    assert report["usage"]["known_objective_evaluations"] == 500 * count
    assert state["after"]["remaining"]["objective_evaluations"] == 1501 - 500 * count
    with engine.repo.connect() as conn:
        plans = db.refs(conn, job, "execution_plan")
        assert len(plans) == count and all(p["problem_ref"] == state["ref"] for p in plans)
        assert len(db.refs(conn, job, "execution_outcome")) == count
    if count == 2:
        assert state["before"]["comparison_status"] == "COMPLETE"
        assert state["before"]["comparison_winner"]["config_id"] == min(first, second)
    else:
        assert state["before"]["pending_comparison"]["config_id"] == second
    current = state["after"]["adaptive_execution"]
    assert current["comparison_status"] == "NOT_RUN"
    assert current["stages"] == []
    assert current.get("comparison_winner") is None and current.get("pending_comparison") is None
