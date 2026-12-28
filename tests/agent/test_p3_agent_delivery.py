"""Job-specific capability and stopping contract for the P3 exact path."""

import json

import pytest

from p_mc_optimizer.agent.problems import numeric

from test_engine import checked, reply, result_of, setup, start, tool
from test_local_workflow import select_local

LP = "scipy.linprog.highs"


def test_hard_fe_cap_masks_unmetered_paths_and_remains_visible_without_ela(tmp_path, monkeypatch):
    seen = []
    methods = (LP, "scipy.milp.highs", "run_python", "scipy.minimize.slsqp")

    def provider(body):
        state = json.loads(body["messages"][-1]["content"].split("\n", 1)[1])
        assert state["remaining"]["objective_evaluations"] == 2
        seen.append(body)
        if len(seen) == 1:
            return reply(calls=[tool(f"card-{index}", "list_capabilities", {"query": method})
                                for index, method in enumerate(methods)])
        cards = {
            method: next(row for row in result_of(body, f"card-{index}")["data"]["items"] if row["id"] == method)
            for index, method in enumerate(methods)
        }
        for key in methods[:3]:
            assert cards[key]["available"] is False
            assert cards[key]["reason_code"] == "BUDGET_POLICY_INCOMPATIBLE"
        assert cards["scipy.minimize.slsqp"]["available"] is True
        return reply(calls=[tool("last", "list_capabilities", {"query": LP})])

    monkeypatch.setattr(numeric, "execute", lambda *args, **kwargs: pytest.fail("No numerical dispatch expected"))
    engine, client = setup(tmp_path, provider)
    select_local(client)
    job = start(client, "فهرست قابلیت‌ها با دو ارزیابی قطعی", search_allowed=False,
                budget_overrides={"model_calls": 2, "tool_invocations": 5, "objective_evaluations": 2})
    route = f"/agent/jobs/{job}"
    assert engine.run_one() and not engine.run_one()
    report = checked(client.get(route + "/report"))
    assert report["termination_reason"] == "budget_exhausted"
    assert report["facts"]["selected"] is None and report["final"] is None
    usage = report["usage"]
    assert usage["model_calls"] == len(seen) == 2 and usage["tool_invocations"] == 5
    assert usage["live_api_attempts"] == usage["known_objective_evaluations"] == usage["compute_seconds"] == 0
    assert checked(client.get(route + "/report")) == report
