"""Read-only presentation of the saved P2 configuration evidence."""

from html import escape
from math import isfinite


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
}


def _show_number(value):
    return f"{value:.5g}" if type(value) in (int, float) and isfinite(value) else "نامعلوم"


def configuration_analysis_view(report):
    profile, decision = report.get("configuration_profile"), report.get("configuration_decision")
    if not isinstance(profile, dict) or not isinstance(decision, dict):
        return None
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
    pilots = {(row.get("implementation_id"), row.get("config_id")) for row in (report.get("trials") or [])
              if row.get("phase") == "pilot"}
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
        if (method, effective) in pilots:
            recommendation_rows.append(("پایلوت", "این تنظیم در مقایسهٔ روش‌ها اجرا شد."))
        elif (method, effective) in cards:
            recommendation_rows.append(("فهرست نامزدها", "این تنظیم در فهرست مؤثر این کار قرار داشت."))
    if "selected" in report:
        run = ((report.get("selected") or {}).get("run") or {})
        if run.get("profile_ref"):
            recommendation_rows.append(("پیوند پیشنهاد به حل", run["profile_ref"]))
    elif report.get("selected_algorithm_id"):
        recommendation_rows.append(("روش منتخب پس از پایلوت", report["selected_algorithm_id"]))
    return [(label, value) for label, value in [*summary, *recommendation_rows] if value is not None]


def render_configuration_analysis(view):
    if not view:
        return ""
    rows = "".join(
        f'<div><strong>{escape(label)}</strong> · <bdi style="overflow-wrap:anywhere">{escape(str(value))}</bdi></div>'
        for label, value in view
    )
    return '<section data-block="configuration-analysis"><h2>تحلیل نمونه‌ها و پیشنهاد پیکربندی</h2>' + rows + "</section>"
