"""Keep existing clients routable without starting workers or using external services."""
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from p_mc_optimizer.api import create_app


def test_versioned_jobs_and_agent_keep_distinct_http_contracts(tmp_path):
    schema = create_app(tmp_path, "test-token", agent_autostart=False).openapi()
    paths = schema["paths"]
    legacy = "/jobs/{job_id}"
    agent = "/agent/jobs/{identity}"
    for root in (legacy, agent):
        assert {"get", "post"} <= paths[root.rsplit("/", 1)[0]].keys()
        for suffix in ("", "/events", "/report"):
            assert "get" in paths[root + suffix]
        for suffix in ("/cancel", "/resume"):
            assert "post" in paths[root + suffix]
    for suffix in ("/problem", "/trials", "/research"):
        assert "get" in paths[legacy + suffix]
    assert "get" in paths["/artifacts/{artifact_id}"]
    for path in (legacy + "/answers", "/internal/research/invoke", "/agent/artifacts", "/agent/assistant",
                 agent + "/messages", agent + "/review", agent + "/method-options/{review_id}"):
        assert "post" in paths[path]

    def params(path, method):
        return {p["name"]: p["required"] for p in paths[path][method]["parameters"]}

    assert params("/jobs", "post")["Idempotency-Key"] is True
    assert params("/agent/jobs", "post")["Idempotency-Key"] is False
    assert {"limit", "offset", "include_problem_summary"} <= params("/jobs", "get").keys()
    assert "after_sequence" in params(legacy + "/events", "get")
    assert "after_seq" in params(agent + "/events", "get")
    assert "format" in params(agent + "/report", "get")
    body = paths["/jobs"]["post"]["requestBody"]["content"]["application/json"]["schema"]
    assert {ref["$ref"].split("/")[-1].split("__")[-1] for ref in body["anyOf"]} == {
        "CreateJob", "CreateJobV2", "CreateJobV21"
    }
    for suffix in ("/resume", "/cancel"):
        payload = paths[legacy + suffix]["post"]["requestBody"]["content"]["application/json"]["schema"]
        assert "expected_job_version" in schema["components"]["schemas"][payload["$ref"].split("/")[-1]]["required"]


@pytest.mark.parametrize("mode,active,expected", [
    (None, False, "agent"),
    ("گردش‌کار قبلی", False, "wizard"),
    ("گردش‌کار قبلی", True, "agent"),
])
def test_manual_dispatch_respects_an_open_agent_job(monkeypatch, mode, active, expected):
    from p_mc_optimizer.ui import agent, app

    calls = []
    state = {"agent-engine-choice": mode} if mode else {}
    st = SimpleNamespace(session_state=state, query_params={"agent_job": "existing"} if active else {},
                         expander=lambda title: nullcontext(), radio=lambda *args, **kwargs: calls.append("choice"))
    monkeypatch.setattr(app, "st", st)
    monkeypatch.setattr(app, "wizard", lambda *args: calls.append("wizard"))
    monkeypatch.setattr(agent, "agent_page", lambda *args: calls.append("agent"))
    app.problem_page()
    assert calls == ([expected] if active else [expected, "choice"])


@pytest.mark.parametrize("direct", [False, True])
def test_legacy_history_reachable_from_both_entries(monkeypatch, direct):
    from p_mc_optimizer.ui import agent, app

    calls = []
    state = {"job_id": "existing"} if direct else {}
    monkeypatch.setattr(app, "st", SimpleNamespace(session_state=state))

    def history(attempt, *, show_legacy):
        calls.append("agent")
        show_legacy()

    monkeypatch.setattr(agent, "agent_history_page", history)
    monkeypatch.setattr(app, "executions_page", lambda *args: calls.append("legacy"))
    app.run_history()
    assert calls == (["legacy"] if direct else ["agent", "legacy"])
