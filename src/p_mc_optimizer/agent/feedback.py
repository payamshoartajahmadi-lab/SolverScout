"""Safe descriptions of rejected responses. Never return the model's rejected text."""
import json

from p_mc_optimizer.domain.models import strict_json_loads
from p_mc_optimizer.llm.agent_provider import assistant_message


def json_diagnosis(error: json.JSONDecodeError):
    kind = "json_syntax"
    reason = "ساختار JSON پاسخ مدل معتبر نبود."
    if error.msg.startswith("Invalid \\escape"):
        kind = "json_escape"
        reason = "در متن JSON پاسخ مدل، بعد از بک‌اسلش نویسه‌ای غیرمجاز آمده بود."
        marker = error.doc[error.pos:error.pos + 2]
        if marker in (r"\(", r"\)", r"\[", r"\]"):
            kind = "math_delimiter_escape"
            reason = ("مدل در رشتهٔ JSON برای علامت مرزی فرمول LaTeX یک بک‌اسلش نوشته بود. "
                      "برای ثبت آن در JSON باید بک‌اسلش را دو بار نوشت.")
    return {"kind": kind, "line": error.lineno, "column": error.colno, "reason_fa": reason}


def response_diagnosis(conn, job_id, sequence):
    """Reconstruct only a proven syntax error, including for jobs predating this view."""
    row = conn.execute(
        """SELECT m.response FROM (
               SELECT payload FROM agent_events WHERE job=? AND seq<? ORDER BY seq DESC LIMIT 1
           ) AS previous JOIN agent_model_calls m ON m.id=json_extract(previous.payload,'$.call_id')
           WHERE m.job=? AND m.purpose='agent_turn' AND m.status='processed'
             AND json_extract(previous.payload,'$.type') IN ('model_response_received','model_replayed')
             AND length(m.response)<=1048576""",
        (job_id, sequence, job_id),
    ).fetchone()
    if not row:
        return None
    try:
        saved = json.loads(row["response"])
        if saved["status"] != "received":
            return None
        message = assistant_message(saved["raw"])
        if message.get("tool_calls") or not message.get("content"):
            return None
    except (ValueError, KeyError, TypeError, RecursionError):
        return None
    try:
        strict_json_loads(message["content"], limit=65536)
    except json.JSONDecodeError as error:
        return json_diagnosis(error)
    except (ValueError, RecursionError):
        pass
    return None


def response_outcome(events, index):
    """Use ordered events, including later pages, instead of a stale last_contract_error."""
    later = events[index + 1:]
    stop = next((e for e in later if e["type"] == "stopped"), None)
    if not stop:
        return {"resolution": "pending"}
    if stop.get("status") != "completed" or stop.get("reason") != "final_answer":
        return {"resolution": "not_confirmed"}
    before_stop = later[:later.index(stop)]
    if not before_stop or before_stop[-1]["type"] not in {"model_response_received", "model_replayed"}:
        return {"resolution": "not_confirmed"}
    kinds = {e["type"] for e in before_stop}
    automatic = not kinds.intersection({"waiting_user", "user_answered", "formulation_review_requested",
                                        "formulation_review_approved", "formulation_revision_requested", "resumed"})
    return {"resolution": "corrected", "automatic": automatic,
            "tools_after_feedback": bool(kinds.intersection({"tool_started", "tool_finished"})),
            "resolution_fa": "پاسخ جدید مدل قالب معتبر داشت و به‌عنوان پاسخ نهایی ثبت شد."}
