"""Exercise the public job path with offline transports and synthetic Catalog workers."""
import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.contracts import ToolResult
from p_mc_optimizer.agent.problems import mealpy_solver
from test_a2_cards import _cards, _page, _done
from test_engine import checked, reply, result_of, setup, start, tool
from test_p1_config_identity import PROBLEM, _catalog
from test_p2_configuration_profile import _solver


@pytest.mark.parametrize("case,expected", [
    ("off", "COMPARISON_DISABLED"), ("fixed", "COMPARISON_DISABLED"),
    ("mixed", "COMPARISON_ONLY"), ("duplicate", "INVALID_TOOL_ARGUMENTS"),
    ("override", "INVALID_TOOL_ARGUMENTS"), ("profile_off", "COMPARISON_PROFILE_DISABLED"),
    ("other_revision", "INVALID_CARD_REFERENCE"), ("unknown_peer", "INVALID_CARD_REFERENCE"),
    ("models", "P7_BUDGET_EXHAUSTED"), ("tools", "P7_BUDGET_EXHAUSTED"),
    ("fe", "P7_BUDGET_EXHAUSTED"), ("time", "P7_BUDGET_EXHAUSTED"),
    ("short_first", "P7_COMPARISON_INCOMPLETE"), ("short_second", "P7_COMPARISON_INCOMPLETE"),
    ("minimum_calls", None),
])
def test_dispatch_boundary(tmp_path, monkeypatch, case, expected):
    trials, calls, state = _solver(monkeypatch), [], {}
    original = mealpy_solver.run_execution

    def worker(request, **kw):
        result = original(request, **kw)
        if (case, len(trials)) in {("short_first", 1), ("short_second", 2)}:
            result.started_evaluations = result.successful_evaluations = 499
        return result

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("r", "register_problem", {"problem": PROBLEM})])
        if len(calls) == 2:
            state["ref"] = result_of(body, "r")["data"]["problem_ref"]
            return _page(state["ref"])
        if len(calls) == 3:
            cards = _cards(body)
            refs = [cards[first], cards[second]]
            if case == "duplicate":
                refs[1] = refs[0]
            if case == "unknown_peer":
                refs[1] = "card_" + "0" * 20
            proposal = {"problem_ref": "stale" if case == "other_revision" else state["ref"],
                        "comparison": {"card_refs": refs, "reason": "اثر جمعیت <img> را بسنج.",
                                       "evaluation_limit": 500, "time_limit_seconds": 10}}
            if case == "override":
                proposal["parameters"] = {"pop_size": 20}
            if case == "profile_off":
                proposal["profile_ref"] = "foreign"
            actions = [tool("pair", "run_solver", proposal)]
            if case == "mixed":
                actions.insert(0, tool("also", "register_problem", {"problem": PROBLEM, "supersedes_ref": state["ref"]}))
            return reply(calls=actions)
        assert len(calls) == 4
        state["response"] = result_of(body, "pair")
        if case == "mixed":
            state["other"] = result_of(body, "also")
        return _done()

    monkeypatch.setattr(mealpy_solver, "run_execution", worker)
    engine, client = setup(tmp_path, model)
    _, first, second = _catalog(engine)
    budget = {"model_calls": 5 if case == "models" else 6, "objective_evaluations": 1001 if case == "fe" else 1501,
              "tool_invocations": 5 if case == "tools" else 6, "compute_seconds": 30 if case == "time" else 180}
    job = start(client, "دو روش", search_allowed=False, execution_policy="off" if case == "off" else "adaptive_v1",
                fixed_method_requested=case == "fixed", budget_overrides=budget)
    assert engine.run_one()
    url = f"/agent/jobs/{job}/report"
    report = checked(client.get(url))
    assert report["termination_reason"] == "final_answer" and report["usage"]["live_api_attempts"] == 0
    with engine.repo.connect() as conn:
        assert db.get_job(conn, job)["active_problem_ref"] == state["ref"]
        assert len(db.refs(conn, job, "problem")) == 1
        ids = [r["tool_call_id"] for r in db.messages(conn, job) if r["role"] == "tool"]
        assert ids == ["r", "cards", *(["also"] if case == "mixed" else []), "pair"]
    response = ToolResult.model_validate(state["response"])
    if expected:
        assert response.status in {"failed", "rejected"}
        assert response.error.code == expected
        assert not (response.data or {}).get("comparison_winner")
    else:
        assert response.status == "succeeded" and response.data["comparison_status"] == "COMPLETE"
        assert response.data["comparison_winner"]["config_id"] == min(first, second)
        assert "اثر جمعیت &lt;img&gt;" in client.get(url + "?format=html").text
    if case == "mixed":
        assert state["other"]["error"]["code"] == expected
        assert report["usage"]["unadmitted_tool_calls"] == 2 and report["usage"]["tool_invocations"] == 2
    count, fe = {"short_first": (1, 499), "short_second": (2, 999), "minimum_calls": (2, 1000)}.get(case, (0, 0))
    assert [t.config_id for t in trials] == [first, second][:count]
    assert report["usage"]["known_objective_evaluations"] == fe and report["usage"]["reserved_compute_seconds"] == 0
    if count:
        assert response.usage.objective_evaluations == fe
        assert report["usage"]["tool_invocations"] == count + 2
        assert all(p["status"] == "NOT_RUN" for p in response.data["pilots"][count:])
        assert all(p["invocation_id"] for p in response.data["pilots"][:count])


