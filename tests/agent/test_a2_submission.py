"""One explicit solve from either screen; retries reuse the committed job even after restart."""
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from pydantic import ValidationError

from p_mc_optimizer.agent.contracts import CreateJob
from p_mc_optimizer.ui import agent as ui
from test_assistant_api import ask, ledger, payload
from test_engine import checked, reply, setup

OPTIONS = dict(search=True, web=False, stale=False, review=False)
HEAD = {"Idempotency-Key": "a2-local-request"}


def no_model(*_):
    pytest.fail("creating or replaying a job must not dispatch the model")


def test_entry_defaults_and_manual_overrides_are_distinct():
    chat = ui._solve_request("example", conditional_limit=6000, **OPTIONS)
    manual = ui._solve_request("example", profile=True, adaptive=True, fe_limit=6000, **OPTIONS)
    assert chat["adaptive_evaluation_limit"] == 6000 and "budget_overrides" not in chat
    assert manual["budget_overrides"] == {"objective_evaluations": 6000}
    assert "adaptive_evaluation_limit" not in manual
    assert chat["execution_policy"] == manual["execution_policy"] == "adaptive_v1"
    assert chat["configuration_policy"] == manual["configuration_policy"] == "ela_de_v1"
    direct = CreateJob.model_validate(ui._solve_request("example", **OPTIONS))
    assert direct.search_allowed and not direct.web_allowed and not direct.allow_stale_sources
    assert direct.execution_policy == direct.configuration_policy == "off"
    assert direct.adaptive_evaluation_limit is None
    with pytest.raises(ValidationError):
        ui._solve_request("example", conditional_limit=6000, fe_limit=6000, **OPTIONS)
    with pytest.raises(ValidationError):
        ui._solve_request("example", conditional_limit=6000, fixed=True, **OPTIONS)


@pytest.mark.parametrize("search", [True, False])
def test_permission_controls_share_one_policy(search):
    args = dict(review=True, search=search, web=True, stale=True)
    for mode in (dict(conditional_limit=6000), dict(profile=True, adaptive=True), dict()):
        request = CreateJob.model_validate(ui._solve_request("test", **args, **mode))
        assert request.review_formulation
        assert request.search_allowed == request.web_allowed == request.allow_stale_sources == search


def test_idempotency_survives_consumed_file_and_restart(tmp_path, monkeypatch):
    engine, client = setup(tmp_path, no_model)
    uploaded = checked(client.post("/agent/artifacts", files={"file": ("items.csv", b"A,B\n2,1")}), 201)
    payload = {"message": "example", "upload_refs": [uploaded["artifact_ref"]]}
    job_id = checked(client.post("/agent/jobs", headers=HEAD, json=payload), 202)["job_id"]
    again, other = setup(tmp_path, no_model, init=False)
    monkeypatch.setattr(again.gateway, "agent_profile", no_model)
    # Normalized defaults and different JSON key order describe the same request.
    replay = other.post("/agent/jobs", headers=HEAD, json={"web_allowed": False, **payload})
    assert checked(replay, 202)["job_id"] == job_id
    for change in ({"message": "changed"}, {"upload_refs": []}, {"web_allowed": True},
                   {"budget_overrides": {"objective_evaluations": 120}}):
        conflict = other.post("/agent/jobs", headers=HEAD, json={**payload, **change})
        assert checked(conflict, 409)["error_code"] == "IDEMPOTENCY_CONFLICT"
    with engine.repo.connect() as conn:
        row = conn.execute("SELECT * FROM idempotency_records WHERE operation_scope='create_agent_job'").fetchone()
        assert row["idempotency_key"] != HEAD["Idempotency-Key"] and row["resource_id"] == job_id
        for table in ("agent_jobs", "agent_messages", "agent_events", "agent_uploads"):
            assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM agent_model_calls").fetchone()[0] == 0


