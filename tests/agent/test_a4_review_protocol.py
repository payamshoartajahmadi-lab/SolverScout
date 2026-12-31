"""Offline replay of the L3 approval prompt through the real agent and review API."""
import json

import pytest

from test_engine import QUADRATIC, checked, reply, result_of, setup, start, tool
from test_final_reference_feedback import _feedback
from test_formulation_review import assert_waiting, current
from test_local_workflow import finish, select_local, verify_call


REQUEST = (
    "تابع قطعی (x-3)**2+2 را با روش ثابت SLSQP برای تنها متغیر حقیقی x در بازهٔ [-10,10] کمینه کن. "
    "قید دیگر و پارامتر مجهول نداریم. قبل از محاسبه منتظر تأیید صورت‌بندی بمان. "
    "از وب و تولید کد استفاده نکن. جواب را مستقل بررسی و نتیجه را به فارسی توضیح بده."
)
CONFIRMATION = {
    "kind": "ask_user",
    "message_fa": (
        "صورت‌بندی پیشنهادی: کمینه‌سازی تابع قطعی f(x) = (x-3)**2 + 2 با متغیر حقیقی x و کران‌های -10 ≤ x ≤ 10، "
        "بدون قید دیگر. پس از تأیید، با روش ثابت SLSQP محاسبه می‌کنم و جواب را مستقل بررسی می‌کنم؛ "
        "وب و تولید کد به‌کار نمی‌برم."
    ),
    "questions": [{"id": "confirm_formulation", "text_fa": "آیا این صورت‌بندی را تأیید می‌کنید؟"}],
}
REVISION = (
    "فقط کران بالای x را از ۱۰ به ۱ تغییر بده. سایر مشخصات و روش ثابت بمانند. "
    "صورت‌بندی اصلاح‌شده را پیش از حل برای تأیید نشان بده."
)
BUDGET = {
    "active_seconds": 540, "compute_seconds": 60, "context_characters": 48000,
    "model_calls": 8, "model_timeout_seconds": 60, "objective_evaluations": 101,
    "output_tokens": 3072, "per_tool_seconds": 30, "tool_invocations": 10,
    "verification_reserve_seconds": 10,
}


def test_plain_confirmation_repaired_then_only_approved_revision_runs(tmp_path):
    turns = []

    def propose(call_id, upper):
        problem = QUADRATIC | {"variables": [QUADRATIC["variables"][0] | {"upper": upper}]}
        return reply(calls=[tool(call_id, "run_solver", {"problem": problem, "solver_id": "scipy.minimize.slsqp"})])

    def model(body):
        turns.append(body)
        if len(turns) == 1:
            return reply(content=CONFIRMATION)
        if len(turns) == 2:
            feedback = _feedback(body)
            assert feedback["code"] == "FORMULATION_REVIEW_REQUIRED"
            assert "run_solver" in feedback["details"]["repair_hint"]
            return propose("first", 10)
        if len(turns) == 3:
            assert result_of(body, "first")["error"]["code"] == "FORMULATION_REVISION_REQUESTED"
            assert any(row["role"] == "user" and row["content"] == REVISION for row in body["messages"])
            return propose("revised", 1)
        solved = result_of(body, "revised")
        assert solved["status"] == "succeeded", solved
        run = solved["data"]
        assert run["problem_ref"] == second["problem_ref"]
        return verify_call(run) if len(turns) == 4 else finish(body, run, "با کران جدید، کمینه در x=1 برابر ۶ است.")

    engine, client = setup(tmp_path, model)
    select_local(client)
    job = start(client, REQUEST, review_formulation=True, search_allowed=False, web_allowed=False,
                execution_policy="adaptive_v1", fixed_method_requested=True, budget_overrides=BUDGET)
    url = f"/agent/jobs/{job}"

    def pending_after_turn(calls, revision, upper):
        assert engine.run_one()
        state = assert_waiting(client, job, calls=calls, tools=0)
        assert state["question"] is None and state["review"]["approved"] is None
        assert state["usage"]["compute_seconds"] == state["usage"]["known_objective_evaluations"] == 0
        assert not engine.run_one()
        pending = state["review"]["pending"]
        snapshot = state["workspace"]["formulations"][-1]
        assert pending["tool"] == "run_solver"
        assert pending["revision"] == snapshot["revision"] == revision
        assert pending["problem_ref"] == snapshot["ref"] and pending["problem_sha256"] == snapshot["sha256"]
        assert snapshot["problem"]["variables"][0]["upper"] == upper
        assert snapshot["problem"]["objectives"][0]["expression"] == "(x-3)**2+2"
        return {key: pending[key] for key in ("review_id", "problem_ref", "problem_sha256", "revision")}

    first = pending_after_turn(calls=2, revision=1, upper=10)
    checked(client.post(url + "/review", json=first | {"decision": "revise", "comment": REVISION}), 202)
    second = pending_after_turn(calls=3, revision=2, upper=1)
    assert second["problem_ref"] != first["problem_ref"] and second["problem_sha256"] != first["problem_sha256"]
    assert client.post(url + "/review", json=first | {"decision": "approve"}).status_code == 409
    assert not engine.run_one()

    checked(client.post(url + "/review", json=second | {"decision": "approve"}), 202)
    assert engine.run_one()
    report = checked(client.get(url + "/report"))
    assert report["termination_reason"] == "final_answer"
    assert [step["tool"] for step in report["facts"]["steps"]] == ["run_solver", "verify_solution"]
    assert report["final"]["problem_ref"] == second["problem_ref"]
    selected = report["facts"]["selected"]
    assert selected["candidate"]["problem_ref"] == second["problem_ref"]
    assert selected["candidate"]["values"]["x"] == pytest.approx(1, abs=1e-6)
    assert selected["check"]["objective_values"] == pytest.approx([6], abs=1e-6)


