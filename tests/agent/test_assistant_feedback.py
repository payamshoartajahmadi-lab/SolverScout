"""Model feedback is evidence, not a reason to run a solver or expose rejected text."""
import json

import httpx
import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.assistant import _job_evidence
from p_mc_optimizer.agent.feedback import response_outcome
from p_mc_optimizer.agent.workspace_read import event_rows
from p_mc_optimizer.ui.assistant_status import render_status
from test_assistant_api import ask, context, payload
from test_engine import checked, reply, setup, start


INVALID = r'{"kind":"final","answer_markdown":"do-not-forward \(x^2\)"}'


def _wire(text):
    return {"choices": [{"message": {"role": "assistant", "content": text}}]}


def test_precise_format_failure_followed_by_repair_and_read_only_chat(tmp_path):
    sent = []

    def model(body):
        sent.append(body)
        if len(sent) == 1:
            return httpx.Response(200, json=_wire(INVALID))
        if len(sent) == 2:
            assert "math_delimiter_escape" in db.dump(body["messages"])
            return reply(content={"kind": "final", "answer_type": "conceptual", "answer_markdown": r"مقدار \(x^2\)"})
        return reply(content={"answer": "پاسخ مدل اصلاح شد.", "problem": None})

    engine, client = setup(tmp_path, model)
    identity = start(client, "مفهوم تابع درجه دو")
    assert engine.run_one()
    before = engine.get(identity)
    assert before["status"] == "completed" and before["report"]["usage"]["tool_invocations"] == 0
    events = checked(client.get(f"/agent/jobs/{identity}/events"))["events"]
    row, = [e for e in events if e["type"] == "contract_feedback"]
    assert row["code"] == "INVALID_ASSISTANT_CONTENT"
    assert row["diagnosis"]["kind"] == "math_delimiter_escape"
    assert row["diagnosis"]["column"] == INVALID.index("\\") + 1 and row["diagnosis"]["line"] == 1
    assert "قالب فرمول در پاسخ مدل · خودکار اصلاح شد" in render_status(before, events)
    ask(client, payload(job_id=identity))
    assert len(sent) == 3 and engine.get(identity) == before
    issue, = context(sent[-1])["selected_job"]["issues"]
    assert issue["resolution"] == "corrected" and issue["automatic"] and not issue["tools_after_feedback"]
    assert issue["diagnosis"] == row["diagnosis"]
    assert "do-not-forward" not in db.dump([events, sent[-1]])


@pytest.mark.parametrize(("content", "cause"), [
    (INVALID, "math_delimiter_escape"), (r'{"text":"\q"}', "json_escape"),
    ('{"text":}', "json_syntax"), (r'{"text":"\\(x\\)"}', None), (None, None),
])
def test_historical_issue_recovered_across_page_boundary_without_rewriting(tmp_path, content, cause):
    engine, client = setup(tmp_path, lambda _: pytest.fail("no dispatch"))
    identity = start(client, "سؤال")
    with engine.repo.transaction() as conn:
        db.event(conn, identity, "tool_finished", tool="verify_solution", status="succeeded")
        conn.execute("INSERT INTO agent_model_calls VALUES (?,?,?,?,?,?,?,?)", (
            "c", identity, "agent_turn", "processed", "{}", db.dump({"raw": _wire(content), "status": "received"}),
            "{}", "time"))
        db.event(conn, identity, "model_response_received", call_id="c")
        cursor = conn.execute("SELECT max(seq) FROM agent_events").fetchone()[0]
        db.event(conn, identity, "contract_feedback", code="INVALID_ASSISTANT_CONTENT")
        for _ in range(13):
            db.event(conn, identity, "model_reserved")
        original = conn.total_changes
        page = event_rows(conn, identity, after_seq=cursor, limit=1)
        assert page[0].get("diagnosis", {}).get("kind") == cause
        state = _job_evidence(conn, identity)
        assert len(state["recent_events"]) == 12
        issue, = state["issues"]
        assert issue["previous_tool"]["tool"] == "verify_solution"
        assert issue["resolution"] == "pending" and issue.get("diagnosis", {}).get("kind") == cause
        assert "do-not-forward" not in db.dump(state)
        assert conn.total_changes == original


def test_no_guessing_from_other_job_or_unrelated_reply(tmp_path):
    engine, client = setup(tmp_path, lambda _: pytest.fail("no dispatch"))
    a, b = start(client, "اول"), start(client, "دوم")
    with engine.repo.transaction() as conn:
        conn.execute("INSERT INTO agent_model_calls VALUES (?,?,?,?,?,?,?,?)", (
            "a", a, "agent_turn", "processed", "{}", db.dump({"raw": _wire(INVALID), "status": "received"}),
            "{}", "time"))
        for job in (a, b):
            db.event(conn, job, "model_response_received", call_id="a")
            if job == a:
                db.event(conn, job, "model_sending")
            db.event(conn, job, "contract_feedback", code="INVALID_ASSISTANT_CONTENT")
            assert "diagnosis" not in _job_evidence(conn, job)["issues"][0]


def test_no_false_success_after_terminal_failure_or_exhaustion():
    feedback = {"type": "contract_feedback", "code": "INVALID_ASSISTANT_CONTENT"}
    for status, reason in (("completed", "budget_exhausted"), ("failed", "contract_error"),
                           ("cancelled", "user_cancelled"), ("completed", "final_answer")):
        events = [feedback, {"type": "stopped", "status": status, "reason": reason}]
        assert response_outcome(events, 0)["resolution"] == "not_confirmed"
        assert "خودکار اصلاح شد" not in render_status({"status": status}, events)
    events = [feedback, {"type": "user_answered"}, {"type": "tool_finished"},
              {"type": "model_response_received"}, {"type": "stopped", "status": "completed", "reason": "final_answer"}]
    outcome = response_outcome(events, 0)
    assert outcome["tools_after_feedback"] and not outcome["automatic"]


def test_stage_limit_recovery_requires_same_request_and_new_decision(tmp_path):
    engine, client = setup(tmp_path, lambda _: pytest.fail("no dispatch"))
    identity = start(client, "مقایسه")
    with engine.repo.transaction() as conn:
        def invocation(key, batch, raw, status, plan=False):
            args = {"raw": raw}
            if plan:
                args["execution_plan_ref"] = "previous"
            result = {"error": {"code": "P7_STAGE_LIMIT"}} if status == "rejected" else {}
            conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
                key, identity, batch, key, "run_solver", db.dump(args), status, 0, None, db.dump(result), "time"))
            db.event(conn, identity, "tool_finished", tool="run_solver", invocation_id=key, status=status)

        invocation("a", "m", "first", "succeeded", True)
        invocation("b", "m", "sensitive-args", "rejected")
        invocation("c", "m", "sensitive-args", "succeeded")
        invocation("d", "m2", "different", "succeeded")
        assert "resolution" not in _job_evidence(conn, identity)["issues"][0]
        invocation("e", "m3", "sensitive-args", "succeeded")
        issues = _job_evidence(conn, identity)["issues"]
        assert issues[0]["resolution"] == "corrected" and "sensitive-args" not in db.dump(issues)