def test_concurrent_posts_and_separate_sessions(tmp_path):
    engine, client = setup(tmp_path, no_model)
    def create(_):
        return checked(client.post("/agent/jobs", headers=HEAD, json={"message": "draft"}), 202)["job_id"]
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = set(pool.map(create, range(8)))
    assert len(ids) == 1
    headers = dict(HEAD, **{"X-PMC-Agent-Session": "another-independent-local-session"})
    separate = checked(client.post("/agent/jobs", headers=headers, json={"message": "draft"}), 202)
    assert separate["job_id"] not in ids
    legacy = [checked(client.post("/agent/jobs", json={"message": "draft"}), 202)["job_id"] for _ in range(2)]
    assert len(set(legacy)) == 2 and not ids.intersection(legacy)
    with engine.repo.connect() as conn:
        assert conn.execute("SELECT count(*) FROM agent_jobs").fetchone()[0] == 4


def test_failed_submission_rolls_back_key_and_upload(tmp_path):
    _, client = setup(tmp_path, no_model)
    ref = checked(client.post("/agent/artifacts", files={"file": ("items.csv", b"A,B\n2,1")}), 201)["artifact_ref"]
    bad = client.post("/agent/jobs", json={"message": "bad", "upload_refs": [ref, "missing"]}, headers=HEAD)
    assert bad.status_code == 409
    checked(client.post("/agent/jobs", json={"message": "corrected", "upload_refs": [ref]}, headers=HEAD), 202)


def test_chat_before_and_after_a_retried_job_stays_outside_solve_budget(tmp_path):
    def model(body):
        if "tools" in body:
            return reply(content={"kind": "final", "answer_type": "conceptual", "answer_markdown": "تحلیل ثبت شد."})
        return reply(content={"answer": "توضیح درخواست", "problem": None})

    engine, client = setup(tmp_path, model)
    ask(client, payload())
    request = ui._solve_request("فقط توضیح بده", **OPTIONS)
    request["budget_overrides"] = {"model_calls": 1}
    job = checked(client.post("/agent/jobs", json=request, headers=HEAD), 202)["job_id"]
    assert engine.run_one()
    before = checked(client.get(f"/agent/jobs/{job}/report"))
    assert before["termination_reason"] == "final_answer"
    assert before["usage"]["model_calls"] == 1 and before["usage"]["live_api_attempts"] == 0
    ask(client, payload(job_id=job))
    assert checked(client.post("/agent/jobs", json=request, headers=HEAD), 202)["job_id"] == job
    assert not engine.run_one()
    assert checked(client.get(f"/agent/jobs/{job}/report")) == before
    records = ledger(engine)
    assert len(records) == 3 and sum(row["job"] == job for row in records) == 1
    assert sum(row["purpose"] == "assistant_chat" and row["job"] is None for row in records) == 2


@pytest.mark.parametrize("assistant", [False, True])
def test_dropped_ui_response_reuses_key_and_upload_for_one_draft(monkeypatch, assistant, tmp_path):
    engine, client = setup(tmp_path, no_model)
    state = {}
    monkeypatch.setattr(ui, "st", SimpleNamespace(session_state=state, query_params={}, rerun=Mock()))
    entries, uploads = [], []
    def send(method, path, data=None, **kwargs):
        headers = {"X-PMC-Agent-Session": kwargs["agent_session"]}
        if path == "/agent/artifacts":
            uploads.append(kwargs["files"])
            return checked(client.post(path, files=kwargs["files"], headers=headers), 201)
        headers["Idempotency-Key"] = kwargs["idempotency_key"]
        result = checked(client.post(path, headers=headers, json=data), 202)
        entries.append((result["job_id"], kwargs["idempotency_key"]))
        return None if len(entries) == 1 else result
    files = [SimpleNamespace(name="items.csv", getvalue=lambda: b"A,B\n2,1")]
    callback = Mock() if assistant else None
    for _ in range(2):
        ui._submit(send, "draft", "example", files, on_created=callback, **OPTIONS)
    assert len(uploads) == 1 and len(entries) == 2 and entries[0] == entries[1]
    assert engine.get(entries[0][0])["status"] == "queued"
    if assistant:
        callback.assert_called_once_with(entries[0][0])
    else:
        ui.st.query_params.clear()
    ui._submit(send, "next", "example", files, on_created=callback, **OPTIONS)
    assert len(uploads) == 2 and entries[2][0] != entries[0][0] and entries[2][1] != entries[0][1]
