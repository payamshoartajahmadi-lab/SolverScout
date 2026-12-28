"""Small read-only timeline for the conversational workspace."""
from html import escape

from p_mc_optimizer.agent.feedback import response_outcome
from p_mc_optimizer.llm.provider import ERROR_MESSAGES
from p_mc_optimizer.reporting.presentation import method_display_name
from p_mc_optimizer.ui.agent_views import (
    EVENT_LABEL, JOB_STATUS, TERMINATION, TOOL_LABEL, TOOL_STATUS, timestamp,
)

_STYLE = """
<style>
.ss-progress {
  direction:rtl; text-align:right; font:400 .94rem/1.85 Vazirmatn,Tahoma,sans-serif;
  max-width:44rem; margin:.4rem auto; color:#f5f7ff; overflow-wrap:anywhere;
}
.ss-progress header {
  display:flex; flex-wrap:wrap; gap:.3rem 1rem; align-items:baseline;
  justify-content:space-between; margin-block-end:.5rem;
}
.ss-progress small, .ss-progress time {color:#b4c3db; font-size:.84rem}
.ss-progress ol {list-style:none; padding:0; margin:0}
.ss-progress ol li {
  position:relative; margin:0; padding:.2rem 1.3rem .2rem 0; display:flex;
  align-items:baseline; gap:.6rem; justify-content:space-between; font-size:inherit;
}
.ss-progress li:not(:last-child)::after {
  content:""; position:absolute; top:1.28rem; bottom:-.9rem; right:.35rem;
  width:1px; background:#34475c;
}
.ss-progress li::before {
  content:""; position:absolute; top:.87rem; right:.13rem;
  width:.5rem; height:.5rem; border-radius:50%; background:#69f1d2;
}
.ss-progress li.current::before {background:#38e2ef; box-shadow:0 0 9px #38e2ef88}
.ss-progress li.notice::before {background:#fda481}
.ss-progress li.notice span {color:#fda481}
.ss-progress li.resolved span {color:#8ce4cf}
.ss-progress time {font-variant-numeric:tabular-nums; white-space:nowrap; flex-shrink:0}
</style>
"""


def status_text(job: dict) -> str:
    """A completed job may have run out of budget with no final model answer."""
    status = job.get("status")
    if status in {"queued", "running"} and job.get("cancel_requested"):
        return "در انتظار توقف"
    if status == "completed" and job.get("termination_reason") == "budget_exhausted":
        return TERMINATION["budget_exhausted"]
    return JOB_STATUS.get(status, ("", "وضعیت نامشخص"))[1]


def _counts(usage):
    labels = {"live_api_attempts": "تلاش ارسال به مدل", "offline_model_calls": "تماس آزمایشی",
              "replay_model_calls": "بازپخش", "unknown_model_calls": "تماس با منشأ نامعلوم",
              "tool_invocations": "فراخوانی ابزار"}
    if "live_api_attempts" not in usage and "unknown_model_calls" not in usage:
        labels["model_calls"] = "رکورد مدل با منشأ نامعلوم"
    parts = []
    for field, label in labels.items():
        value = usage.get(field)
        if type(value) is int and value >= 0 and (value or field in {"live_api_attempts", "tool_invocations"}):
            parts.append(f"{value} {label}")
    return " · ".join(parts).translate(str.maketrans("0123456789", "۰۱۲۳۴۵۶۷۸۹"))


