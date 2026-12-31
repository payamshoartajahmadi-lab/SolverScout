"""One provider call, two durable pilots. All providers, credentials and trials are fixtures."""
from contextlib import contextmanager
import json
from types import SimpleNamespace

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.problems import mealpy_solver, numeric
from p_mc_optimizer.llm import credentials

from test_a2_cards import _cards, _done, _page
from test_a4_alias_workflow import SavedFixtureKeyring
from test_engine import checked, reply, result_of, setup, start, tool
from test_formulation_review import assert_waiting, decision
from test_p1_config_identity import PROBLEM, _catalog
from test_p2_configuration_profile import _solver
from test_p7_adaptive_integration import _forbid, _records


class ProcessLoss(BaseException):
    """Simulate process exit without accidentally running an exception handler."""


def _scenario(tmp_path, monkeypatch, *, review=False, lose_worker=None):
    keyring = SavedFixtureKeyring()
    monkeypatch.setattr(credentials, "_keyring_backend", lambda: keyring)
    _solver(monkeypatch)
    successful_trial = mealpy_solver.run_execution
    case = SimpleNamespace(calls=[], attempts=[])

    def trial(request, **kwargs):
        case.attempts.append(request.trial.config_id)
        if len(case.attempts) == lose_worker:
            raise ProcessLoss
        return successful_trial(request, **kwargs)

    def model(body):
        case.calls.append(body)
        if len(case.calls) == 1:
            return reply(calls=[tool("register", "register_problem", {"problem": PROBLEM})])
        if len(case.calls) == 2:
            case.ref = result_of(body, "register")["data"]["problem_ref"]
            return _page(case.ref)
        if len(case.calls) == 3:
            cards = _cards(body)
            case.request = {"problem_ref": case.ref, "comparison": {
                "card_refs": [cards[i] for i in case.configs], "evaluation_limit": 500,
                "time_limit_seconds": 10, "reason": "اثر اندازهٔ جمعیت را با بذر و سهم یکسان بسنج."}}
            return reply(calls=[tool("pair", "run_solver", case.request)])
        assert len(case.calls) == 4
        return _done()

    monkeypatch.setattr(mealpy_solver, "run_execution", trial)
    monkeypatch.setattr(numeric, "_execute_child", _forbid)
    engine, client = setup(tmp_path, model, storage_mode="os_keyring")
    _, first, second = _catalog(engine)
    case.configs = [first, second]
    case.job = start(client, "دو تنظیم را مقایسه کن.", execution_policy="adaptive_v1", review_formulation=review,
                     search_allowed=False, budget_overrides={"objective_evaluations": 1501, "model_calls": 8})
    case.url = f"/agent/jobs/{case.job}"
    case.engine, case.client = engine, client

    def restart():
        case.engine, case.client = setup(tmp_path, model, init=False)
        case.engine.recover()

    case.restart = restart
    return case


def _invocations(case):
    with case.engine.repo.connect() as conn:
        return [dict(row) for row in conn.execute(
            "SELECT * FROM agent_invocations WHERE job=? AND tool='run_solver' ORDER BY rowid", (case.job,))]


def _reply(case):
    assert len(case.calls) == 4
    with case.engine.repo.connect() as conn:
        stored = db.messages(conn, case.job)
    response = result_of(case.calls[-1], "pair")
    for messages in (stored, case.calls[-1]["messages"]):
        sent = [c for m in messages for c in m.get("tool_calls") or () if c["function"]["name"] == "run_solver"]
        assert len(sent) == 1 and sent[0]["id"] == "pair"
        assert json.loads(sent[0]["function"]["arguments"]) == case.request
        replies = [m for m in messages if m.get("tool_call_id") in ("pair", "peer:pair")]
        assert len(replies) == 1 and replies[0]["tool_call_id"] == "pair"
        assert json.loads(replies[0]["content"]) == response
    return response


