"""Structured HTML sections for the saved agent workspace."""
from html import escape
from json import dumps

from p_mc_optimizer.reporting.landscape import configuration_analysis_view, render_configuration_analysis

from .workspace_read import (CATALOG_CONFIGURATION_LABELS, EVALUATION_LABELS, METHOD_ORIGINS,
                             SOLVE_PROVENANCE_LABELS, USAGE_LABELS, presentation_from_report,
                             registered_method_metadata)


ORIGIN_LABELS = {
    "registered_problem": "صورت‌بندی ثبت‌شده پیش از محاسبه",
    "post_python": "صورت‌بندی ثبت‌شده پس از اجرای Python",
    "review_proposal": "صورت‌بندی ثبت‌شده برای بازبینی پیش از اجرا",
    "tool_input": "صورت‌بندی ثبت‌شده از ورودی ابزار",
    "unknown": "منشأ ثبت صورت‌بندی مشخص نیست",
}
TOOL_LABELS = {
    "list_capabilities": "قابلیت‌ها بررسی شدند",
    "search_sources": "منابع بررسی شدند",
    "read_source": "خواندن متن منبع",
    "register_problem": "ثبت مدل مسئله",
    "profile_problem": "تحلیل نمونه‌های مسئله",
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
    if model.get("schema_version") == "agent.executable_problem/1":
        content += f'<p class="submitted-text">{_text(model["statement_markdown"])}</p>'
        content += _table(("نام هدف", "جهت", "واحد"),
                          ((_literal(row["name"]), _text(row["sense"]), _text(row.get("unit") or "—"))
                           for row in model["objectives"]))
        if model["checks"]:
            content += "<h3>کنترل‌های مدل</h3>" + _table(
                ("کنترل", "شرح", "نوع"),
                ((_literal(row["name"]), _text(row["description_fa"]), _literal(row.get("relation", row["kind"])))
                 for row in model["checks"]))
        if bindings := record.get("source_bindings"):
            content += f'<p>منابع صورت‌بندی · {_literal(dumps(bindings, ensure_ascii=False))}</p>'
        content += ("<details><summary>ساختار جواب و کد ارزیاب تولیدشده</summary>"
                    f'<pre dir="ltr">{_text(dumps(model["solution_schema"], ensure_ascii=False, indent=2))}</pre>'
                    f'<pre dir="ltr">{_text(model["evaluator"]["code"])}</pre></details>')
    else:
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


def _answer(facts, presentation):
    label = f'<p><strong>{_text(presentation["validation_label_fa"])}</strong></p>'
    if presentation.get("verification_limit_fa"):
        label += f'<p>{_text(presentation["verification_limit_fa"])}</p>'
    selected = facts.get("selected") or {}
    if not (candidate := selected.get("candidate")):
        return _section("جواب و شواهد بررسی", label)
    check = selected.get("check", {})
    run = selected.get("run") or {}
    content = label + (
        f'<p>منشأ جواب · {_literal(run.get("origin", candidate.get("origin")))}'
        f' · {_literal(candidate.get("ref"))}<br>ارجاع صورت‌بندی · {_literal(candidate.get("problem_ref"))}'
        f'<br>سطح بررسی · {_literal(presentation["verification_level"])} · {_literal(selected.get("verification_ref"))}</p>'
    )
    if producing := presentation.get("presented_configuration"):
        content += (f'<p>اجرای مولد این جواب · {_literal(presentation.get("presented_run_ref"))}'
                    f'<br>تنظیم مؤثر همین اجرا · {_literal(producing.get("effective_config_id"))}</p>')
    values = presentation.get("solution") or {}
    if presentation["representation"] != "agent.executable_problem/1":
        content += _table(("متغیر", "مقدار جواب"), ((_literal(name), _literal(val)) for name, val in values.items()))
    elif route := values.get("route"):
        content += f'<p>ترتیب مسیر · {_literal(" → ".join(map(str, route)))}</p>'
    elif tasks := values.get("tasks"):
        content += _table(("سفارش", "عملیات", "ماشین", "شروع", "پایان"),
                          (tuple(_literal(row[key]) for key in ("job", "operation", "machine", "start", "end"))
                           for row in tasks))
    else:
        content += f'<pre dir="ltr">{_text(dumps(values, ensure_ascii=False, indent=2))}</pre>'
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
    if checks := check.get("checks"):
        content += "<h3>کنترل‌های مدل اجرایی</h3>" + _table(
            ("نام", "وضعیت"), ((_literal(row.get("name")), "✓ موفق" if row.get("passed") else "✕ ناموفق")
                              for row in checks))
    content += f'<p>شاهد بهینگی · {_literal(presentation["optimality_evidence"])}</p>'
    return _section("جواب و شواهد بررسی", content)


def _methods(facts, narrative, narrative_origin, presentation):
    runs = [row for row in facts.get("records", []) if
            row["kind"] == "run" and row.get("problem_ref") == facts.get("problem_ref")]
    names = {(row["solver_id"], row.get("config_id")) for row in runs if row.get("solver_id")}
    methods = presentation["methods"]
    has_generated = any(row["execution_path"] == "python.generated" for row in methods)
    if methods and (presentation["representation"] == "agent.executable_problem/1" or has_generated):
        content = _table(("روش", "کتابخانه", "منشأ نام و کتابخانه", "وضعیت", "هدف گزارش‌شده", "زمان محاسبه"),
                         ((_literal(row["name"]), _literal(row["library"]), _text(METHOD_ORIGINS.get(row["method_origin"])),
                           _literal(row["status"]), _literal(row["objective_values"]), _literal(row["compute_seconds"]))
                          for row in methods))
    elif len(names) == 1:
        solver_name, config_id = next(iter(names))
        content = f"<p>یک روش برای این صورت‌بندی ثبت شد · {_literal(solver_name)}"
        if config_id is not None:
            content += f" · {_literal(config_id)}"
        content += "</p>"
    elif names:
        content = _table(("روش", "تنظیم اجرا", "وضعیت", "مقادیر هدف اعلام‌شده"),
                         ((_literal(run.get("solver_id")), _literal(run.get("config_id")),
                           _text(STATUS_LABELS.get(run["status"], run["status"])),
                           _literal(run.get("reported_objective_values"))) for run in runs))
    else:
        content = "<p>روش محاسباتی برای این صورت‌بندی ثبت نشده است.</p>"
    for row in methods:
        generated = row["execution_path"] == "python.generated"
        recorded_settings = registered_method_metadata(row)
        if not generated and not row["runtime_fingerprint"] and "config_id" not in row and not recorded_settings:
            continue
        metadata = {"مسیر اجرا": row["execution_path"]}
        if row["backend"] is not None:
            metadata["محیط اجرا"] = row["backend"]
        metadata.update({label: row[key] for key, label in SOLVE_PROVENANCE_LABELS.items()
                         if generated or row[key] is not None})
        metadata.update({label: row[key] for key, label in CATALOG_CONFIGURATION_LABELS.items() if key in row})
        metadata.update(recorded_settings)
        content += (f'<details><summary>فرادادهٔ اجرا · {_literal(row["ref"])}</summary>'
                    + _table(("ویژگی", "مقدار"), ((_text(key), _literal(value if value is not None else "ثبت نشده"))
                                                    for key, value in metadata.items())) + "</details>")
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
            ("منبع", "نوع/نشانی", "ارجاع", "هش سند و قطعه"),
            ((_text(row.get("title")), _literal(row.get("url") or row.get("source_kind")), _literal(row["ref"]),
              _literal(" / ".join(filter(None, (row.get("document_sha256"), row.get("passage_sha256"))))))
             for row in sources),
        )
    else:
        content += "<p>منبع پژوهشی برای این کار ثبت نشده است.</p>"
    return _section("فعالیت‌ها و منابع", content)


