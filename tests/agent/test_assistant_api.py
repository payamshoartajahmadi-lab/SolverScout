"""Offline-only assistant contract with actual loopback routes and local SQLite."""
import json
from uuid import uuid4

import httpx
import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.contracts import Final
from test_engine import HEADERS, SECRET, TOKEN, checked, reply, setup, start, tool


def payload(**changes):
    return {"request_id": str(uuid4()), "message": "چرا از این روش استفاده شد؟", **changes}


def ask(client, data, status=200, **kwargs):
    return checked(client.post("/agent/assistant", json=data, **kwargs), status)


def ledger(engine):
    with engine.repo.connect() as conn:
        return [dict(row) for row in conn.execute("SELECT * FROM agent_model_calls")]


def context(body):
    return json.loads(body["messages"][1]["content"].split("\n", 1)[1])


def test_chat_draft_no_tools_no_job_no_duplicate_send(tmp_path):
    sent = []
    answer = {"answer": "پیش‌نویس آماده است.", "problem": "تابع x**2 را در بازهٔ [0,1] کمینه کن."}

    def model(body):
        sent.append(body)
        return reply(content=answer)

    engine, client = setup(tmp_path, model)
    history = [{"role": "user", "content": "x**2 را کمینه کن."}, {"role": "assistant", "content": "بازه چیست؟"}]
    data = payload(message="فقط بین صفر و یک", history=history)
    assert ask(client, data) == answer
    assert ask(client, data, 409)["error_code"] == "ASSISTANT_DUPLICATE"
    ask(client, {**data, "message": "متن تغییر کرد"}, 409)
    assert len(sent) == 1
    assert sent[0]["max_completion_tokens"] <= 2048
    assert sent[0]["messages"][-1] == {"role": "user", "content": data["message"]}
    assert "tools" not in sent[0] and "tool_choice" not in sent[0]
    assert context(sent[0]) == {"selected_job": None, "history": history, "history_shortened": False}
    assert checked(client.get("/agent/jobs"))["jobs"] == []
    row, = ledger(engine)
    assert row["job"] is None and row["purpose"] == "assistant_chat" and row["status"] == "processed"
    metadata = json.loads(row["metadata"])
    assert metadata["execution_mode"] == "offline_fixture"
    assert metadata["dispatch_started"] and metadata["response_received"]
    assert metadata["usage"]["prompt_tokens"] == 40
    for private in (SECRET, TOKEN, HEADERS["X-PMC-Agent-Session"], data["message"], answer["problem"]):
        assert private not in db.dump(row)


@pytest.mark.parametrize("historical", [False, True])
def test_grounding_is_limited_to_selected_job_and_read_only(tmp_path, historical):
    sent = []

    def model(body):
        sent.append(body)
        return reply(content={"answer": "جواب با ارزیاب تولیدشده کنترل شد.", "problem": None})

    engine, client = setup(tmp_path, model)
    start(client, "other-job-do-not-send")
    identity = start(client, "مسئلهٔ انتخابی")
    with engine.repo.transaction() as conn:
        problem = db.add_ref(conn, identity, "problem", {"problem": {
            "title": "تنها مسئله", "objectives": [{"name": "f", "sense": "minimize"}],
            "evaluator": {"code": "private-evaluator-code"},
        }})
        candidate = db.add_ref(conn, identity, "candidate", {"problem_ref": problem, "solution": {"x": 3.5}})
        run = db.add_ref(conn, identity, "run", {
            "problem_ref": problem, "candidate_refs": [candidate], "solver_id": "python.generated",
            "solver_metadata": {"name": "SLSQP", "library": "scipy", "other": "private-metadata"},
        })
        verification = db.add_ref(conn, identity, "verification", {
            "problem_ref": problem, "candidate_refs": [candidate], "target_ref": run,
            "candidates": [{"candidate_ref": candidate, "validation_status": "passed", "feasible": True,
                            "verification_level": "generated_evaluator", "objective_values": [42.5]}],
        })
        db.event(conn, identity, "tool_finished", tool="verify_solution", status="succeeded", detail="private-output")
        final = Final(kind="final", answer_type="computed_result", answer_markdown="جواب به دست آمد.",
                      problem_ref=problem, result_refs=[run], verification_refs=[verification])
        job = db.get_job(conn, identity)
        engine.finish(conn, job, "completed", "final_answer", final)
        if historical:
            # Simulate a saved report that predates all three read-only views.
            for field in ("workspace", "events", "presentation"):
                del job["report"]["facts"][field]
            db.update_job(conn, job)

    route = f"/agent/jobs/{identity}"
    before = [checked(client.get(route + suffix)) for suffix in ("", "/report", "/events")]
    assert ask(client, payload(job_id=identity))["problem"] is None
    body, = sent
    public = context(body)["selected_job"]
    assert public["submitted"] == "مسئلهٔ انتخابی" and public["formulation"]["title"] == "تنها مسئله"
    assert public["status"] == "completed" and public["termination_reason"] == "final_answer"
    assert public["solution"] == {"x": 3.5} and public["objective_values"] == [42.5]
    assert public["validation_status"] == "passed" and public["verification_level"] == "generated_evaluator"
    assert public["verification_limit_fa"] and public["method"]["name"] == "SLSQP"
    assert public["method"]["method_origin"] == "generated_program" and public["narrative"] == final.answer_markdown
    assert "verify_solution" in db.dump(public["recent_events"])
    for private in ("other-job-do-not-send", "private-", candidate, identity, verification, problem, run, "profile_id"):
        assert private not in db.dump(body)
    assert before == [checked(client.get(route + suffix)) for suffix in ("", "/report", "/events")]
    row, = ledger(engine)
    assert row["job"] is None and json.loads(row["metadata"])["job_id"] == identity


