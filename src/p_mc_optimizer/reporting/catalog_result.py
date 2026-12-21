"""Readable Catalog evidence projected from the saved job report."""

from html import escape

from p_mc_optimizer.reporting.presentation import format_full_value, method_display_name


PHASES = {"preflight": "بررسی اولیه", "profile": "نمونه‌گیری", "pilot": "پایلوت", "main": "اجرای اصلی"}
STATUSES = {
    "queued": "در صف", "running": "در حال اجرا", "completed": "کامل",
    "failed": "ناموفق", "cancelled": "لغو شده", "timed_out": "پایان مهلت", "unknown_outcome": "نتیجه نامعلوم",
}


def _literal(value):
    return f'<bdi dir="ltr">{escape(format_full_value(value))}</bdi>'


def _table(title, headers, rows):
    header = "".join(f'<th scope="col">{escape(value)}</th>' for value in headers)
    body = "".join("<tr>" + "".join(f"<td>{value}</td>" for value in row) + "</tr>" for row in rows)
    return (f'<h3>{title}</h3><div style="overflow-x:auto" tabindex="0" role="region" aria-label="{title}">'
            f'<table aria-label="{title}"><thead><tr>{header}</tr></thead><tbody>{body}</tbody></table></div>')


def catalog_formulation_html(spec):
    if not spec:
        return ""
    objective = spec.get("objective") or {}
    source = objective.get("source") or {}
    sense = {"minimize": "کمینه‌سازی", "maximize": "بیشینه‌سازی"}.get(objective.get("sense"), "هدف ثبت‌شده")
    formula = source.get("expression") or source.get("function_id")
    parts = [f'<p>{sense} {_literal(formula)}</p>']
    if variables := spec.get("variables"):
        parts.append(_table("متغیرها و کران‌ها", ("نام", "نوع", "کران پایین", "کران بالا"), (
            (_literal(row.get("name")), "حقیقی" if row.get("type") == "real" else _literal(row.get("type")),
             _literal(row.get("lower")), _literal(row.get("upper"))) for row in variables
        )))
    if parameters := spec.get("parameters"):
        parts.append(_table("پارامترهای ثابت", ("نام", "مقدار"), (
            (_literal(name), _literal(value)) for name, value in parameters.items()
        )))
    if spec.get("constraints") == []:
        parts.append("<p>قیدهای ثبت‌شده به کران‌های جدول محدودند.</p>")
    return "".join(parts)


def _run_values(row):
    parameters = row.get("effective_parameters")
    rendered = "، ".join(f"{_literal(key)} = {_literal(value)}" for key, value in parameters.items()) if parameters else "ثبت نشده"
    return (escape(method_display_name(row.get("implementation_id") or row.get("algorithm_id"))),
            _literal(row.get("config_id")), rendered,
            escape(STATUSES.get(row.get("execution_status"), "وضعیت ثبت نشده")),
            _literal(row.get("started_evaluations")), _literal(row.get("objective_raw")))


def catalog_result_html(report, *, include_formulation=True):
    """Keep proposals, executions and the source of the reported point distinct."""
    if report.get("schema_version") not in {"2.0", "2.1"}:
        return ""
    parts = ['<section aria-label="شواهد ثبت‌شدهٔ کار">']
    if include_formulation:
        spec = (report.get("problem_revision") or {}).get("spec")
        if formulation := catalog_formulation_html(spec):
            parts.extend(("<h2>صورت‌بندی ثبت‌شده</h2>", formulation))
    candidates = (report.get("candidate_plan") or {}).get("candidates") or []
    if candidates:
        parts.append(_table("نامزدهای پیشنهادشده", ("روش", "شناسهٔ پیکربندی"), (
            (escape(method_display_name(row.get("algorithm_id") or row.get("implementation_id"))), _literal(row.get("config_id")))
            for row in candidates
        )))
    columns = ("روش", "شناسهٔ پیکربندی پایه", "پارامترهای مؤثر", "وضعیت", "ارزیابی آغازشده", "مقدار هدف")
    for phase in ("pilot", "main"):
        runs = [row for row in report.get("trials") or [] if row.get("phase") == phase]
        if runs:
            parts.append(_table("نتایج پایلوت" if phase == "pilot" else "نتیجهٔ اجرای اصلی", columns,
                                (_run_values(row) for row in runs)))
        elif phase == "main":
            parts.append("<p>اجرای اصلی در شواهد این کار ثبت نشده است.</p>")
    origin = report.get("solution_origin") or {}
    if origin.get("phase") in PHASES:
        description = "منشأ جواب تأییدشده" if report.get("solution_status") == "valid_best_found" else "منشأ نقطهٔ ثبت‌شده"
        parts.append(f'<p>{description} · {PHASES[origin["phase"]]} · {_literal(origin.get("execution_id"))}</p>')
    if budget := report.get("budget"):
        parts.append(_table("حساب ارزیابی‌های تابع هدف", ("سقف", "شروع معلوم", "سهم با نتیجهٔ نامعلوم"), (
            tuple(_literal(budget.get(field)) for field in ("max_objective_evaluations", "known_started", "charged_unknown")),
        )))
    return "".join([*parts, "</section>"])
