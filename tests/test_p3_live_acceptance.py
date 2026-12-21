from decimal import Decimal
import json

import httpx
import pytest
from fastapi.testclient import TestClient

from p_mc_optimizer.api import create_app
from p_mc_optimizer.llm.dispatch_deadline import CALLER_DEADLINE_EXTENSION
from p_mc_optimizer.llm.gateway import LLMGateway
from scripts.p3_live_acceptance import DispatchBudget, LP, MODEL, PROFILE_URL, plan_for
from test_llm_gateway import _HEADERS, _TEST_TOKEN, checked, invocation, save_profile, set_key, start_formulator


def _request(case, **overrides):
    profile = ({"response_format": {"json_schema": {"name": "advisor_v2"}}}
               if case == "A" else {"tools": [{"type": "function"}]})
    return httpx.Request("POST", PROFILE_URL + "/chat/completions",
                         json={"max_completion_tokens": 4096, "model": MODEL, **profile, **overrides})


def test_live_plan_computes_explicit_budget_from_tariff():
    args = ("sha", {"revision": 1}, {"generation": 1}, None,
            {"base_url": PROFILE_URL, "model": MODEL})
    plan = plan_for(*args, (Decimal("0.1"), Decimal("0.5"), Decimal("0.15")))
    assert plan["max_input_planning_units"] == 600064
    assert plan["max_requested_output_tokens"] == 40960
    assert plan["cost_at_operator_rates_usd"] == "0.0804864"
    with pytest.raises(ValueError, match="P3_PLAN_EXCEEDS_COST_LIMIT"):
        plan_for(*args, (Decimal("0.1"), Decimal("0.5"), Decimal("0.08")))


def test_live_guard_reserves_and_stops_before_third_catalog_send(tmp_path):
    guard = DispatchBudget(tmp_path)
    seen = []

    def fake_send(request, _deadline):
        stored = [json.loads(line) for line in guard.ledger.read_text().splitlines()]
        assert stored[-1]["send"] == len(seen) + 1
        seen.append(request)
        return httpx.Response(200, json={"usage": {"prompt_tokens": 0, "completion_tokens": 0}})

    for _ in range(2):
        assert guard.send(fake_send, _request("A")).is_success
    with pytest.raises(httpx.RequestError, match="P3_REQUEST_BUDGET"):
        guard.send(fake_send, _request("A"))
    assert len(seen) == 2 and guard.counts == {"A": 2, "B": 0}


def test_live_guard_blocks_wrong_model_and_solver_without_dispatch(tmp_path):
    guard = DispatchBudget(tmp_path)
    guard.case = "B"
    with pytest.raises(ValueError, match="P3_ONLY_ONE_REGISTERED_HIGHS_LP"):
        guard.tool(None, "run_solver", {"solver_id": "other", "problem_ref": "current"}, {})
    assert guard.tool_counts["run_solver"] == 0
    guard.tool(None, "run_solver", {"solver_id": LP, "problem_ref": "current"}, {})
    with pytest.raises(ValueError, match="P3_TOOL_NOT_ALLOWED"):
        guard.tool(None, "run_solver", {"solver_id": LP, "problem_ref": "current"}, {})
    with pytest.raises(httpx.RequestError, match="P3_UNEXPECTED_MODEL"):
        guard.send(lambda *_: pytest.fail("No network"), _request("B", model="other"))
    assert not guard.ledger.exists()


@pytest.mark.parametrize(("start", "caller_seconds", "end", "reason"), [
    (0, 180, 90, "P3_REQUEST_DEADLINE"),
    (850, 180, 900, "P3_CAMPAIGN_DEADLINE"),
    (0, 20, 20, "P3_REQUEST_DEADLINE"),
])
def test_campaign_deadline_uses_earliest_cutoff(tmp_path, start, caller_seconds, end, reason):
    now = [0]
    guard = DispatchBudget(tmp_path, clock=lambda: now[0])
    now[0] = start
    request = _request("A")
    request.extensions[CALLER_DEADLINE_EXTENSION] = start + caller_seconds

    def fake_exchange(_request, deadline):
        assert deadline.expires_at == end and deadline.reason == reason
        now[0] = end + 1
        deadline.check()

    with pytest.raises(httpx.ReadTimeout, match=reason):
        guard.send(fake_exchange, request)
    with pytest.raises(httpx.RequestError, match=reason):
        guard.send(lambda *_: pytest.fail("No further send"), request)
    assert guard.counts == {"A": 1, "B": 0}
    row = json.loads(guard.ledger.read_text().splitlines()[-1])
    assert row["event"] == "outcome_unknown" and row["reason"] == reason and row["usage"] is None


def test_stopped_catalog_campaign_blocks_gateway_before_reserving(tmp_path, monkeypatch):
    guard = DispatchBudget(tmp_path)
    monkeypatch.setattr(LLMGateway, "_latest_test", staticmethod(
        lambda *_: {"status": "succeeded", "finished_at": "2026-01-01T00:00:00Z"}
    ))
    app = create_app(
        tmp_path / "state", _TEST_TOKEN, llm_campaign_guard=guard.admit_catalog_send, agent_autostart=False,
        transport=httpx.MockTransport(lambda _: pytest.fail("No network or connection test")),
    )
    client = TestClient(app, headers=_HEADERS)
    checked(set_key(client, save_profile(client)))
    profile = checked(client.get("/settings/llm/profile"))
    identity = start_formulator(client, app.state.repo, profile)
    guard.block("P3_PROVIDER_USAGE_UNKNOWN")
    blocked = checked(client.post("/internal/llm/invoke", json=invocation(identity)), 409)
    assert blocked["error_code"] == "P3_PROVIDER_USAGE_UNKNOWN"
    assert app.state.gateway.count_calls(identity) == 0
    assert not guard.ledger.exists()
