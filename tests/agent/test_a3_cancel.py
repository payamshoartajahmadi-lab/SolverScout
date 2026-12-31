"""Cancellation remains durable across process death, even inside a paired request."""
from contextlib import contextmanager

import pytest

from p_mc_optimizer.agent.engine import unresolved_compute
from p_mc_optimizer.agent.problems import mealpy_solver, numeric
from test_a3_recovery import ProcessLoss, _after_first_settlement, _assert_complete, _scenario
from test_engine import checked


def test_cancel_then_process_loss_between_pilots_is_terminal(tmp_path, monkeypatch):
    case = _scenario(tmp_path, monkeypatch)

    def cancel_then_crash():
        case.engine.cancel(case.job)
        assert case.engine.get(case.job)["cancel_requested"]
        raise ProcessLoss

    _after_first_settlement(case, monkeypatch, cancel_then_crash)
    with pytest.raises(ProcessLoss):
        case.engine.run_one()
    case.restart()
    report = checked(case.client.get(case.url + "/report"))
    assert report["status"] == "cancelled" and report["termination_reason"] == "user_cancelled"
    assert case.client.post(case.url + "/resume").status_code == 409
    assert not case.engine.run_one() and len(case.calls) == 3 and case.attempts == case.configs[:1]
    assert report["usage"]["known_objective_evaluations"] == 500
    assert report["usage"]["reserved_compute_seconds"] == report["usage"]["live_api_attempts"] == 0


def test_orderly_shutdown_between_pilots_remains_resumable(tmp_path, monkeypatch):
    case = _scenario(tmp_path, monkeypatch)
    _after_first_settlement(case, monkeypatch, case.engine.stop.set)
    assert case.engine.run_one()
    assert checked(case.client.get(case.url + "/report"))["status"] == "interrupted"
    case.restart()
    checked(case.client.post(case.url + "/resume"), 202)
    assert case.engine.run_one()
    _assert_complete(case)


def test_process_loss_after_both_pilots_recovers_only_pending_reply(tmp_path, monkeypatch):
    case = _scenario(tmp_path, monkeypatch)
    transaction = case.engine.repo.transaction

    @contextmanager
    def intercept():
        with transaction() as conn:
            yield conn
            settled = conn.execute(
                "SELECT count(*) FROM agent_invocations WHERE job=? AND tool='run_solver' AND status='succeeded'",
                (case.job,)).fetchone()[0]
        if settled == 2:
            raise ProcessLoss

    monkeypatch.setattr(case.engine.repo, "transaction", intercept)
    with pytest.raises(ProcessLoss):
        case.engine.run_one()
    assert case.attempts == case.configs and len(case.calls) == 3
    case.restart()
    checked(case.client.post(case.url + "/resume"), 202)
    assert case.engine.run_one()
    _assert_complete(case)


@pytest.mark.parametrize("fault", [ProcessLoss, RuntimeError])
@pytest.mark.parametrize("position", [1, 2])
def test_cancel_unknown_pilot_reconciles_without_continuing(tmp_path, monkeypatch, fault, position):
    case = _scenario(tmp_path, monkeypatch)
    original = mealpy_solver.run_execution

    def cancel_inside_worker(request, **kwargs):
        if len(case.attempts) + 1 != position:
            return original(request, **kwargs)
        case.attempts.append(request.trial.config_id)
        case.engine.cancel(case.job)
        raise fault

    monkeypatch.setattr(mealpy_solver, "run_execution", cancel_inside_worker)
    if fault == ProcessLoss:
        with pytest.raises(ProcessLoss):
            case.engine.run_one()
    else:
        assert case.engine.run_one()
    case.restart()
    pending = checked(case.client.get(case.url + "/report"))
    assert pending["status"] == "interrupted" and pending["termination_reason"] == "tool_outcome_unknown"
    assert pending["usage"]["reserved_compute_seconds"] == 10
    monkeypatch.setattr(numeric, "reconcile", lambda *_: False)
    assert case.client.post(case.url + "/resume").status_code == 409
    monkeypatch.setattr(numeric, "reconcile", lambda *_: True)
    checked(case.client.post(case.url + "/resume"), 202)
    assert case.client.post(case.url + "/resume").status_code == 409
    assert not case.engine.run_one()
    final = checked(case.client.get(case.url + "/report"))
    assert final["status"] == "cancelled" and final["termination_reason"] == "user_cancelled"
    assert case.attempts == case.configs[:position] and len(case.calls) == 3
    usage = final["usage"]
    assert usage["evaluation_coverage"] == "partial" and usage["known_objective_evaluations"] == 500 * (position - 1)
    assert usage["unknown_compute_seconds_charged"] == 10
    assert usage["reserved_compute_seconds"] == usage["unknown_compute_calls"] == usage["live_api_attempts"] == 0
    with case.engine.repo.connect() as conn:
        assert not unresolved_compute(conn)


def test_explicit_reconciliation_can_release_previous_cancelled_pair(tmp_path, monkeypatch):
    """Older A3 could record cancellation before resolving an in-flight worker."""
    from p_mc_optimizer.agent import storage as db

    case = _scenario(tmp_path, monkeypatch, lose_worker=1)
    with pytest.raises(ProcessLoss):
        case.engine.run_one()
    case.restart()
    with case.engine.repo.transaction() as conn:
        job = db.get_job(conn, case.job)
        job["cancel_requested"] = True
        case.engine.finish(conn, job, "cancelled", "user_cancelled")
        assert unresolved_compute(conn)
    monkeypatch.setattr(numeric, "reconcile", lambda *_: False)
    assert case.client.post(case.url + "/resume").status_code == 409
    monkeypatch.setattr(numeric, "reconcile", lambda *_: True)
    assert checked(case.client.post(case.url + "/resume"), 202)["status"] == "cancelled"
    assert case.client.post(case.url + "/resume").status_code == 409
    assert not case.engine.run_one() and len(case.calls) == 3 and len(case.attempts) == 1
    with case.engine.repo.connect() as conn:
        assert not unresolved_compute(conn)


@pytest.mark.parametrize("position", [0, 1])
def test_revoke_between_pilots_never_dispatches_a_substitute(tmp_path, monkeypatch, position):
    from p_mc_optimizer.catalog import CatalogStore
    from test_a3_recovery import _reply

    case = _scenario(tmp_path, monkeypatch)
    store = CatalogStore(case.engine.repo.path)

    def revoke():
        store.set_configuration_availability(case.configs[position], expected_disabled=False, disabled=True)

    _after_first_settlement(case, monkeypatch, revoke)
    assert case.engine.run_one()
    report = checked(case.client.get(case.url + "/report"))
    response = _reply(case)
    assert response["error"]["code"] == "INVALID_CARD_REFERENCE"
    assert response["data"]["comparison_status"] == "INCOMPLETE" and not response["data"]["comparison_winner"]
    assert case.attempts == case.configs[:1]
    assert report["usage"]["known_objective_evaluations"] == 500
