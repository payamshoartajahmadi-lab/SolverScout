"""Recovery checks with durable SQLite state and a controlled provider."""
from pathlib import Path
from threading import Thread

from filelock import Timeout

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.engine import computation_lock
from p_mc_optimizer.agent.tools import rejection
from p_mc_optimizer.persistence.repository import utc_now

from test_engine import checked, reply, result_of, setup, start, tool


def test_abandoned_invocation_keeps_ledger_and_recovers_batch(tmp_path, monkeypatch):
    from p_mc_optimizer.agent.problems import numeric

    admit = []
    complete = []
    known = False
    completed_invocation = db.new_id()
    abandoned_invocation = db.new_id()
    assistant_id = db.new_id()

    def model(body):
        previous = result_of(body, "already-done")
        assert previous["invocation_id"] == completed_invocation
        assert previous["error"]["code"] == "FIXTURE_ALREADY_SAVED"
        reconciled = result_of(body, "abandoned")
        assert reconciled["invocation_id"] == abandoned_invocation
        assert reconciled["error"]["code"] == "EXECUTION_INTERRUPTED"
        assert result_of(body, "new-with-no-budget")["error"]["code"] == "BUDGET_EXHAUSTED"
        complete.append(body)
        return reply(content={"kind": "final", "answer_type": "conceptual",
                              "answer_markdown": "مصرف و نتیجهٔ ذخیره‌شده حفظ شد."})

    engine, client = setup(tmp_path, model)
    job = start(client, "آزمون ادامه", budget_overrides={"tool_invocations": 2, "model_calls": 2})
    with engine.repo.transaction() as conn:
        state = db.get_job(conn, job)
        state.update(status="running", pending_batch=assistant_id, ordinal=1)
        db.update_job(conn, state)
        db.message(conn, job, assistant_id, {"role": "assistant", "content": None, "tool_calls": [
            tool("already-done", "list_capabilities", {}),
            tool("abandoned", "run_solver", {}),
            tool("new-with-no-budget", "list_capabilities", {}),
        ]})
        conn.execute("INSERT INTO agent_model_calls VALUES(?,?,?,?,?,?,?,?)",
                     (assistant_id, job, "agent_turn", "processed", "{}", "{}", "{}", utc_now()))
        saved = rejection("list_capabilities", completed_invocation, "FIXTURE_ALREADY_SAVED", "آزمون آفلاین")
        conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (completed_invocation, job, assistant_id, "already-done", "list_capabilities",
                      db.dump({"raw": "{}"}), saved["status"], 0, None, db.dump(saved), utc_now()))
        conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                     (abandoned_invocation, job, assistant_id, "abandoned", "run_solver",
                      db.dump({"raw": "{}"}), "reserved", 2, 0, None, utc_now()))

    def reconcile(directory, identity):
        assert Path(directory) == tmp_path.resolve()
        assert identity == abandoned_invocation
        return known

    monkeypatch.setattr(numeric, "reconcile", reconcile)
    monkeypatch.setattr(engine.executor, "run", lambda *args, **kwargs: admit.append(args))
    engine.recover()
    interrupted = checked(client.get(f"/agent/jobs/{job}"))
    assert interrupted["status"] == "interrupted"
    assert interrupted["termination_reason"] == "tool_outcome_unknown"
    assert interrupted["usage"]["reserved_compute_seconds"] == 2
    assert interrupted["usage"]["model_calls"] == 1
    assert client.post(f"/agent/jobs/{job}/resume").status_code == 409
    second_job = start(client, "کار بعدی در صف")
    assert not engine.run_one()
    assert engine.get(second_job)["status"] == "queued"
    assert not admit and not complete

    known = True
    checked(client.post(f"/agent/jobs/{job}/resume"), 202)
    assert engine.run_one()
    final = checked(client.get(f"/agent/jobs/{job}/report"))
    assert final["termination_reason"] == "final_answer", final
    assert final["usage"]["model_calls"] == 2
    assert final["usage"]["tool_invocations"] == 2
    assert final["usage"]["unadmitted_tool_calls"] == 1
    assert final["usage"]["reserved_compute_seconds"] == 0
    assert final["usage"]["unknown_active_seconds_charged"] == 2
    assert final["usage"]["unknown_compute_seconds_charged"] == 2
    assert final["usage"]["compute_seconds"] == 0
    assert final["usage"]["evaluation_coverage"] == "partial"
    assert len(complete) == 1 and not admit


def test_model_send_cap_and_computation_lock(tmp_path):
    provider_sends = []

    def model(body):
        provider_sends.append(body)
        return reply(calls=[tool("once", "list_capabilities", {"limit": 1})])

    engine, client = setup(tmp_path, model)
    job = start(client, "آزمون سقف مدل", budget_overrides={"model_calls": 1})
    lock_outcome = []

    def another_worker():
        try:
            with computation_lock(engine.repo):
                lock_outcome.append("acquired")
        except Timeout:
            lock_outcome.append("blocked")

    with computation_lock(engine.repo):
        competing = Thread(target=another_worker)
        competing.start()
        competing.join(timeout=2)
        assert not competing.is_alive()
        assert lock_outcome == ["blocked"]
        assert engine.run_one()

    result = checked(client.get(f"/agent/jobs/{job}/report"))
    assert result["termination_reason"] == "budget_exhausted", result
    assert result["usage"]["model_calls"] == 1
    assert result["usage"]["tool_invocations"] == 1
    assert len(provider_sends) == 1
    assert client.post(f"/agent/jobs/{job}/resume").status_code == 409
    second_job = start(client, "کار بعدی در صف")
    assert not engine.run_one()
    assert engine.get(second_job)["status"] == "queued"
