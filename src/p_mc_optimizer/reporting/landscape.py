"""Read-only presentation of the saved P2 configuration evidence."""

from collections import Counter
from html import escape
from math import isfinite
from re import fullmatch

from p_mc_optimizer.domain.models import PILOT_EVALUATIONS, PILOT_REPEATS


REASONS = {
    "interaction_and_fit_met": "تعامل متغیرها زیاد و برازش درجهٔ دو قوی بود.",
    "threshold_not_met": "مقادیر اندازه‌گیری‌شده به هر دو مرز قاعده نرسیدند.",
    "constant_objective": "مقدار تابع در نمونه‌ها تغییر مؤثری نداشت.",
    "rank_deficient": "رتبهٔ داده برای برازش معتبر کافی نبود.",
    "insufficient_samples": "تعداد نمونه برای برازش درجهٔ دو کافی نبود.",
    "constant_variables": "دست‌کم یک متغیر در نمونه‌ها تغییر مؤثری نداشت.",
    "fit_error": "برازش درجهٔ دو روی داده‌های نمونه موفق نشد.",
    "nonfinite_width": "عرض دست‌کم یکی از کران‌ها برای تحلیل قابل محاسبه نبود.",
    "proposed_configuration_unqualified": "تنظیم پیشنهادی در فهرست مجاز این کار وجود نداشت.",
    "default_unavailable": "تنظیم پیش‌فرض برای این مسیر در دسترس نبود.",
    "PILOT_500_UNQUALIFIED": "تنظیم برای پایلوت ۵۰۰ ارزیابی تأیید نشده است.",
    "NUMERIC_POLICY_QUALIFICATION_REQUIRED": "مجوز لازم برای اجرای مبتنی بر بودجه ثبت نشده است.",
    "CONFIGURATION_DECISION_INVALID": "تصمیم یا شواهد تحلیلِ همین اجرا قابل تأیید نبود.",
    "CONFIGURATION_PROFILE_INVALID": "شواهد نمونه‌گیری همین اجرا اعتبارسنجی نشد.",
    "COMPUTE_TIMEOUT": "مهلت تحلیل پایان یافت.",
    "USER_CANCELLED": "تحلیل به درخواست کاربر متوقف شد.",
    "time_budget": "مهلت تحلیل پایان یافت.",
    "cancelled": "تحلیل به درخواست کاربر متوقف شد.",
    "configuration_error": "ثبت تصمیم پیکربندی با خطا روبه‌رو شد.",
    "interrupted": "رکورد پایان تحلیل ثبت نشده است.",
}
ANALYSIS_STATUS = {
    "completed": "تحلیل از شواهد همین کار ثبت شد.",
    "failed": "تحلیل با خطا پایان یافت.",
    "invalid": "شواهد تحلیل اعتبارسنجی نشد.",
    "interrupted": "تحلیل پیش از ثبت نتیجه متوقف شد.",
    "not_computed": "تحلیل برای این کار هنوز آغاز نشده بود.",
}


def _show_number(value):
    return f"{value:.5g}" if type(value) in (int, float) and isfinite(value) else "نامعلوم"


def _pilot_ready(trial):
    history = trial.get("history_sha256")
    best = trial.get("best")
    identity = ("job_id", "trial_id", "execution_id", "problem_math_hash")
    return (
        trial.get("execution_status") == "completed"
        and trial.get("termination_reason") == "evaluation_budget"
        and all(type(trial.get(key)) is int and trial[key] == PILOT_EVALUATIONS for key in
                ("evaluation_quota", "started_evaluations", "successful_evaluations"))
        and all(type(trial.get(key)) is int and trial[key] == 0 for key in
                ("failed_evaluations", "rejected_proposals"))
        and trial.get("error") is None
        and trial.get("history_complete") is True
        and isinstance(history, str) and fullmatch("[0-9a-f]{64}", history) is not None
        and isinstance(best, dict) and best.get("status") == "successful"
        and trial.get("attempt_id") == trial.get("execution_id")
        and all(isinstance(trial.get(key), str) and trial[key] and best.get(key) == trial[key] for key in identity)
    )


