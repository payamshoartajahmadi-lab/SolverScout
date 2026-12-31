"""A3 vs two P7 turns on the actual API and store; all providers and workers synthetic."""
import json
import os
from pathlib import Path
from types import SimpleNamespace

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.problems import mealpy_solver, numeric
from p_mc_optimizer.catalog import adapter, store as catalog_storage

from test_a2_cards import _cards, _page
from test_assistant_api import ask, context, ledger, payload
from test_assistant_automatic import _state
from test_engine import checked, reply, result_of, setup, start, tool
from test_p1_config_identity import DE, PROBLEM, _catalog
from test_p7_adaptive_integration import _assert_ref_integrity, _final_for, _forbid, _records, _verified_worker
from test_p8_catalog_admission import _qualify


ABC = "mealpy:swarm_based.ABC:OriginalABC"
BUDGET = {"objective_evaluations": 1501, "tool_invocations": 6, "model_calls": 7}
LIMITS = {"evaluation_limit": 500, "time_limit_seconds": 10}
REASON = "برای مقایسهٔ کیفیت دو پیکربندی مجاز با سهم برابر پیش از حل اصلی."
# Handwritten points and values for PROBLEM. No objective function is called.
SCORES = {(1., 3.): 1., (3., 2.): 4., (1., 1.): 1., (1., 2.): 0.}
CASES = {
    "first_wins": (DE, (1., 3.), (3., 2.), 1),
    "same_method_tie": (DE, (1., 3.), (1., 1.), 2),
    "different_methods": (ABC, (3., 2.), (1., 3.), 2),
}