def _assert_complete(case):
    report = checked(case.client.get(case.url + "/report"))
    assert report["termination_reason"] == "final_answer"
    assert report["usage"]["known_solver_objective_evaluations"] == 1000
    assert report["usage"]["model_calls"] == report["usage"]["tool_invocations"] == 4
    assert report["usage"]["live_api_attempts"] == 0
    assert case.attempts == case.configs
    left, right = _invocations(case)
    assert left["message_id"] == right["message_id"] and left["id"] != right["id"]
    assert [left["call_id"], right["call_id"]] == ["pair", "peer:pair"]
    plans = _records(case.engine, case.job, "execution_plan")
    assert [p["invocation_id"] for p in plans] == [left["id"], right["id"]]
    assert [p["comparison_pair"]["position"] for p in plans] == [1, 2]
    assert [p["chosen"]["config_id"] for p in plans] == case.configs
    assert all(p["problem_ref"] == case.ref and p["quota"] == 500 and p["seconds"] == 10 for p in plans)
    assert plans[0]["seed"] == plans[1]["seed"]
    response = _reply(case)
    assert response["status"] == "succeeded"
    data = response["data"]
    assert data["comparison_status"] == "COMPLETE" and len(data["pilots"]) == 2
    assert data["comparison_winner"]["config_id"] == min(case.configs)
    assert not case.engine.run_one() and checked(case.client.get(case.url + "/report")) == report


def _after_first_settlement(case, monkeypatch, callback):
    """Inject a fault only *after* the durable transaction commits, before reserving the peer."""
    transaction = case.engine.repo.transaction
    fired = False

    @contextmanager
    def intercepted():
        nonlocal fired
        with transaction() as conn:
            yield conn
            settled = not fired and conn.execute(
                "SELECT status FROM agent_invocations WHERE job=? AND call_id='pair' AND tool='run_solver'",
                (case.job,)).fetchone()
        if settled and settled[0] == "succeeded":
            fired = True
            callback()

    monkeypatch.setattr(case.engine.repo, "transaction", intercepted)


def test_restart_after_first_pilot_resumes_only_its_unstarted_peer(tmp_path, monkeypatch):
    case = _scenario(tmp_path, monkeypatch)

    def crash():
        raise ProcessLoss

    _after_first_settlement(case, monkeypatch, crash)
    with pytest.raises(ProcessLoss):
        case.engine.run_one()
    left, = _invocations(case)
    assert left["status"] == "succeeded" and case.attempts == case.configs[:1]
    assert len(case.calls) == 3
    case.restart()
    interrupted = checked(case.client.get(case.url + "/report"))
    assert interrupted["status"] == "interrupted"
    assert interrupted["usage"]["known_objective_evaluations"] == 500
    assert interrupted["usage"]["reserved_compute_seconds"] == 0
    checked(case.client.post(case.url + "/resume"), 202)
    assert case.client.post(case.url + "/resume").status_code == 409
    assert case.engine.run_one()
    assert _invocations(case)[0] == left
    _assert_complete(case)


@pytest.mark.parametrize("action", ["approve", "revise"])
def test_pair_review_is_one_durable_decision_for_the_same_request(tmp_path, monkeypatch, action):
    case = _scenario(tmp_path, monkeypatch, review=True)
    assert case.engine.run_one()
    pending = assert_waiting(case.client, case.job, calls=3, tools=2)["review"]["pending"]
    assert pending["problem_ref"] == case.ref and pending["tool_call_id"] == "pair"
    assert not _invocations(case) and not case.attempts
    case.restart()
    assert not case.engine.run_one()
    assert assert_waiting(case.client, case.job, calls=3, tools=2)["review"]["pending"] == pending
    route = case.url + "/review"
    assert case.client.post(route, json=decision(pending) | {"problem_sha256": "0" * 64}).status_code == 409
    payload = decision(pending, action, "دامنه را تغییر بده." if action == "revise" else None)
    for _ in range(2):
        checked(case.client.post(route, json=payload), 202)
    assert len(case.calls) == 3 and not case.attempts
    assert case.engine.run_one()
    if action == "approve":
        _assert_complete(case)
        assert all(i["message_id"] == pending["assistant_message_id"] for i in _invocations(case))
    else:
        result = _reply(case)
        assert result["status"] == "rejected" and result["error"]["code"] == "FORMULATION_REVISION_REQUESTED"
        assert not case.attempts and not _invocations(case) and not _records(case.engine, case.job, "execution_plan")
        assert checked(case.client.get(case.url + "/report"))["usage"]["known_objective_evaluations"] == 0
        assert case.client.post(route, json=decision(pending)).status_code == 409


