"""Model calls, qualifications and numerical results are offline fixtures."""
import json

import pytest

from p_mc_optimizer.agent import storage as db, tools
from p_mc_optimizer.agent.contracts import tool_definitions
from p_mc_optimizer.agent.problems import numeric

from test_engine import checked, reply, result_of, setup, start, tool
from test_formulation_review import decision
from test_p1_config_identity import DE, PROBLEM, _catalog, _capture_numeric
from test_p2_configuration_profile import _solver
from test_p7_adaptive_integration import _final_for, _verified_worker


def _page(ref):
    return reply(calls=[tool("cards", "list_capabilities", {"problem_ref": ref, "query": DE})])


def _cards(body):
    rows = result_of(body, "cards")["data"]["items"]
    return {row["config_id"]: row["card_ref"] for row in rows if row["available"] and row["id"] == DE}


def _done():
    return reply(content={"kind": "final", "answer_type": "conceptual", "answer_markdown": "پایان بررسی."})


def test_card_wire_contract_and_compaction():
    def schema(**kw):
        return next(t["function"]["parameters"] for t in tool_definitions(**kw)
                    if t["function"]["name"] == "run_solver")

    direct = schema()
    assert "card_ref" in direct["properties"] and "solver_id" not in direct.get("required", [])
    assert "AdaptiveStage" not in direct["$defs"]
    enabled = schema(execution_policy="adaptive_v1")
    assert "peer_card_ref" in enabled["$defs"]["AdaptiveStage"]["properties"]
    card = {"id": DE, "config_id": "1"*64, "card_ref": "card_" + "a"*20, "parameters": {"huge": "x"*10000}}
    assert tools.compact_capability_card(card)["card_ref"] == card["card_ref"]


@pytest.mark.parametrize("mutation", ["none", "disabled", "runtime", "policy", "substitute"])
def test_reviewed_card_replays_exact_nondefault_or_stops(tmp_path, monkeypatch, mutation):
    captured = _capture_numeric(monkeypatch)
    state, calls = {}, []

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("r", "register_problem", {"problem": PROBLEM})])
        if len(calls) == 2:
            state["ref"] = result_of(body, "r")["data"]["problem_ref"]
            return _page(state["ref"])
        cards = _cards(body)
        assert set(cards) == {default, alternate} and len(set(cards.values())) == 2
        state["cards"] = cards
        return reply(calls=[tool("solve", "run_solver", {"problem_ref": state["ref"],
                                                          "card_ref": cards[alternate], "evaluation_limit": 8})])

    engine, client = setup(tmp_path, model)
    store, default, alternate = _catalog(engine)
    job = start(client, "بازبینی", review_formulation=True, budget_overrides={"model_calls": 3})
    assert engine.run_one()
    route = f"/agent/jobs/{job}"
    pending = checked(client.get(route))["review"]["pending"]
    assert pending["catalog_configuration"]["config_id"] == alternate and not captured
    assert pending["request_sha256"] == db.digest({"solver_id": DE, "config_id": alternate,
                                                  "problem_ref": state["ref"], "evaluation_limit": 8})
    if mutation == "disabled":
        store.set_configuration_availability(alternate, expected_disabled=False, disabled=True)
    if mutation == "runtime":
        original = tools.environment_snapshot
        monkeypatch.setattr(tools, "environment_snapshot", lambda *a: dict(original(*a), fingerprint="e"*64))
    if mutation == "policy":
        monkeypatch.setattr(tools.routing, "POLICY_VERSION", "different-policy")
    if mutation == "substitute":
        with engine.repo.transaction() as conn:
            row = conn.execute("SELECT payload FROM agent_messages WHERE job=? AND id=?",
                               (job, pending["assistant_message_id"])).fetchone()
            text = row["payload"].replace(state["cards"][alternate], state["cards"][default])
            conn.execute("UPDATE agent_messages SET payload=? WHERE job=? AND id=?",
                         (text, job, pending["assistant_message_id"]))
    restarted, client = setup(tmp_path, lambda _: pytest.fail("unexpected model call"), init=False)
    restarted.recover()
    checked(client.post(route + "/review", json=decision(pending)), 202)
    assert restarted.run_one()
    report = checked(client.get(route + "/report"))
    solve = next(row for row in report["facts"]["steps"] if row["tool"] == "run_solver")
    if mutation == "none":
        trial, = captured
        assert trial.config_id == alternate and trial.configuration_snapshot["pop_size"] == 40
        assert solve["status"] == "succeeded" and solve["catalog_configuration"]["config_id"] == alternate
    else:
        assert not captured and solve["status"] == "rejected"
        assert solve["error"]["code"] in {"INVALID_CARD_REFERENCE", "CATALOG_CONFIGURATION_CHANGED"}
        assert report["usage"]["known_objective_evaluations"] == 0
    assert not restarted.run_one() and checked(client.get(route + "/report")) == report


