"""Use the actual native campaign runner and reference verification with a fake clock."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from p_mc_optimizer.agent import report as agent_report
from p_mc_optimizer.api import create_app
from scripts.p3_live_acceptance import DispatchBudget, MODEL, PROFILE_URL
from test_engine import HEADERS, PROFILE, SECRET, TOKEN, checked, start


@pytest.mark.parametrize("expires_during_reference_validation", [False, True])
def test_native_response_publication_obeys_deadline_after_reference_validation(
    tmp_path, monkeypatch, expires_during_reference_validation,
):
    time = [0]
    guard = DispatchBudget(tmp_path, clock=lambda: time[0])
    guard.case = "B"
    outputs = []
    reported = {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}
    final = {"kind": "final", "answer_type": "conceptual", "answer_markdown": "متن پاسخ آزمایشی"}

    def fake_exchange(_, deadline):
        outputs.append(deadline.expires_at)
        return httpx.Response(200, json={
            "choices": [{"message": {"role": "assistant", "content": json.dumps(final)}, "finish_reason": "stop"}],
            "usage": reported,
        })

    real_check = agent_report.check_final

    def check(*args, **kwargs):
        real_check(*args, **kwargs)
        if expires_during_reference_validation:
            time[0] = 91

    monkeypatch.setattr(agent_report, "check_final", check)
    app = create_app(
        tmp_path / "state", TOKEN, agent_autostart=False, agent_campaign_guard=guard.admit_agent_send,
        transport=httpx.MockTransport(lambda req: guard.send(fake_exchange, req)),
    )
    client = TestClient(app, headers=HEADERS)
    binding = checked(client.put("/settings/llm/profile", json={
        **PROFILE, "base_url": PROFILE_URL, "model": MODEL, "expected_revision": None,
    }))
    checked(client.put("/settings/llm/credential", json={
        "profile_id": binding["profile"]["profile_id"], "profile_revision": binding["profile"]["revision"],
        "expected_credential_generation": binding["credential_status"]["credential_generation"],
        "api_key": SECRET, "storage_mode": "session", "target_job_id": None,
    }))
    identity = start(client, "فقط مفهوم را توضیح بده", search_allowed=False, web_allowed=False)
    endpoint = f"/agent/jobs/{identity}"
    assert app.state.agent.run_one()
    job = checked(client.get(endpoint))
    report = checked(client.get(endpoint + "/report"))
    assert outputs == [90] and guard.counts == {"A": 0, "B": 1}
    usage = job["usage"]
    assert usage["offline_model_calls"] == 1 and usage["live_api_attempts"] == 0
    assert usage["known_input_tokens"] == 3 and usage["known_output_tokens"] == 2 and usage["unknown_token_calls"] == 0
    with app.state.agent.repo.connect() as conn:
        row = conn.execute("SELECT status,response FROM agent_model_calls WHERE job=?", (identity,)).fetchone()
    stored = json.loads(row["response"])
    assert stored["metadata"]["usage"] == reported
    assert "dispatch_deadline" not in stored
    if expires_during_reference_validation:
        assert job["status"] == "failed" and report["final"] is None
        assert row["status"] == "outcome_unknown" and stored["raw"] is None
        assert guard.blocked == "P3_REQUEST_DEADLINE"
        events = checked(client.get(endpoint + "/events"))["events"]
        assert any(event.get("code") == guard.blocked for event in events)
    else:
        assert job["status"] == "completed" and report["final"]["answer_type"] == "conceptual"
        assert row["status"] == "processed" and guard.blocked is None