@pytest.mark.parametrize(("review", "message", "question"), [
    (True, "تابع را کمینه کن. کران بالای x را بعداً می‌گویم.", {
        "kind": "ask_user", "message_fa": "برای تکمیل صورت‌بندی یک داده لازم است.",
        "questions": [{"id": "upper_bound", "text_fa": "کران بالای x چقدر است؟"}],
    }),
    (True, "کران بالا شاید ۵ باشد.", {
        "kind": "ask_user", "message_fa": "کران را روشن کنید.",
        "questions": [{"id": "confirm_bound", "text_fa": "آیا کران بالای مدل را ۵ تأیید می‌کنید؟"}],
    }),
    (False, REQUEST, CONFIRMATION),
], ids=["missing-bound", "confirm-one-value", "review-disabled"])
def test_ordinary_questions_still_wait_for_user(tmp_path, review, message, question):
    engine, client = setup(tmp_path, lambda body: reply(content=question))
    job = start(client, message, review_formulation=review, search_allowed=False, web_allowed=False)
    assert engine.run_one()
    state = current(client, job)
    assert state["status"] == "waiting_user" and state["question"] == question
    assert state["review"]["pending"] is None and state["usage"]["tool_invocations"] == 0
    assert state["usage"]["model_calls"] == 1 and not engine.run_one()


def test_repeated_textual_approval_has_bounded_feedback_and_no_implicit_consent(tmp_path):
    question = CONFIRMATION | {"questions": [{"id": "q1", "text_fa": "آیا صورت بندی پیشنهادی را تایید می کنید؟"}]}
    engine, client = setup(tmp_path, lambda body: reply(content=question))
    job = start(client, REQUEST, review_formulation=True, budget_overrides={"model_calls": 8})
    assert engine.run_one()
    state = current(client, job)
    assert state["status"] == "failed" and state["termination_reason"] == "contract_error"
    assert not state["question"] and not state["review"]["history"] and not state["review"]["approved"]
    assert state["usage"]["model_calls"] == 3 and state["usage"]["tool_invocations"] == 0
    assert state["usage"]["known_objective_evaluations"] == 0


def test_registered_review_uses_active_ref_after_revision_request(tmp_path):
    turns = []

    def model(body):
        turns.append(body)
        state = json.loads(body["messages"][-1]["content"].split("\n", 1)[1])
        active = state["active_problem_ref"]
        if len(turns) == 1:
            assert active is None
            return reply(calls=[tool("register", "register_problem", {"problem": QUADRATIC})])
        if len(turns) == 2:
            assert active == result_of(body, "register")["data"]["problem_ref"]
            return reply(content=CONFIRMATION)
        if len(turns) == 4:
            assert active == first["problem_ref"]
            revised = QUADRATIC | {"variables": [QUADRATIC["variables"][0] | {"upper": 1}]}
            return reply(calls=[tool("update", "register_problem", {"problem": revised, "supersedes_ref": active})])
        assert len(turns) in (3, 5)
        return reply(calls=[tool(f"solve-{len(turns)}", "run_solver",
                                 {"problem_ref": active, "solver_id": "scipy.minimize.slsqp"})])

    engine, client = setup(tmp_path, model)
    job = start(client, REQUEST, review_formulation=True, budget_overrides=BUDGET, fixed_method_requested=True,
                execution_policy="adaptive_v1", search_allowed=False, web_allowed=False)
    assert engine.run_one()
    first = assert_waiting(client, job, calls=3, tools=1)["review"]["pending"]
    request = {key: first[key] for key in ("review_id", "problem_ref", "problem_sha256", "revision")}
    checked(client.post(f"/agent/jobs/{job}/review", json=request | {"decision": "revise", "comment": REVISION}), 202)
    assert engine.run_one()
    state = assert_waiting(client, job, calls=5, tools=2)
    second = state["review"]["pending"]
    assert second["revision"] == 2 and second["problem_ref"] != first["problem_ref"]
    assert state["workspace"]["active_problem_ref"] == second["problem_ref"]
    assert state["usage"]["known_objective_evaluations"] == 0 and not engine.run_one()
