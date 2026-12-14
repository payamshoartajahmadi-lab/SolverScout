from decimal import Decimal
import json

import httpx
import pytest

from scripts.p3_live_acceptance import DispatchBudget, LP, MODEL, PROFILE_URL, plan_for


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

    def fake_send(request):
        stored = [json.loads(line) for line in guard.ledger.read_text().splitlines()]
        assert stored[-1]["send"] == len(seen) + 1
        seen.append(request)
        return httpx.Response(200)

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
        guard.send(lambda _: pytest.fail("No network"), _request("B", model="other"))
    assert not guard.ledger.exists()
