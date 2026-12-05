"""Structured HTML sections for the saved agent workspace."""
from html import escape


ORIGIN_LABELS = {
    "post_python": "صورت‌بندی ثبت‌شده پس از اجرای Python",
    "review_proposal": "صورت‌بندی ثبت‌شده برای بازبینی پیش از اجرا",
    "tool_input": "صورت‌بندی ثبت‌شده از ورودی ابزار",
    "unknown": "منشأ ثبت صورت‌بندی مشخص نیست",
}
TOOL_LABELS = {
    "list_capabilities": "قابلیت‌ها بررسی شدند",
    "search_sources": "منابع بررسی شدند",
    "read_data": "خواندن فایل",
    "run_solver": "اجرای حل‌گر",
    "run_python": "اجرای Python",
    "verify_solution": "بررسی مستقل جواب",
}
EVENT_LABELS = {
    "queued": "درخواست دریافت شد", "running": "عامل شروع به کار کرد",
    "model_sending": "درخواست به مدل ارسال شد", "provider_error": "خطای ارتباط با مدل",
    "problem_saved": "صورت‌بندی ثبت شد", "problem_referenced": "ارجاع به صورت‌بندی",
    "contract_feedback": "خطا برای اصلاح به عامل برگشت", "waiting_user": "منتظر پاسخ کاربر",
    "user_answered": "پاسخ کاربر ثبت شد", "resumed": "اجرا ادامه یافت",
    "cancellation_requested": "درخواست لغو ثبت شد", "stopped": "اجرا پایان یافت",
    "tool_started": "ابزار شروع شد", "tool_finished": "ابزار پایان یافت",
    "formulation_review_requested": "منتظر بازبینی صورت‌بندی",
    "formulation_review_approved": "کاربر صورت‌بندی را تأیید کرد",
    "formulation_revision_requested": "کاربر اصلاح صورت‌بندی را خواست",
}
STATUS_LABELS = {
    "completed": "پایان‌یافته", "failed": "خطا", "interrupted": "قطع‌شده",
    "cancelled": "لغوشده", "succeeded": "موفق", "partial": "ناقص",
    "rejected": "ردشده", "timed_out": "پایان مهلت", "outcome_unknown": "نتیجه نامعلوم",
}
RELATIONS = {"le": "≤", "eq": "=", "ge": "≥"}
VARIABLE_TYPES = {"real": "حقیقی", "integer": "صحیح", "binary": "دودویی"}


def _text(value):
    return escape(str(value)) if value is not None else "—"


def _literal(value):
    return f'<bdi dir="ltr">{_text(value)}</bdi>'


def _section(name, content):
    return f'<section class="report-section"><h2>{name}</h2>{content}</section>'


def _row(tag, cells):
    return "<tr>" + "".join(f"<{tag}>{cell}</{tag}>" for cell in cells) + "</tr>"


def _table(headers, rows):
    return ('<div class="table-wrap" tabindex="0"><table><thead>' + _row("th", headers)
            + "</thead><tbody>" + "".join(_row("td", row) for row in rows) + "</tbody></table></div>")


def _submission(workspace):
    submitted = workspace.get("submitted") or {}
    if not workspace:
        return ""
    text = submitted.get("text")
    content = (f'<p class="submitted-text">{_text(text)}</p>' if text is not None
               else '<p>متن اولیه در داده‌های این گزارش موجود نیست.</p>')
    if files := submitted.get("files"):
        content += _table(("فایل ورودی", "نام مستعار", "اثر انگشت"),
                          ((_literal(file["filename"]), _literal(file["alias"]), _literal(file["snapshot_sha256"]))
                           for file in files))
    return _section("مسئلهٔ ثبت‌شده", content)