def _usage(usage, termination_reason):
    items = (
        *((label, key) for key, label in USAGE_LABELS.items()),
        ("زمان فعال عامل (ثانیه)", "active_seconds"),
        ("زمان محاسبات ثبت‌شده (ثانیه)", "compute_seconds"),
        ("ارزیابی‌های معلوم تابع هدف", "known_objective_evaluations"),
        *((("ارزیابی‌های معلوم نمونه‌گیری", "known_profile_objective_evaluations"),
           ("ارزیابی‌های معلوم حل‌گر", "known_solver_objective_evaluations"),
           ("ارزیابی‌های معلوم بررسی مستقل", "known_verification_objective_evaluations"))
          if "known_profile_objective_evaluations" in usage else ()),
        *((label, key) for key, label in EVALUATION_LABELS.items()),
    )
    coverage = usage.get("evaluation_coverage")
    number_rows = ((label, _literal("نامعلوم" if key == "total_objective_evaluations" and coverage == "partial"
                                    else None if key == "known_objective_evaluations" and coverage == "not_applicable"
                                    else usage.get(key))) for label, key in items)
    content = _table(("دامنهٔ مصرف", "مقدار ثبت‌شده"), number_rows)
    if coverage == "partial":
        content += "<p>پوشش شمارش تابع هدف جزئی است. فراخوانی مشاهده‌شدهٔ ارزیاب فقط برای همان مرحله ثبت می‌شود.</p>"
    content += f"<p>علت توقف · {_literal(termination_reason)}</p>"
    return _section("مصرف و حدود نتیجه", content)


def report_sections(workspace, events, facts, usage, narrative, origin, termination_reason):
    presentation = presentation_from_report(facts, usage, termination_reason)
    identity = facts.get("identity") or {}
    header = _table(("شناسهٔ کار", "نسخه", "SHA کد", "نوع اجرای مدل", "مدل", "نمایش مدل", "زمان ثبت"),
                    (tuple(_literal(identity.get(key)) for key in ("job_id", "package_version", "code_sha",
                           "execution_mode", "model", "representation", "created_at")),)) if identity else ""
    return (header + _submission(workspace) + _formulation(workspace, facts) + _answer(facts, presentation)
            + render_configuration_analysis(configuration_analysis_view(facts))
            + _methods(facts, narrative, origin, presentation) + _activities(events, facts) + _usage(presentation["usage"], termination_reason))
