"""Provenance counts dispatch and response milestones separately."""
import json
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
import sys

import httpx
import pytest

from p_mc_optimizer.agent import capabilities, storage as db
from p_mc_optimizer.agent.model_usage import model_counts, provenance
from p_mc_optimizer.llm.agent_provider import send_once

from test_engine import QUADRATIC, checked, reply, result_of, setup, start, tool


def test_attempt_events_and_fixture_retry_are_saved_without_live_attempts(tmp_path):
    seen = []

    def model(request):
        seen.append(request)
        if len(seen) == 1:
            raise httpx.ReadTimeout("simulated transport timeout")
        return reply(content={"kind": "final", "answer_type": "conceptual", "answer_markdown": "پاسخ آزمایشی."})

    engine, client = setup(tmp_path, model)
    job = start(client, "مفهوم بهینه‌سازی را توضیح بده.")
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    usage = report["usage"]
    assert usage["model_calls"] == usage["model_call_records"] == usage["offline_model_calls"] == len(seen) == 2
    assert usage["live_api_attempts"] == usage["unknown_model_calls"] == 0
    assert usage["responses_received"] == 1
    with engine.repo.connect() as conn:
        rows = conn.execute("SELECT status,metadata FROM agent_model_calls WHERE job=? ORDER BY rowid", (job,))
        records = [provenance(json.loads(row["metadata"]), row["status"]) for row in rows]
        event_types = [json.loads(row[0])["type"] for row in
                       conn.execute("SELECT payload FROM agent_events WHERE job=? ORDER BY seq", (job,))]
    assert records == [{"execution_mode": "offline_fixture", "dispatch_started": True, "response_received": responded}
                       for responded in (False, True)]
    assert [name for name in event_types if name.startswith("model_")] == [
        "model_reserved", "model_sending", "model_reserved", "model_sending", "model_response_received",
    ]
    assert checked(client.get(f"/agent/jobs/{job}/report")) == report
    assert client.get(f"/agent/jobs/{job}/report?format=html").status_code == 200
    assert len(seen) == 2


def test_reserved_live_attempt_replay_and_legacy_have_distinct_meanings():
    rows = [{"status": status, "metadata": db.dump(metadata)} for status, metadata in [
        ("reserved", {"execution_mode": "live_api", "dispatch_started": False, "response_received": False}),
        ("outcome_unknown", {"execution_mode": "live_api", "dispatch_started": True, "response_received": False}),
        ("processed", {"execution_mode": "offline_fixture", "dispatch_started": True, "response_received": True}),
        ("processed", {"execution_mode": "replay", "dispatch_started": False, "response_received": False}),
        ("processed", {"model": "live_api"}),
    ]]
    assert model_counts(rows) == {
        "model_call_records": 5, "live_api_attempts": 1, "offline_model_calls": 1,
        "unknown_model_calls": 1, "replay_model_calls": 1, "responses_received": 2,
    }
    assert provenance({"model": "fixture"}) == {
        "execution_mode": "unknown_legacy", "dispatch_started": None, "response_received": False,
    }


def test_recovering_a_saved_response_records_replay_without_dispatch_or_budget(tmp_path):
    engine, client = setup(tmp_path, lambda _: pytest.fail("replay attempted model dispatch"))
    identity = start(client, "مفهوم را توضیح بده.", budget_overrides={"model_calls": 1})
    call = db.new_id()
    model_response = reply(content={"kind": "final", "answer_type": "conceptual", "answer_markdown": "پاسخ ذخیره‌شده."})
    metadata = {"execution_mode": "offline_fixture", "dispatch_started": True, "response_received": True}
    outcome = {"status": "received", "metadata": metadata, "raw": model_response.json()}
    with engine.repo.transaction() as conn:
        conn.execute("INSERT INTO agent_model_calls VALUES(?,?,?,?,?,?,?,?)",
                     (call, identity, "agent_turn", "received", "{}", db.dump(outcome), db.dump(metadata),
                      db.get_job(conn, identity)["created_at"]))
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{identity}/report"))
    assert report["termination_reason"] == "final_answer"
    usage = report["usage"]
    assert usage["model_call_records"] == usage["offline_model_calls"] == usage["responses_received"] == 1
    assert usage["replay_model_calls"] == 1 and usage["live_api_attempts"] == 0


def test_adapter_marks_http_response_even_when_provider_rejects_the_request():
    events = []

    def send(_):
        events.append("transport")
        return httpx.Response(400, json={"error": "invalid"})

    profile = SimpleNamespace(model="test", token_limit_field="max_tokens",
                              base_url="https://example.test/v1", max_output_tokens=10)
    result = send_once(profile, "unused", [], [], 10, 5, transport=httpx.MockTransport(send),
                       sanitize=lambda value: value, execution_mode="offline_fixture",
                       before_send=lambda _: events.append("reserved"), on_dispatch=lambda: events.append("dispatch"),
                       on_response=lambda: events.append("response"))
    assert events == ["reserved", "dispatch", "transport", "response"]
    assert result["status"] == "failed"
    assert provenance(result["metadata"]) == {
        "execution_mode": "offline_fixture", "dispatch_started": True, "response_received": True,
    }


def test_runtime_fingerprint_frozen_per_job_and_mismatch_rejects_compute(tmp_path, monkeypatch):
    seen = []

    def model(request):
        seen.append(request)
        if len(seen) == 1:
            return reply(calls=[tool("s", "run_solver", {"problem": QUADRATIC, "solver_id": "scipy.minimize.slsqp"})])
        assert result_of(request, "s")["error"]["code"] == "RUNTIME_ENVIRONMENT_CHANGED"
        return reply(content={"kind": "final", "answer_type": "conceptual", "answer_markdown": "محیط تغییر کرده است."})

    engine, client = setup(tmp_path, model)
    checked(client.put("/agent/settings/compute", json={"backend": "local_process"}))
    identity = start(client, "تابع را حل کن.")
    job = engine.get(identity)
    snapshot = job["runtime_environment"]
    assert snapshot["host"]["interpreter"] == str(Path(sys.executable).resolve())
    caps = engine.executor.capabilities(environment=snapshot)["items"]
    by_id = {item["id"]: item for item in caps}
    assert by_id["scipy"]["installed_version"] == version("scipy")
    assert by_id["jsonschema"]["installed_version"] == version("jsonschema")
    assert by_id["scipy.milp.highs"]["example_id"] == "D02"
    assert "صحیح" in by_id["scipy.milp.highs"]["keywords"]
    assert by_id["run_python"]["problem_families"] == []
    observed = capabilities._installed_libraries
    monkeypatch.setattr(capabilities, "_installed_libraries", lambda: {**observed(), "scipy": "changed"})
    assert job["runtime_environment"]["fingerprint"] != capabilities.environment_snapshot(
        "local_process", tmp_path)["fingerprint"]
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{identity}/report"))
    assert report["usage"]["known_objective_evaluations"] == 0 and len(seen) == 2
    assert engine.get(identity)["runtime_environment"] == snapshot