def _formulation(workspace, facts):
    record = facts.get("problem")
    if not record:
        return _section("صورت‌بندی ریاضی", "<p>صورت‌بندی ثبت نشده است.</p>")
    model = record["problem"]
    revision = next((row for row in workspace.get("formulations", []) if row["ref"] == record["ref"]), {})
    content = f'<p>نسخهٔ {record["revision"]} · {_literal(record["ref"])}</p>'
    origin = ORIGIN_LABELS.get(revision.get("origin"), ORIGIN_LABELS["unknown"])
    content += f'<p>{origin} · {_literal(revision.get("registered_at"))}</p>'
    if workspace.get("review_formulation"):
        history = (workspace.get("review") or {}).get("history", [])
        decisions = [row for row in history if row["problem_ref"] == record["ref"]]
        approved = decisions and decisions[-1]["decision"] == "approve"
        review = "همین نسخه پیش از اجرا تأیید شد." if approved else "تأیید کاربر برای این نسخه ثبت نشده است."
    else:
        review = "بازبینی کاربر برای این کار فعال نبود." if workspace else "اطلاعات بازبینی کاربر در این گزارش موجود نیست."
    content += f"<p><strong>بازبینی کاربر</strong> · {review}</p>"
    content += _table(("جهت", "تابع هدف"),
                      ((_text({"minimize": "کمینه‌سازی", "maximize": "بیشینه‌سازی"}.get(obj["sense"], obj["sense"])),
                        _literal(f'{obj["name"]} = {obj["expression"]}')) for obj in model["objectives"]))
    content += f'<h3>متغیرها ({len(model["variables"])})</h3>' + _table(
        ("نام", "نوع", "کران پایین", "کران بالا"),
        ((_literal(var["name"]), _text(VARIABLE_TYPES.get(var["type"], var["type"])),
          _literal(var.get("lower")), _literal(var.get("upper"))) for var in model["variables"]),
    )
    if constraints := model.get("constraints"):
        content += "<h3>قیود</h3>" + _table(("نام", "قید"),
                  ((_literal(row["name"]), _literal(
                      f'{row["lhs"]} {RELATIONS.get(row["relation"], row["relation"])} {row["rhs"]}'
                  )) for row in constraints))
    else:
        content += "<p>قید عمومی ثبت نشده است.</p>"
    if params := model.get("parameters"):
        content += "<h3>پارامترها</h3>" + _table(("نام", "مقدار"),
                                                 ((_literal(name), _literal(value)) for name, value in params.items()))
    if data_refs := model.get("data_refs"):
        artifacts = {row["ref"]: row["name"] for row in facts.get("records", []) if row["kind"] == "artifact"}
        content += "<h3>داده‌های مدل</h3>" + _table(("فایل", "ارجاع"),
                                                   ((_literal(artifacts.get(ref)), _literal(ref)) for ref in data_refs))
    if assumptions := model.get("assumptions"):
        content += "<h3>فرض‌های ثبت‌شده</h3><ul>" + "".join(f"<li>{_text(item)}</li>" for item in assumptions) + "</ul>"
    return _section("صورت‌بندی ریاضی", content)


def _answer(facts):
    selected = facts.get("selected") or {}
    if not (candidate := selected.get("candidate")):
        return _section("جواب و بررسی مستقل", "<p>جواب منتخب با بررسی مستقل ثبت نشده است.</p>")
    check = selected.get("check", {})
    run = selected.get("run") or {}
    content = (
        f'<p>منشأ جواب · {_literal(run.get("origin", candidate.get("origin")))}'
        f' · {_literal(candidate.get("ref"))}<br>ارجاع صورت‌بندی · {_literal(candidate.get("problem_ref"))}'
        f'<br>بررسی مستقل · {_literal(check.get("status"))} · {_literal(selected.get("verification_ref"))}</p>'
    )
    content += _table(("متغیر", "مقدار جواب"), ((_literal(name), _literal(val)) for name, val in candidate["values"].items()))
    if objectives := check.get("objectives"):
        content += "<h3>بازمحاسبهٔ تابع هدف</h3>" + _table(
            ("هدف", "مقدار بازحساب‌شده", "وضعیت"),
            ((_literal(item["name"]), _literal(item.get("value")), "✓ موفق" if item["passed"] else "✕ ناموفق")
             for item in objectives),
        )
    for heading, key in (("کنترل دامنه و نوع متغیرها", "domains"), ("کنترل قیود", "constraints")):
        if checks := check.get(key):
            content += f"<h3>{heading}</h3>" + _table(
                ("مورد", "آزمون", "نقض", "وضعیت"),
                ((_literal(item.get("variable", item.get("name"))),
                  _literal("integer" if item.get("kind") == "integrality" else
                           f'{item.get("lhs", "—")} {RELATIONS.get(item.get("relation"), "—")} {item.get("rhs", "—")}'),
                  _literal(item.get("violation")), "✓ موفق" if item["passed"] else "✕ ناموفق")
                 for item in checks),
            )
    content += "<p>بررسی مستقل، جواب را در برابر صورت‌بندی ثبت‌شده ارزیابی می‌کند. گواهی بهینگی سراسری جداگانه است.</p>"
    return _section("جواب و بررسی مستقل", content)


