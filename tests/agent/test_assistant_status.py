"""Public job snapshots and ordered events are the only evidence for the timeline."""
from copy import deepcopy

import pytest

from p_mc_optimizer.ui.assistant_status import render_status, status_text


@pytest.mark.parametrize(("job", "text"), [
    ({"status": "queued"}, "در صف"),
    ({"status": "running", "cancel_requested": True}, "در انتظار توقف"),
    ({"status": "waiting_user"}, "منتظر پاسخ شما"),
    ({"status": "waiting_review"}, "در انتظار بازبینی"),
    ({"status": "interrupted"}, "اجرا متوقف شده است"),
    ({"status": "cancelled", "cancel_requested": True}, "لغوشده"),
    ({"status": "completed", "termination_reason": "budget_exhausted"}, "بودجهٔ اجرا پایان یافت"),
    ({"status": "completed", "termination_reason": "final_answer"}, "پایان اجرا"),
    ({"status": "<script>"}, "وضعیت نامشخص"),
])
def test_state_matches_job_even_when_solver_did_not_return_an_answer(job, text):
    assert status_text(job) == text


def test_timeline_follows_actions_and_uses_usage_provenance_not_event_counts():
    job = {"status": "running", "usage": {"model_calls": 10, "live_api_attempts": 2,
           "offline_model_calls": 4, "replay_model_calls": 3, "tool_invocations": 2}}
    events = [{"type": "queued"}, {"type": "running"}, {"type": "model_reserved"},
              {"type": "model_sending"}, {"type": "model_response_received"},
              {"type": "tool_started", "tool": "read_data"},
              {"type": "tool_finished", "tool": "read_data", "status": "succeeded"},
              {"type": "problem_saved"}, {"type": "tool_started", "tool": "run_solver"}]
    original = deepcopy(events)
    active = render_status(job, events)
    assert events == original
    assert "۲ تلاش ارسال به مدل" in active
    assert "۴ تماس آزمایشی" in active and "۳ بازپخش" in active
    assert "۲ فراخوانی ابزار" in active
    assert active.index("فایل خوانده شد") < active.index("صورت‌بندی ثبت شد") < active.index("اجرای حل‌گر")
    assert "حل‌گر اجرا شد" not in active and "بررسی مستقل" not in active
    events.extend([{"type": "tool_finished", "tool": "run_solver", "status": "succeeded"},
                   {"type": "model_sending", "time": "2026-03-19T13:13:59+00:00"}])
    next_step = render_status(job, events)
    assert next_step.count("<li ") == 5
    assert "درخواست دریافت شد" not in next_step and "اجرای حل‌گر" not in next_step
    assert next_step.index("حل‌گر اجرا شد") < next_step.index("در انتظار پاسخ مدل")
    assert "<time " in next_step


def test_interrupted_tool_is_not_shown_as_active_or_successful():
    job = {"status": "interrupted", "termination_reason": "tool_outcome_unknown"}
    events = [{"type": "tool_started", "tool": "run_python"},
              {"type": "stopped", "status": "interrupted", "reason": "tool_outcome_unknown"}]
    html = render_status(job, events)
    assert "Python" not in html and "نتیجهٔ ابزاری پس از وقفه قطعی نیست" in html
    assert "نتیجهٔ ابزاری پس از وقفه قطعی نیست" in render_status(job, [])


def test_failed_job_has_actionable_cause_without_exposing_arbitrary_payloads():
    private = "<img onerror=alert(1)>"
    job = {"status": "failed", "usage": {"model_calls": 3, "tool_invocations": private}}
    events = [{"type": "tool_finished", "tool": private, "status": "timed_out",
               "code": private, "time": private, "invocation": {"arguments": private, "result": private}},
              {"type": private}, {"type": "model_sending"},
              {"type": "provider_error", "code": "PROVIDER_UNREACHABLE"},
              {"type": "stopped", "status": "failed", "reason": "provider_error"}]
    html = render_status(job, events)
    assert "onerror" not in html
    assert "۳ رکورد مدل با منشأ نامعلوم" in html and "تلاش ارسال به مدل" not in html
    assert "مهلت ابزار تمام شد" in html and "اتصال شبکه را بررسی کنید" in html
    assert "در انتظار پاسخ مدل" not in html and "اجرای مدل با خطا متوقف شد" in html


def test_empty_timeline_has_no_invented_steps_or_counts():
    html = render_status({"status": "queued"}, [])
    assert "<li" not in html and "فراخوانی ابزار" not in html and "تلاش ارسال به مدل" not in html


def test_adaptive_timeline_uses_actual_completed_stage_and_counts():
    job = {"adaptive_evaluation_limit": 6000, "budget": {"objective_evaluations": 6000},
           "usage": {"known_objective_evaluations": 1000}}
    solver = "mealpy:evolutionary_based.DE:OriginalDE"
    event = {"type": "tool_finished", "tool": "run_solver", "status": "succeeded", "invocation": {
        "arguments": {"adaptive_stage": {"phase": "comparison"}, "solver_id": solver, "config_id": "a"},
        "result": {"data": {"solver_id": solver, "config_id": "a"}}}}
    rendered = render_status(job, [event])
    assert "آزمون کوتاه" in rendered and "(DE)" in rendered and "۱٬۰۰۰ از ۶٬۰۰۰" in rendered
    event["invocation"]["result"]["data"]["config_id"] = "b"
    assert "آزمون کوتاه" not in render_status(job, [event])