def test_two_cards_keep_both_exact_configurations_and_separate_stages(tmp_path, monkeypatch):
    trials = _solver(monkeypatch)
    state, calls = {}, []

    def verify(operation, problem, args, *_):
        assert operation == "verify_solution"
        return _verified_worker(problem, args, {(-1., 1.): -1.})

    monkeypatch.setattr(numeric, "_execute_child", verify)

    def model(body):
        calls.append(body)
        n = len(calls)
        if n == 1:
            return reply(calls=[tool("r", "register_problem", {"problem": PROBLEM})])
        if n == 2:
            state["ref"] = result_of(body, "r")["data"]["problem_ref"]
            return _page(state["ref"])
        ref = state["ref"]
        if n == 3:
            state["cards"] = _cards(body)
        cards = state["cards"]
        if n in (3, 4):
            current, peer = (first, second) if n == 3 else (second, first)
            return reply(calls=[tool(f"p{n}", "run_solver", {
                "problem_ref": ref, "card_ref": cards[current], "evaluation_limit": 500, "time_limit_seconds": 10,
                "adaptive_stage": {"phase": "comparison", "peer_card_ref": cards[peer]},
            })])
        if n == 5:
            assert result_of(body, "p3")["status"] == result_of(body, "p4")["status"] == "succeeded"
            return reply(calls=[tool("main", "run_solver", {
                "problem_ref": ref, "card_ref": cards[min(cards)], "evaluation_limit": 500, "time_limit_seconds": 10,
                "adaptive_stage": {"phase": "main", "basis": "comparison"},
            })])
        if n == 6:
            state["run"] = result_of(body, "main")["data"]["run_ref"]
            return reply(calls=[tool("verify", "verify_solution", {"problem_ref": ref, "target_ref": state["run"]})])
        return reply(content=_final_for(ref, state["run"], result_of(body, "verify")["data"]["verification_ref"]))

    engine, client = setup(tmp_path, model)
    _, first, second = _catalog(engine)
    job = start(client, "مقایسه", execution_policy="adaptive_v1", budget_overrides={"objective_evaluations": 1501})
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer"
    assert [t.config_id for t in trials] == [first, second, min(first, second)]
    assert report["usage"]["known_objective_evaluations"] == 1501
    assert report["usage"]["live_api_attempts"] == 0
    with engine.repo.connect() as conn:
        args = [json.loads(json.loads(row[0])["raw"]) for row in conn.execute(
            "SELECT arguments FROM agent_invocations WHERE job=? AND tool='run_solver' ORDER BY rowid", (job,))]
    assert [a["adaptive_stage"]["peer_config_id"] for a in args[:2]] == [second, first]
    assert all(a["solver_id"] == DE and "card_ref" not in db.dump(a) for a in args)


def test_alias_scope_conflicts_and_stale_revision_never_dispatch(tmp_path, monkeypatch):
    calls, state = [], {}

    def model(body):
        calls.append(body)
        n = len(calls)
        if n in (1, 4):
            return reply(calls=[tool("r", "register_problem", {"problem": PROBLEM})])
        if n in (2, 5):
            state["ref"] = result_of(body, "r")["data"]["problem_ref"]
            return _page(state["ref"])
        if n == 3:
            state["foreign"] = _cards(body)[first]
            return _done()
        ref = state["ref"]
        if n == 6:
            cards = _cards(body)
            state["old"] = cards[first]
            assert cards[first] != state["foreign"]
            base = {"problem_ref": ref, "card_ref": cards[first]}
            peer = {"phase": "comparison", "peer_card_ref": cards[second], "peer_config_id": first}
            return reply(calls=[
                tool("unknown", "run_solver", {**base, "card_ref": "card_" + "0"*20}),
                tool("foreign", "run_solver", {**base, "card_ref": state["foreign"]}),
                tool("wrong_method", "run_solver", {**base, "solver_id": "scipy.minimize.slsqp"}),
                tool("wrong_config", "run_solver", {**base, "config_id": second}),
                tool("wrong_peer", "run_solver", {**base, "adaptive_stage": peer}),
            ])
        if n == 7:
            for key in ("unknown", "foreign", "wrong_method", "wrong_config", "wrong_peer"):
                result = result_of(body, key)
                assert result["status"] == "rejected"
                assert result["error"]["code"] == ("INVALID_CARD_REFERENCE" if key in ("unknown", "foreign")
                                                   else "CARD_REFERENCE_CONFLICT")
                assert "list_capabilities" in result["error"]["details"]["repair_hint"]
            return reply(calls=[tool("r2", "register_problem", {
                "problem": {**PROBLEM, "title": "صورت‌بندی دوم"}, "supersedes_ref": ref,
            })])
        if n == 8:
            new = result_of(body, "r2")["data"]["problem_ref"]
            assert new != ref
            return reply(calls=[tool("stale", "run_solver", {"problem_ref": new, "card_ref": state["old"]}),
                                tool("old", "run_solver", {"problem_ref": ref, "card_ref": state["old"]})])
        assert result_of(body, "stale")["error"]["code"] == "INVALID_CARD_REFERENCE"
        assert result_of(body, "old")["error"]["code"] == "INVALID_CARD_REFERENCE"
        return _done()

    engine, client = setup(tmp_path, model)
    _, first, second = _catalog(engine)
    monkeypatch.setattr(numeric, "execute", lambda *_a, **_k: pytest.fail("unexpected dispatch"))
    start(client, "اول")
    assert engine.run_one()
    job = start(client, "دوم", execution_policy="adaptive_v1")
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert len(calls) == 9 and report["termination_reason"] == "final_answer"
    assert report["usage"]["known_objective_evaluations"] == 0
