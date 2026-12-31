"""Paired admission over in-memory records only. No provider or numerical worker."""
import json
import sqlite3

import pytest

from p_mc_optimizer.agent import adaptive_execution as ae, routing, routing_records, storage as db
from p_mc_optimizer.agent.contracts import AgentProblem, Budget
from p_mc_optimizer.agent.method_cards import card_refs
from scripts.p11_replay import ABC, DE, JOB, _card, _settle
from test_engine import tool
from test_p1_config_identity import PROBLEM


@pytest.fixture
def pair_db():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    budget = Budget(objective_evaluations=1501, model_calls=3, tool_invocations=5).model_dump()
    job = {"job_id": JOB, "status": "running", "active_problem_ref": "model", "base_seed": 1405,
           "execution_policy": "adaptive_v1", "budget": budget, "runtime_environment": {"fingerprint": db.digest("env")}}
    conn.execute("INSERT INTO agent_jobs VALUES(?,?,?)", (JOB, job["status"], db.dump(job)))
    model = AgentProblem.model_validate(PROBLEM).model_dump(mode="json")
    db.add_ref(conn, JOB, "problem", {"revision": 1, "problem": model}, identity="model", content_digest=db.digest(model))
    problem = db.get_ref(conn, JOB, "model", {"problem"})
    cards = [_card(DE), _card(ABC)]
    tokens = list(card_refs(job, problem, cards, job["runtime_environment"]).values())
    items = [{"id": card["solver_id"], "config_id": card["config_id"], "card_ref": token}
             for card, token in zip(cards, tokens)]
    conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
        "discovery", JOB, "prior", "page", "list_capabilities", "{}", "succeeded", 0, None,
        db.dump({"data": {"items": items}}), "now"))
    request = {"card_refs": tokens, "reason": "مقایسهٔ دو پیکربندی", "evaluation_limit": 500, "time_limit_seconds": 10}
    calls = [tool("pair", "run_solver", {"problem_ref": "model", "comparison": request})]
    db.message(conn, JOB, "decision", {"role": "assistant", "tool_calls": calls})
    pair = {"position": 1, "provider_call_id": "pair", "request_sha256": db.digest(calls),
            "card_refs": tokens, "reason": request["reason"]}
    try:
        yield conn, job, problem, cards, pair
    finally:
        conn.close()


def _admit(fixture, position, *, pair_changes=None, message="decision", manual=False, swap=False):
    conn, job, problem, cards, pair = fixture
    pair = {**pair, "position": position, **(pair_changes or {})}
    identity = f"pilot-{position}"
    chosen, peer = cards if (position == 1) != swap else cards[::-1]
    call = {"tool": "run_solver", "id": identity, "timeout": 10, "message_id": message,
            "catalog_configuration": chosen}
    metadata = {} if manual else {"comparison_pair": pair}
    call.update(metadata)
    conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
        identity, JOB, message, "pair" if position == 1 else "peer:pair", "run_solver", db.dump(metadata),
        "reserved", 10, position, None, "now"))
    classification = dict(routing.classify_problem(problem), eligible=cards)
    route = routing_records.record_decision(conn, job, problem, classification=classification, decision="dispatch",
                                            proposed=chosen, invocation_id=identity)
    args = {"problem_ref": "model", "solver_id": chosen["solver_id"], "config_id": chosen["config_id"],
            "evaluation_limit": 500, "time_limit_seconds": 10, "adaptive_stage": {
                "phase": "comparison", "peer_config_id": peer["config_id"], "peer_solver_id": peer["solver_id"]}}
    return ae.admit(conn, job, call, args, problem, route, {"objective_evaluations": 500})


def _finish(fixture, plan, *, count=500):
    conn, job, problem, _, _ = fixture
    card = plan["chosen"]
    run = dict(problem_ref="model", problem_revision=1, problem_sha256=problem["sha256"],
               execution_plan_ref=plan["ref"], execution_plan_sha256=plan["sha256"],
               solver_id=card["solver_id"], solver_version=card["version"], seed=plan["seed"],
               status="succeeded", trusted=True, origin="registered_solver", parameters=card["parameters"],
               successful_evaluations=count, evaluation_limit=500, history_complete=True,
               certificate_hash=card["certificate_hash"], qualification_sha256=card["qualification_sha256"],
               catalog_hash=card["catalog_hash"], config_id=card["config_id"], base_config_id=card["config_id"],
               effective_config_id=card["config_id"], candidate_refs=[], invocation_id=plan["invocation_id"],
               reported_objective_values=[float(plan["comparison_pair"]["position"])])
    ref = db.add_ref(conn, JOB, "run", run)
    _settle(conn, job, {"id": plan["invocation_id"], "tool": "run_solver"}, dict(run, run_ref=ref), count)