def _step(row, last, outcome):
    """Project fixed labels and registered method names, never raw arguments or errors."""
    kind = row.get("type")
    if kind in {"tool_started", "tool_finished"}:
        done, action = TOOL_LABEL.get(row.get("tool"), ("ابزار اجرا شد", "اجرای ابزار"))
        if kind == "tool_started":
            return "current", action
        state = row.get("status")
        if state == "succeeded":
            if row["tool"] == "run_solver":
                invocation = row.get("invocation") or {}
                args = invocation.get("arguments")
                stage = args.get("adaptive_stage") if isinstance(args, dict) else None
                phase = stage.get("phase") if isinstance(stage, dict) else None
                result = (invocation.get("result") or {}).get("data") or {}
                method = result.get("solver_id")
                if phase == "refinement" and method == "scipy.minimize.slsqp":
                    return "", "پالایش محلی با SLSQP انجام شد"
                if (phase in ("comparison", "main") and isinstance(method, str)
                        and method.startswith("mealpy:") and method == args.get("solver_id")
                        and result.get("config_id") and result["config_id"] == args.get("config_id")):
                    label = "آزمون کوتاه" if phase == "comparison" else "حل اصلی"
                    return "", f"{label} با {method_display_name(method)} انجام شد"
            return "", done
        return "notice", f'{action} · {TOOL_STATUS.get(state, ("", "وضعیت نامشخص"))[1]}'
    if kind == "stopped":
        reason = row.get("reason")
        return ("" if reason == "final_answer" else "notice"), TERMINATION.get(reason, status_text(row))
    if kind == "provider_error":
        return "notice", ERROR_MESSAGES.get(row.get("code"), "ارتباط با مدل خطا داد. تنظیمات مدل را بررسی کنید.")
    if kind == "contract_feedback" and row.get("code") == "TOOL_CALLING_UNSUPPORTED":
        return "notice", "در تنظیمات، مدلی با پشتیبانی از فراخوانی ابزار انتخاب کنید."
    if kind == "contract_feedback":
        cause = (row.get("diagnosis") or {}).get("kind")
        label = {"math_delimiter_escape": "قالب فرمول در پاسخ مدل",
                 "json_escape": "قالب متن در پاسخ مدل",
                 "json_syntax": "ساختار JSON پاسخ مدل"}.get(cause, "پاسخ مدل")
        if outcome["resolution"] == "corrected":
            action = "خودکار اصلاح شد" if outcome["automatic"] else "اصلاح شد"
            return "resolved", f"ایراد در {label} · {action}"
        if outcome["resolution"] == "not_confirmed":
            return "notice", f"{label} نیاز به اصلاح داشت · اصلاح تأیید نشد"
        return "notice", f"{label} برای اصلاح برگشت"
    if kind == "configuration_profile_saved":
        return "", "تحلیل ویژگی‌های مسئله ثبت شد"
    if kind == "model_sending":
        return "current", "در انتظار پاسخ مدل"
    if kind == "model_replayed":
        return "", "پاسخ ذخیره‌شدهٔ مدل بازپخش شد"
    if kind == "model_reserved" or (kind == "model_response_received" and not last):
        return None
    if kind in EVENT_LABEL:
        tone = "notice" if kind == "cancellation_requested" else ""
        return tone, EVENT_LABEL[kind][1]
    return None


def render_status(job: dict, events: list[dict]) -> str:
    """Show at most five recent steps from the ordered events of the current job."""
    items = []
    for index in range(len(events) - 1, -1, -1):
        row = events[index]
        last = index == len(events) - 1
        # A start without a finish after an interruption is not an active task.
        if row.get("type") in {"tool_started", "model_sending"} and (
                not last or job.get("status") != "running"):
            continue
        outcome = response_outcome(events, index) if row.get("type") == "contract_feedback" else None
        step = _step(row, last, outcome)
        if not step:
            continue
        tone, label = step
        time = timestamp(row.get("time"), short=True)
        clock = f'<time dir="ltr">{escape(time)}</time>' if time else ""
        items.append(f'<li class="{tone}"><span>{escape(label)}</span>{clock}</li>')
        if len(items) == 5:
            break
    if not items and job.get("termination_reason") in TERMINATION:
        items.append(f'<li><span>{escape(TERMINATION[job["termination_reason"]])}</span></li>')
    stats = escape(_counts(job.get("usage") or {}))
    limit = (job.get("budget") or {}).get("objective_evaluations")
    usage = job.get("usage") or {}
    used = usage.get("known_objective_evaluations")
    if job.get("adaptive_evaluation_limit") and type(limit) is int and type(used) is int:
        progress = f"{used:,} از {limit:,} ارزیابی ثبت‌شده"
        stats += " · " + progress.translate(str.maketrans("0123456789,", "۰۱۲۳۴۵۶۷۸۹٬"))
    steps = f'<ol>{"".join(reversed(items))}</ol>' if items else ""
    return (_STYLE + '<section class="ss-progress" aria-label="روند اجرا" aria-live="polite">'
            f'<header><strong>روند اجرا</strong><small>{stats}</small></header>{steps}</section>')