@pytest.fixture(scope="module")
def controls():
    cases = {}
    yield cases
    root = os.environ.get("A3_CONTROL_OUTPUT")
    if root and cases.keys() == CASES.keys():
        path = Path(root) / "comparison.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        report = {"synthetic_only": True, "actual_api_calls": 0, "actual_solver_runs": 0,
                  "fresh_objective_evaluations": 0, "budget_per_job": BUDGET, "cases": cases}
        path.write_text(json.dumps(report, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def _run(path, monkeypatch, case, *, paired):
    other, a, b, position = CASES[case]
    points = [a, b, (1., 2.)]
    calls, trials, chats, state = [], [], [], {}

    def solver(request, **_):
        point = points[len(trials)]
        trials.append(request.trial)
        return SimpleNamespace(best=SimpleNamespace(x=list(point), objective_raw=SCORES[point]),
                               execution_status="completed", error=None, termination_reason="evaluation_budget",
                               history_complete=True, history_sha256="a" * 64,
                               successful_evaluations=500, started_evaluations=500)

    def verifier(operation, problem, args, *_):
        assert operation == "verify_solution" and len(trials) == 3
        return _verified_worker(problem, args, SCORES)

    def model(body):
        if "tools" not in body:
            chats.append(context(body)["selected_job"])
            return reply(content={"answer": "نتیجهٔ مقایسه بررسی شد.", "problem": None})
        calls.append(body)
        turn = len(calls)
        if turn == 1:
            return reply(calls=[tool("r", "register_problem", {"problem": PROBLEM})])
        if turn == 2:
            state["ref"] = result_of(body, "r")["data"]["problem_ref"]
            if other == DE:
                return _page(state["ref"])
            return reply(calls=[tool("cards", "list_capabilities", {"problem_ref": state["ref"], "query": "mealpy:"})])
        ref = state["ref"]
        if turn == 3:
            rows = result_of(body, "cards")["data"]["items"]
            cards = (_cards(body) if other == DE else
                     {r["config_id"]: r["card_ref"] for r in rows if r.get("card_ref") and r.get("config_id")})
            state["tokens"] = [cards[first], cards[second]]
            if paired:
                comparison = {"card_refs": state["tokens"], "reason": REASON, **LIMITS}
                return reply(calls=[tool("pair", "run_solver", {"problem_ref": ref, "comparison": comparison})])
        tokens = state["tokens"]
        if not paired and turn in (3, 4):
            if turn == 4:
                assert result_of(body, "p1")["status"] == "succeeded"
            stage = {"phase": "comparison", "peer_card_ref": tokens[4 - turn]}
            return reply(calls=[tool(f"p{turn - 2}", "run_solver", {"problem_ref": ref,
                               "card_ref": tokens[turn - 3], "adaptive_stage": stage, **LIMITS})])

        step = turn + int(paired)
        if step == 5:
            summary = _state(body)["adaptive_execution"]
            assert summary["comparison_status"] == "COMPLETE"
            assert [r["reported_objective_values"] for r in summary["stages"]] == [[SCORES[a]], [SCORES[b]]]
            assert summary["comparison_winner"] == expected
            if paired:
                received = result_of(body, "pair")
                assert received["status"] == "succeeded", received
                assert received["usage"]["objective_evaluations"] == 1000
                data = received["data"]
                assert data["comparison_status"] == "COMPLETE"
                winner = data["comparison_winner"]
                assert winner["card_ref"] == tokens[position - 1]
                assert (winner["solver_id"], winner["config_id"]) == order[position - 1]
                state["pilots"] = data["pilots"]
                chosen = winner["card_ref"]
            else:
                assert result_of(body, "p2")["status"] == "succeeded"
                chosen = tokens[[first, second].index(summary["comparison_winner"]["config_id"])]
            # No automatic main solve. Only the following provider turn requests it.
            assert len(trials) == 2
            return reply(calls=[tool("main", "run_solver", {"problem_ref": ref, "card_ref": chosen,
                         "adaptive_stage": {"phase": "main", "basis": "comparison"}, **LIMITS})])
        if step == 6:
            state["main"] = result_of(body, "main")["data"]["run_ref"]
            return reply(calls=[tool("v", "verify_solution", {"problem_ref": ref, "target_ref": state["main"]})])
        assert step == 7
        state["verify"] = result_of(body, "v")["data"]["verification_ref"]
        return reply(content=_final_for(ref, state["main"], state["verify"]))

    monkeypatch.setattr(mealpy_solver, "run_execution", solver)
    monkeypatch.setattr(numeric, "_execute_child", verifier)
    engine, client = setup(path, model)
    store, first, second = _catalog(engine)
    if other != DE:
        monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
        from qualification_fixtures import base_report
        monkeypatch.setattr(catalog_storage, "qualify_configuration", base_report)
        second = adapter.resolve_configuration(other).config_id
        _qualify(store, second)
    order = [(DE, first), (other, second)]
    expected = dict(zip(("solver_id", "config_id"), order[position - 1], strict=True))
    if SCORES[a] == SCORES[b]:
        assert min(order) == order[position - 1]
    job = start(client, "مقایسه و بررسی جواب", execution_policy="adaptive_v1", search_allowed=False,
                base_seed=1405, budget_overrides=BUDGET)
    assert engine.run_one()
    endpoint = f"/agent/jobs/{job}/report"
    report = checked(client.get(endpoint))
    assert report["termination_reason"] == "final_answer", report["termination_reason"]
    facts, usage = report["facts"], report["usage"]
    assert usage["model_calls"] == len(calls) == (6 if paired else 7)
    assert usage["tool_invocations"] == 6 and usage["unadmitted_tool_calls"] == 0
    assert usage["known_objective_evaluations"] == 1501 and usage["known_solver_objective_evaluations"] == 1500
    verification, = [row for row in facts["steps"] if row["tool"] == "verify_solution"]
    assert verification["usage"]["objective_evaluations"] == 1
    assert usage["live_api_attempts"] == usage["unknown_compute_calls"] == usage["reserved_compute_seconds"] == 0
    assert [(trial.implementation_id, trial.config_id) for trial in trials] == [*order, order[position - 1]]
    assert [t.seed for t in trials[:2]] == [1405, 1405]
    assert [t.evaluation_quota for t in trials] == [500, 500, 500]

    plans, outcomes = _records(engine, job, "execution_plan"), _records(engine, job, "execution_outcome")
    _assert_ref_integrity(engine, job, plans + outcomes)
    assert [p["phase"] for p in plans] == ["comparison", "comparison", "main", "verification"]
    assert [p["seconds"] for p in plans[:3]] == [10, 10, 10]
    assert [o["usage"]["objective_evaluations"] for o in outcomes] == [500, 500, 500, 1]
    assert all(o["settled"] and o["status"] == "succeeded" for o in outcomes)
    with engine.repo.connect() as conn:
        rows = list(conn.execute("SELECT * FROM agent_invocations WHERE job=? ORDER BY rowid", (job,)))
        messages = db.messages(conn, job)
    assert [r["tool"] for r in rows] == ["register_problem", "list_capabilities", "run_solver", "run_solver",
                                        "run_solver", "verify_solution"]
    assert [r["id"] for r in rows[2:]] == [p["invocation_id"] for p in plans]
    assert [r["id"] for r in rows[2:]] == [o["invocation_id"] for o in outcomes]
    assert (rows[2]["message_id"] == rows[3]["message_id"]) is paired
    ids = [r["tool_call_id"] for r in messages if r["role"] == "tool"]
    assert ids == ["r", "cards", *(["pair"] if paired else ["p1", "p2"]), "main", "v"]
    if paired:
        assert [p["comparison_pair"]["position"] for p in plans[:2]] == [1, 2]
        assert [p["comparison_pair"]["reason"] for p in plans[:2]] == [REASON, REASON]
        assert len(state["pilots"]) == 2
        for i, pilot in enumerate(state["pilots"]):
            assert (pilot["solver_id"], pilot["config_id"]) == order[i]
            assert pilot["status"] == "succeeded" and pilot["invocation_id"] == rows[i + 2]["id"]
            assert pilot["run_ref"] == outcomes[i]["run_ref"]
            assert pilot["reported_objective_values"] == [SCORES[points[i]]]
    else:
        assert all(not p.get("comparison_pair") for p in plans)

    selected, view = facts["selected"], facts["presentation"]
    assert facts["result_binding"]["status"] == "VERIFIED"
    assert selected["run"]["ref"] == state["main"] and selected["verification_ref"] == state["verify"]
    assert selected["run"]["config_id"] == expected["config_id"]
    html = client.get(endpoint + "?format=html")
    assert html.status_code == 200 and selected["candidate"]["ref"] in html.text
    assert "روش متمایز" in html.text and "پیکربندی متمایز" in html.text
    ask(client, payload(job_id=job))
    chat, = chats
    selection = chat["method_selection"]
    if paired:
        assert REASON in html.text and selection["comparison_reason"] == REASON
        assert db.dump(selection).count(REASON) == 1
    else:
        assert REASON not in html.text and "comparison_reason" not in selection
    counts = {"executions": 2, "distinct_methods": len({DE, other}), "distinct_configurations": 2}
    assert selection["comparison_counts"] == view["comparison_counts"] == counts
    assert selection["comparison_winner"] == expected and chat["method"]["name"] == expected["solver_id"]
    assert chat["validation_status"] == view["validation_status"] == "passed"
    assert chat["solution"] == view["solution"] == {"x": 1., "y": 2.}
    assert chat["objective_values"] == view["objective_values"] == [0.]
    assert sum(r["purpose"] == "assistant_chat" and r["job"] is None for r in ledger(engine)) == 1
    reopened, reader = setup(path, _forbid, init=False)
    reopened.recover()
    assert not reopened.run_one() and checked(reader.get(endpoint)) == report
    assert reader.get(endpoint + "?format=html").text == html.text

    comparable = {"pilot_scores": [SCORES[a], SCORES[b]], "counts": counts, "winner_position": position,
                  "method_order": [trial.implementation_id for trial in trials],
                  "configurations": [trial.configuration_snapshot for trial in trials],
                  "seeds": [trial.seed for trial in trials], "fe_per_stage": [500, 500, 500, 1],
                  "seconds_per_solve": [p["seconds"] for p in plans[:3]], "tool_invocations": usage["tool_invocations"],
                  "solution": view["solution"], "objective_values": view["objective_values"],
                  "verification": view["validation_status"], "html_json_reopened": True, "followup_chat_calls": len(chats)}
    return comparable, usage["model_calls"]


@pytest.mark.parametrize("case", CASES)
def test_one_request_and_two_turns_are_equivalent(tmp_path, monkeypatch, controls, case):
    legacy, previous = _run(tmp_path / "legacy", monkeypatch, case, paired=False)
    pair, current = _run(tmp_path / "paired", monkeypatch, case, paired=True)
    assert pair == legacy and previous - current == 1
    controls[case] = {**pair, "two_turn_model_calls": previous, "paired_model_calls": current,
                      "paired_reason_in_plans_html_and_chat": True}