def test_exact_pair_reserves_two_workers_but_no_model_between_them(pair_db):
    conn, _, _, cards, pair = pair_db
    first = _admit(pair_db, 1)
    assert first["future_model_calls"] == first["future_tools"] == 3
    assert first["future_comparison_main_fe"] > 500 and first["verification_reserve_fe"] == 1
    assert not ae.completed_pair_pilot(conn, JOB, "decision", dict(pair, position=2))
    _finish(pair_db, first)
    second = _admit(pair_db, 2)
    assert second["future_model_calls"] == 3 and second["future_tools"] == 2
    assert second["prior_plan_ref"] == first["ref"] and second["prior_plan_sha256"] == first["sha256"]
    assert second["comparison_pair"] == dict(pair, position=2)
    _finish(pair_db, second)
    assert ae._comparison_winner(conn, JOB, [first, second]) == cards[0]
    assert not ae.completed_pair_pilot(conn, JOB, "decision", dict(pair, position=2))


@pytest.mark.parametrize("change", ["message", "reason", "order", "hash", "step", "cost", "run", "route", "short", "active"])
def test_peer_requires_matching_durable_first_pilot(pair_db, change):
    conn, job, _, _, pair = pair_db
    first = _admit(pair_db, 1)
    _finish(pair_db, first, count=499 if change == "short" else 500)
    message = "decision"
    if change == "message":
        message = "other"
    elif change == "reason":
        pair["reason"] = "changed"
    elif change == "order":
        pair["card_refs"].reverse()
    elif change == "hash":
        pair["request_sha256"] = "0" * 64
    elif change == "step":
        conn.execute("UPDATE agent_invocations SET call_id='other' WHERE id='pilot-1'")
    elif change == "cost":
        record = conn.execute("SELECT result FROM agent_invocations WHERE id='pilot-1'").fetchone()
        result = json.loads(record["result"])
        result["usage"]["objective_evaluations"] = 499
        conn.execute("UPDATE agent_invocations SET result=? WHERE id='pilot-1'", (db.dump(result),))
    elif change in {"run", "route"}:
        conn.execute("UPDATE agent_refs SET digest='damaged' WHERE kind=?", ("run" if change == "run" else "routing_decision",))
    elif change == "active":
        db.update_job(conn, dict(job, active_problem_ref="another-problem"))
    assert not ae.completed_pair_pilot(conn, JOB, message, dict(pair, position=2))
    with pytest.raises(db.RefError) as err:
        _admit(pair_db, 2, message=message)
    assert err.value.code == ("P7_COMPARISON_MISMATCH" if change == "active" else "P7_COMPARISON_INCOMPLETE")
    assert len(db.refs(conn, JOB, "execution_plan")) == 1


@pytest.mark.parametrize("change", ["manual", "wrong_pair", "boolean_position", "different_card", "missing_message"])
def test_no_first_leg_exception_for_unbound_metadata_or_manual_request(pair_db, change):
    conn, _, _, _, _ = pair_db
    if change == "missing_message":
        conn.execute("DELETE FROM agent_messages")
    altered = {"provider_call_id": "foreign"} if change == "wrong_pair" else {}
    if change == "boolean_position":
        altered["position"] = True
    with pytest.raises(db.RefError) as error:
        _admit(pair_db, 1, pair_changes=altered, manual=change == "manual", swap=change == "different_card")
    assert error.value.code == ("P7_BUDGET_EXHAUSTED" if change == "manual" else "P7_COMPARISON_MISMATCH")
    assert not db.refs(conn, JOB, "execution_plan")


@pytest.mark.parametrize("message", ["decision", "other"])
def test_paired_start_cannot_be_completed_by_an_ordinary_pilot(pair_db, message):
    conn, job, *_ = pair_db
    _finish(pair_db, _admit(pair_db, 1))
    assert ae.model_summary(conn, job)["pending_comparison"] is None
    with pytest.raises(db.RefError) as error:
        _admit(pair_db, 2, manual=True, message=message)
    assert error.value.code == ("P7_STAGE_LIMIT" if message == "decision" else "P7_COMPARISON_MISMATCH")
    assert len(db.refs(conn, JOB, "execution_plan")) == 1


def test_raw_input_cannot_authorize_a_paired_exception(pair_db):
    conn, job, problem, _, pair = pair_db
    call = {"id": "missing", "tool": "run_solver"}
    with pytest.raises(db.RefError) as error:
        ae.admit(conn, job, call, {"comparison_pair": pair}, problem, None, {})
    assert error.value.code == "P7_COMPARISON_MISMATCH"
    assert not db.refs(conn, JOB, "execution_plan")