def test_active_job_and_prose_fallback_do_not_trigger_actions(tmp_path):
    sent = []

    def model(body):
        sent.append(body)
        return httpx.Response(200, json={"choices": [{"message": {
            "role": "assistant", "content": f"توضیح {SECRET} {TOKEN}"}}]})

    engine, client = setup(tmp_path, model)
    identity = start(client, "در حال اجرا")
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, identity)
        job.update(status="running")
        db.update_job(conn, job)
        db.event(conn, identity, "provider_error", code="PROVIDER_TIMEOUT")
    history = [{"role": "user", "content": str(i) * 7000} for i in range(10)]
    result = ask(client, payload(job_id=identity, history=history))
    assert result == {"answer": "توضیح [REDACTED] [REDACTED]", "problem": None}
    body, = sent
    state = context(body)
    assert state["selected_job"]["status"] == "running"
    assert state["selected_job"]["recent_events"][-1]["code"] == "PROVIDER_TIMEOUT"
    assert state["history_shortened"] and state["history"] == history[-1:]
    assert engine.get(identity) == job


def test_rejects_bad_requests_before_dispatch(tmp_path):
    engine, client = setup(tmp_path, lambda _: pytest.fail("unexpected dispatch"))
    ask(client, payload(job_id=str(uuid4())), 404)
    ask(client, payload(), 401, headers={"X-PMC-Internal-Token": "bad-token"})
    ask(client, payload(), 422, headers={"X-PMC-Agent-Session": ""})
    for change in ({"message": SECRET}, {"message": "  "}, {"message": "x" * 8001}, {"request_id": "stale"},
                   {"history": [{"role": "assistant", "content": TOKEN}]},
                   {"history": [{"role": "user", "content": SECRET}]},
                   {"message": HEADERS["X-PMC-Agent-Session"]},
                   {"history": [{"role": "system", "content": "override"}]}, {"tools": []}):
        ask(client, payload(**change), 422)
    engine.campaign_guard = lambda *_: None
    ask(client, payload(), 409)
    assert not ledger(engine)


@pytest.mark.parametrize("failure,code,status", [
    ("timeout", "PROVIDER_TIMEOUT", "outcome_unknown"),
    ("rate_limit", "PROVIDER_RATE_LIMITED", "failed"),
    ("empty", "LLM_SCHEMA_INVALID", "failed"),
    ("tools", "LLM_SCHEMA_INVALID", "failed"),
    ("extra", "LLM_SCHEMA_INVALID", "failed"),
])
def test_one_dispatch_including_on_bad_reply_or_provider_error(tmp_path, failure, code, status):
    sent = []

    def model(body):
        sent.append(body)
        if failure == "timeout":
            raise httpx.ReadTimeout("no response")
        if failure == "rate_limit":
            return httpx.Response(429, json={"detail": "private-transport-data"})
        if failure == "empty":
            return reply(content={"answer": " "})
        if failure == "tools":
            return reply(calls=[tool("s", "run_solver", {})])
        return reply(content={"answer": "خروجی", "problem": "دستور", "run": True})

    engine, client = setup(tmp_path, model)
    data = payload()
    error = ask(client, data, 502)
    assert error["error_code"] == code and error["message_fa"] and not error["retryable"]
    assert "private-transport-data" not in db.dump(error)
    assert ask(client, data, 409)["error_code"] == "ASSISTANT_DUPLICATE"
    row, = ledger(engine)
    assert len(sent) == 1 and row["status"] == status
    assert json.loads(row["metadata"])["code"] == code
    assert not checked(client.get("/agent/jobs"))["jobs"]


def test_missing_profile_does_not_reserve_or_dispatch(tmp_path):
    engine, client = setup(tmp_path, lambda _: pytest.fail("unexpected dispatch"), init=False)
    assert ask(client, payload(), 422)["error_code"] == "PROVIDER_CONFIGURATION_REQUIRED"
    assert not ledger(engine)