def _pilot_view(report, method, config):
    if not config:
        return []
    trials = [
        trial for trial in (report.get("trials") or [])
        if isinstance(trial, dict) and trial.get("phase") == "pilot"
        and (trial.get("implementation_id"), trial.get("config_id")) == (method, config)
    ]
    if not trials:
        return []
    groups = {index: [] for index in range(PILOT_REPEATS)}
    for trial in trials:
        index = trial.get("replicate_index")
        if type(index) is int and index in groups:
            groups[index].append(trial)

    def count(predicate):
        return sum(any(predicate(trial) for trial in group) for group in groups.values())

    reserved = count(lambda trial: bool(trial.get("trial_id")) and trial.get("evaluation_quota") == PILOT_EVALUATIONS)
    started = count(lambda trial: type(trial.get("started_evaluations")) is int and trial["started_evaluations"] > 0)
    stopped = count(lambda trial: trial.get("execution_status") in {"failed", "cancelled", "timed_out"})
    unknown = count(lambda trial: trial.get("execution_status") == "unknown_outcome")
    trial_ids = Counter(trial["trial_id"] for trial in trials if isinstance(trial.get("trial_id"), str))
    valid_ids = [
        group[0]["trial_id"] for group in groups.values()
        if len(group) == 1 and _pilot_ready(group[0]) and trial_ids[group[0]["trial_id"]] == 1
    ]
    # The per-pilot facts and the stored ranking must agree before the UI can claim participation.
    decision = report.get("decision") or {}
    metrics = decision.get("metrics") or []
    metric = [row for row in metrics if row.get("algorithm_id") == method]
    candidates = (report.get("candidate_plan") or {}).get("candidates") or []
    pairs = [row.get("config_id") for row in candidates if row.get("algorithm_id") == method]
    ranked = (
        len(trials) == len(valid_ids) == PILOT_REPEATS
        and pairs == [config]
        and decision.get("selection_status") == "selected"
        and len({row.get("algorithm_id") for row in metrics if row.get("eligible") is True}) >= 2
        and len(metric) == 1 and metric[0].get("eligible") is True and metric[0].get("trial_ids") == valid_ids
    )
    rows = [("پایلوت‌های رزروشده", reserved), ("پایلوت‌های شروع‌شده", started),
            ("تکرارهای معتبر پایلوت", len(valid_ids))]
    if any(type(trial.get("started_evaluations")) is not int for trial in trials):
        rows.append(("محدودیت شواهد پایلوت", "شمار شروع برای بعضی رکوردهای پایلوت ثبت نشده است."))
    if stopped:
        rows.append(("پایلوت‌های متوقف یا ناموفق", stopped))
    if unknown:
        rows.append(("پایلوت‌های با نتیجهٔ نامعلوم", unknown))
    if ranked:
        rows.append(("رتبه‌بندی", "این تنظیم در رتبه‌بندی معتبر پایلوت شرکت کرد."))
    return rows


def configuration_analysis_view(report):
    profile, decision = report.get("configuration_profile"), report.get("configuration_decision")
    raw_status = report.get("configuration_status")
    status = ANALYSIS_STATUS.get(raw_status) if isinstance(raw_status, str) else None
    reason = report.get("configuration_reason")
    status_rows = [("وضعیت تحلیل", status)] if status else []
    if isinstance(reason, str):
        status_rows.append(("علت", REASONS.get(reason, reason)))
    if not isinstance(profile, dict) or not isinstance(decision, dict):
        if status_rows and "elapsed_configuration_seconds" in (report.get("timing") or {}):
            elapsed = report["timing"]["elapsed_configuration_seconds"]
            status_rows.append(("زمان ثبت‌شدهٔ تحلیل (ثانیه)", _show_number(elapsed)))
        return status_rows or None
    features = profile.get("landscape_features") or {}
    source = profile.get("source") or {}
    summary = [
        ("نمونه‌های معتبر پروفایل", features.get("sample_count")),
        ("قدرت تعامل متغیرها", _show_number(features.get("interaction_strength"))),
        ("برازش درجهٔ دو (R²)", _show_number(features.get("quadratic_model_r2"))),
        ("تاریخچهٔ نمونه‌ها", source.get("history_artifact_id")),
        ("زمان استخراج (ثانیه)", _show_number(
            profile.get("extraction_seconds", (report.get("timing") or {}).get("elapsed_configuration_seconds"))
        )),
    ]
    indicators = (profile.get("landscape_interpretation") or {}).get("indicators") or {}
    interpretations = {"low": "کم", "moderate": "متوسط", "high": "زیاد", "strong": "قوی", "weak": "ضعیف",
                       "unknown": "نامعلوم"}
    for label, key in (("تفسیر تعامل", "variable_interaction"), ("تفسیر برازش", "quadratic_approximation")):
        if key in indicators:
            summary.append((label, interpretations.get(indicators[key], "نامعلوم")))
    cards = {(row["implementation_id"], row.get("config_id")) for row in (report.get("solver_cards") or [])
             if isinstance(row, dict) and "implementation_id" in row}
    recommendation_rows = []
    for row in decision.get("recommendations", []):
        method = row["implementation_id"]
        if method.rsplit(":", 1)[-1] != "OriginalDE":
            continue
        effective = row.get("effective_config_id")
        planned = row.get("proposed_config_id")
        recommendation_rows.extend([
            ("پیاده‌سازی", method),
            ("تنظیم پیش‌فرض", row.get("default_config_id")),
            ("تنظیم پیشنهادی", planned),
            ("تنظیم مجاز این مسئله", effective),
            ("جمعیت پیشنهادی", row.get("proposed_population")),
            ("جمعیت تنظیم مجاز", row.get("effective_population")),
            ("دلیل", row.get("reason_fa") or REASONS.get(row.get("reason"), row.get("reason"))),
        ])
        if (method, effective) in cards:
            recommendation_rows.append(("فهرست نامزدها", "این تنظیم در فهرست مؤثر این کار قرار داشت."))
        recommendation_rows.extend(_pilot_view(report, method, effective))
    if "selected" in report:
        run = ((report.get("selected") or {}).get("run") or {})
        if run.get("profile_ref"):
            recommendation_rows.append(("پیوند پیشنهاد به حل", run["profile_ref"]))
    elif report.get("selected_algorithm_id"):
        recommendation_rows.append(("روش منتخب پس از پایلوت", report["selected_algorithm_id"]))
    return [(label, value) for label, value in [*status_rows, *summary, *recommendation_rows] if value is not None]


def render_configuration_analysis(view):
    if not view:
        return ""
    rows = "".join(
        f'<div><strong>{escape(label)}</strong> · <bdi style="overflow-wrap:anywhere">{escape(str(value))}</bdi></div>'
        for label, value in view
    )
    return '<section data-block="configuration-analysis"><h2>تحلیل نمونه‌ها و پیشنهاد پیکربندی</h2>' + rows + "</section>"