def _methods(facts, narrative, narrative_origin):
    runs = [row for row in facts.get("records", []) if
            row["kind"] == "run" and row.get("problem_ref") == facts.get("problem_ref")]
    names = {row["solver_id"] for row in runs if row.get("solver_id")}
    if len(names) == 1:
        content = f"<p>یک روش برای این صورت‌بندی ثبت شد · {_literal(next(iter(names)))}</p>"
    elif names:
        content = _table(("روش", "وضعیت", "مقادیر هدف اعلام‌شده"),
                         ((_literal(run.get("solver_id")), _text(STATUS_LABELS.get(run["status"], run["status"])),
                           _literal(run.get("reported_objective_values"))) for run in runs))
    else:
        content = "<p>روش محاسباتی برای این صورت‌بندی ثبت نشده است.</p>"
    for comparison in facts.get("comparisons", []):
        if scores := comparison.get("scores"):
            content += "<h3>مقایسهٔ ثبت‌شده</h3>" + _table(
                ("روش", "میانهٔ مقدار هدف"),
                ((_literal(name), _literal(score)) for name, score in scores.items()),
            )
        elif comparison.get("reason"):
            content += f'<p>{_text(comparison["reason"])}</p>'
    content += f"<h3>توضیح ثبت‌شده</h3><p>{_literal(narrative_origin)}</p><article>{narrative}</article>"
    return _section("روش اجرا و دلیل ثبت‌شده", content)


def _activities(events, facts):
    content = ""
    if events:
        def activity(event):
            event_type = event["type"]
            status = event.get("status")
            if event_type == "stopped" and event.get("reason") == "final_answer":
                title = "گزارش نهایی آماده شد"
            elif event_type == "tool_finished" and status == "succeeded":
                title = TOOL_LABELS.get(event.get("tool"), EVENT_LABELS["tool_finished"])
            else:
                title = EVENT_LABELS.get(event_type, event_type)
            return (_text(title), _literal(event.get("tool")), _text(STATUS_LABELS.get(status, status)),
                    _literal(event.get("time")), _literal(event.get("duration_seconds")))

        content = _table(("فعالیت ثبت‌شده", "ابزار", "وضعیت", "زمان", "مدت (ثانیه)"),
                         (activity(event) for event in events))
    elif steps := facts.get("steps"):
        content = _table(("ابزار", "وضعیت"),
                         ((_literal(step["tool"]), _text(STATUS_LABELS.get(step["status"], step["status"])))
                          for step in steps))
    sources = [row for row in facts.get("records", []) if row["kind"] == "source"]
    if sources:
        content += "<h3>منابع ثبت‌شده</h3>" + _table(
            ("منبع", "نشانی", "ارجاع"),
            ((_text(row.get("title")), _literal(row.get("url")), _literal(row["ref"])) for row in sources),
        )
    else:
        content += "<p>منبع پژوهشی برای این کار ثبت نشده است.</p>"
    return _section("فعالیت‌ها و منابع", content)


def _usage(usage, termination_reason):
    items = (
        ("ارسال‌های مدل این کار", "model_calls"),
        ("زمان فعال عامل (ثانیه)", "active_seconds"),
        ("زمان محاسبات ثبت‌شده (ثانیه)", "compute_seconds"),
        ("ارزیابی‌های معلوم تابع هدف", "known_objective_evaluations"),
    )
    coverage = usage.get("evaluation_coverage")
    number_rows = ((label, _literal(None if key == "known_objective_evaluations"
                                     and coverage == "not_applicable" else usage.get(key))) for label, key in items)
    content = _table(("دامنهٔ مصرف", "مقدار ثبت‌شده"), number_rows)
    if coverage == "partial":
        content += "<p>پوشش ارزیابی تابع هدف جزئی است. شمار کل ارزیابی‌ها مشخص نیست.</p>"
    content += f"<p>علت توقف · {_literal(termination_reason)}</p>"
    return _section("مصرف و حدود نتیجه", content)


def report_sections(workspace, events, facts, usage, narrative, origin, termination_reason):
    return (_submission(workspace) + _formulation(workspace, facts) + _answer(facts)
            + _methods(facts, narrative, origin) + _activities(events, facts) + _usage(usage, termination_reason))
