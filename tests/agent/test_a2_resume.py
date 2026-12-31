"""Recovered reservations retain previously reported consumption, including direct jobs."""
import json

import pytest

from p_mc_optimizer.agent import adaptive_execution as execution, storage as db
from p_mc_optimizer.agent.problems import numeric
from p_mc_optimizer.agent.tools import rejection
from test_engine import checked, setup, start


@pytest.mark.parametrize("known,elapsed,spent", [(11, 3., 2.), (None, 3., 2.), (4, 12., 11.), (None, 0., 0.)])
def test_unplanned_interrupt_retains_prior_usage_once(tmp_path, monkeypatch, known, elapsed, spent):
    engine, client = setup(tmp_path, lambda _: pytest.fail("reconciliation cannot call the model"))
    monkeypatch.setattr(numeric, "reconcile", lambda *_: True)
    key = start(client, "اجرای مستقیم", budget_overrides={
        "active_seconds": 40, "compute_seconds": 40, "objective_evaluations": 100})
    invocation = db.new_id()
    saved = rejection("run_solver", invocation, "UNKNOWN", "وقفه", status="outcome_unknown")
    saved["usage"].update(elapsed_seconds=elapsed, compute_seconds=spent, objective_evaluations=known,
                          evaluation_accounting="partial" if known is not None else "unmetered")
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, key)
        job.update(status="interrupted", active_seconds=elapsed)
        db.update_job(conn, job)
        conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (invocation, key, "batch", "run", "run_solver", "{}", "outcome_unknown", 10., 0,
                      db.dump(saved), "now"))
        before = execution.ledger(conn, job)
    route = f"/agent/jobs/{key}/resume"
    checked(client.post(route), 202)
    assert client.post(route).status_code == 409
    with engine.repo.connect() as conn:
        job = db.get_job(conn, key)
        after = execution.ledger(conn, job)
        result = json.loads(conn.execute("SELECT result FROM agent_invocations WHERE job=?", (key,)).fetchone()[0])
        assert result["status"] == "failed" and result["usage"] == saved["usage"]
        assert after["coverage"] == before["coverage"] == "partial"
        assert after["free_compute_seconds"] == before["free_compute_seconds"] == 40 - max(10, spent)
        assert after["free_active_seconds"] == before["free_active_seconds"] == 40 - max(10, elapsed)
        assert after["known_fe"] == before["known_fe"] == (known or 0)
        assert after["total_fe"] is None and not after["unresolved"]
        assert execution.remaining_budget(after, job["budget"])["solver_objective_evaluations"] == 0
        assert engine.usage(conn, job)["model_calls"] == 0
