"""Use the real Agent and campaign gate with simulated provider responses."""

import json

import httpx
import pytest
from fastapi.testclient import TestClient

from p_mc_optimizer.api import create_app
from scripts.p3_live_acceptance import DispatchBudget, MODEL, PROFILE_URL
from test_engine import HEADERS, PROFILE, SECRET, TOKEN, checked, start


ZERO = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
QUESTION = {"kind": "ask_user", "message_fa": "کران را مشخص کنید.",
            "questions": [{"id": "bound", "text_fa": "کران متغیر چیست؟"}]}


def _reply(content, usage):
    payload = {"choices": [{"message": {"role": "assistant", "content": content}, "finish_reason": "stop"}]}
    if usage is not None:
        payload["usage"] = usage
    return httpx.Response(200, json=payload)


@pytest.mark.parametrize(("first", "stop_reason"), [
    (None, "P3_PROVIDER_USAGE_UNKNOWN"),
    ({"prompt_tokens": 0}, "P3_PROVIDER_USAGE_UNKNOWN"),
    ("network", "P3_PROVIDER_OUTCOME_UNKNOWN"),
    (ZERO, None),
])
def test_campaign_checks_usage_before_real_engine_repair_or_retry(tmp_path, first, stop_reason):
    guard = DispatchBudget(tmp_path)
    guard.case = "B"
    sends = []

    def fake_provider(request, _deadline):
        body = json.loads(request.content)
        assert body["tools"]
        sends.append(body)
        if len(sends) == 1:
            if first == "network":
                raise httpx.ReadError("synthetic read failure", request=request)
            return _reply("not-json", first)
        return _reply(json.dumps(QUESTION, ensure_ascii=False), ZERO)

    app = create_app(
        tmp_path / "state", TOKEN, agent_autostart=False, agent_campaign_guard=guard.admit_agent_send,
        transport=httpx.MockTransport(lambda request: guard.send(fake_provider, request)),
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
    identity = start(client, "کران مشخص نشده است", search_allowed=False, web_allowed=False,
                     budget_overrides={"model_calls": 3})
    route = f"/agent/jobs/{identity}"
    assert app.state.agent.run_one()
    job = checked(client.get(route))
    count = 1 if stop_reason else 2
    assert len(sends) == guard.counts["B"] == job["usage"]["offline_model_calls"] == count
    assert job["usage"]["model_call_records"] == count
    assert job["usage"]["live_api_attempts"] == job["usage"]["known_objective_evaluations"] == 0
    assert job["usage"]["unknown_token_calls"] == int(stop_reason is not None)
    assert guard.blocked == stop_reason
    ledger = [json.loads(line) for line in guard.ledger.read_text().splitlines()]
    assert len(ledger) == 2 * count and ledger[0]["event"] == "reserved"
    assert ledger[1]["usage"] == (None if first == "network" else first)
    if stop_reason:
        assert ledger[1]["usage_status"] == "unknown"
        assert job["status"] == "failed"
        events = checked(client.get(route + "/events"))["events"]
        assert any(row.get("code") == stop_reason for row in events)
        guard.case = "A"
        request = httpx.Request("POST", PROFILE_URL + "/chat/completions",
                                json={"model": MODEL, "max_completion_tokens": 512,
                                      "response_format": {"json_schema": {"name": "advisor_v2"}}})
        with pytest.raises(httpx.RequestError, match=stop_reason):
            guard.send(fake_provider, request)
        assert guard.counts["A"] == 0 and len(sends) == 1
    else:
        assert ledger[1]["usage_status"] == "reported"
        assert job["status"] == "waiting_user" and job["question"]["kind"] == "ask_user"