def test_cancellation_between_pilots_preserves_first_charge_and_prevents_peer(tmp_path, monkeypatch):
    case = _scenario(tmp_path, monkeypatch)
    _after_first_settlement(case, monkeypatch, lambda: case.engine.cancel(case.job))
    assert case.engine.run_one()
    report = checked(case.client.get(case.url + "/report"))
    assert report["status"] == "cancelled" and len(case.calls) == 3
    assert case.attempts == case.configs[:1]
    assert report["usage"]["known_objective_evaluations"] == 500
    assert report["usage"]["reserved_compute_seconds"] == 0
    assert not case.engine.run_one()


@pytest.mark.parametrize("position", [1, 2])
def test_unknown_pilot_is_not_repeated_or_credited_as_winner(tmp_path, monkeypatch, position):
    case = _scenario(tmp_path, monkeypatch, lose_worker=position)
    with pytest.raises(ProcessLoss):
        case.engine.run_one()
    case.restart()
    interrupted = checked(case.client.get(case.url + "/report"))
    assert interrupted["termination_reason"] == "tool_outcome_unknown"
    assert interrupted["usage"]["evaluation_coverage"] == "partial"
    assert interrupted["usage"]["reserved_compute_seconds"] == 10
    monkeypatch.setattr(numeric, "reconcile", lambda *_: False)
    assert case.client.post(case.url + "/resume").status_code == 409
    monkeypatch.setattr(numeric, "reconcile", lambda *_: True)
    checked(case.client.post(case.url + "/resume"), 202)
    assert case.engine.run_one()
    assert case.attempts == case.configs[:position]
    report = checked(case.client.get(case.url + "/report"))
    assert report["usage"]["known_objective_evaluations"] == 500 * (position - 1)
    assert report["usage"]["unknown_compute_seconds_charged"] == 10
    assert report["usage"]["reserved_compute_seconds"] == 0
    assert report["usage"]["evaluation_coverage"] == "partial"
    result = _reply(case)
    assert result["data"]["comparison_status"] == "INCOMPLETE"
    assert not result["data"].get("comparison_winner")


def test_native_comparison_changed_during_review_cannot_dispatch_after_restart(tmp_path, monkeypatch):
    case = _scenario(tmp_path, monkeypatch, review=True)
    assert case.engine.run_one()
    pending = assert_waiting(case.client, case.job, calls=3, tools=2)["review"]["pending"]
    with case.engine.repo.transaction() as conn:
        key = (case.job, pending["assistant_message_id"])
        saved = json.loads(conn.execute("SELECT payload FROM agent_messages WHERE job=? AND id=?", key).fetchone()[0])
        function = saved["tool_calls"][0]["function"]
        request = json.loads(function["arguments"])
        assert request == case.request
        # Keep both derived pilot arguments identical. The native justification is bound too.
        request["comparison"]["reason"] = "دلیل دیگری که کاربر بازبینی نکرده است."
        function["arguments"] = json.dumps(request)
        conn.execute("UPDATE agent_messages SET payload=? WHERE job=? AND id=?", (db.dump(saved), *key))
    case.restart()
    checked(case.client.post(case.url + "/review", json=decision(pending)), 202)
    assert case.engine.run_one()
    assert len(case.calls) == 4 and not case.attempts and not _invocations(case)
    responses = [m for m in case.calls[-1]["messages"] if m.get("tool_call_id") in ("pair", "peer:pair")]
    assert len(responses) == 1 and responses[0]["tool_call_id"] == "pair"
    result = json.loads(responses[0]["content"])
    assert result["status"] == "rejected" and result["error"]["code"] == "COMPARISON_REQUEST_CHANGED"
    assert not _records(case.engine, case.job, "execution_plan")
    report = checked(case.client.get(case.url + "/report"))
    assert report["usage"]["known_objective_evaluations"] == report["usage"]["reserved_compute_seconds"] == 0