@pytest.mark.parametrize("matching", [True, False])
def test_profile_attribution_only_on_matching_first_card(tmp_path, monkeypatch, matching):
    from test_assistant_automatic import AUTO, _state
    from test_p2_configuration_profile import PROBLEM as surface, _sample

    samples, trials, calls, state = _sample(monkeypatch), _solver(monkeypatch), [], {}

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("r", "register_problem", {"problem": surface})])
        if len(calls) == 2:
            state["ref"] = result_of(body, "r")["data"]["problem_ref"]
            return _page(state["ref"])
        if len(calls) == 3:
            state["cards"] = _cards(body)
            return reply(calls=[tool("ela", "profile_problem", {"problem_ref": state["ref"]})])
        if len(calls) == 4:
            assert _state(body)["remaining"]["objective_evaluations"] == 1501
            profile = _state(body)["configuration_profile"]
            state["config"] = profile["effective_config_id"]
            assert state["config"] in {first, second}
            order = sorted(state["cards"], key=lambda c: c != state["config"], reverse=not matching)
            request = {"problem_ref": state["ref"], "profile_ref": profile["profile_ref"],
                       "comparison": {"reason": "مقایسه با پیشنهاد تحلیل", "evaluation_limit": 500,
                                      "time_limit_seconds": 10, "card_refs": [state["cards"][c] for c in order]}}
            return reply(calls=[tool("pair", "run_solver", request)])
        assert len(calls) == 5
        state["response"] = result_of(body, "pair")
        return _done()

    engine, client = setup(tmp_path, model)
    _, first, second = _catalog(engine)
    job = start(client, "تحلیل و مقایسه", **(AUTO | {"adaptive_evaluation_limit": 2001}))
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer" and report["usage"]["live_api_attempts"] == 0
    assert len(samples) == 2 and report["usage"]["known_objective_evaluations"] == (1500 if matching else 500)
    if matching:
        assert state["response"]["data"]["comparison_status"] == "COMPLETE"
        assert len(trials) == 2 and trials[0].config_id == state["config"]
        with engine.repo.connect() as conn:
            flags = list(conn.execute("SELECT json_type(arguments, '$.profile_association') FROM agent_invocations "
                                      "WHERE job=? AND tool='run_solver' ORDER BY rowid", (job,)))
        assert [r[0] for r in flags] == ["object", None]
    else:
        assert not trials and state["response"]["error"]["code"] == "PROFILE_RECOMMENDATION_MISMATCH"
