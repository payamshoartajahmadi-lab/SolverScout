"""Structured HTML sections for the saved agent workspace."""
from html import escape
from json import dumps

from p_mc_optimizer.reporting.landscape import configuration_analysis_view, render_configuration_analysis

from .workspace_read import (CATALOG_CONFIGURATION_LABELS, EVALUATION_LABELS, METHOD_ORIGINS,
                             SOLVE_PROVENANCE_LABELS, USAGE_LABELS, presentation_from_report,
                             registered_method_metadata)


NARRATIVE_LABELS = {
    "llm": "توضیح کلی مدل",
    "deterministic_fallback": "خلاصهٔ خودکار اجرا",
}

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


def render_assignment_check(check):
    assignment = check.get("assignment_verification") or {}
    if not assignment:
        return ""
    content = "<h3>وارسی تخصیص از فایل اصلی</h3>"
    content += _table(("سطر", "ستون", "هزینه"),
                      ((_literal(row.get("row_id")), _literal(row.get("column_id")), _literal(row.get("cost")))
                       for row in assignment.get("assignments") or []))
    content += (f'<p>واحد هزینه · {_literal(assignment.get("cost_unit"))}'
                f'<br>هدف بازحساب‌شده از فایل · {_literal(assignment.get("objective_values"))}'
                f'<br>هش فایل بررسی‌شده · {_literal(assignment.get("artifact_sha256"))}</p>')
    if checks := assignment.get("checks"):
        labels = {"complete_variables": "کامل بودن متغیرها", "binary_values": "دودویی بودن جواب",
                  "one_per_row": "دقیقاً یک تخصیص در هر سطر", "one_per_column": "دقیقاً یک تخصیص در هر ستون",
                  "objective_matches": "تطابق هزینه با جواب گزارش‌شده"}
        content += _table(("کنترل", "وضعیت"),
                          ((_text(labels.get(row["name"], row["name"])), "✓ موفق" if row["passed"] else "✕ ناموفق")
                           for row in checks))
    return content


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
    if assignment := render_assignment_check(check):
        content += assignment
    elif presentation["representation"] != "agent.executable_problem/1":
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


def _methods(facts, presentation):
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



# Both the interactive view and the HTML export render the saved routing record.
ROUTING_FAMILIES = {
    "linear": "برنامه‌ریزی خطی پیوسته",
    "continuous_linear": "برنامه‌ریزی خطی پیوسته",
    "integer_linear": "برنامه‌ریزی خطی صحیح",
    "mixed_integer_linear": "برنامه‌ریزی خطی صحیح یا آمیخته",
    "smooth_nonlinear": "بهینه‌سازی غیرخطی هموار",
    "bounded_continuous": "بهینه‌سازی پیوستهٔ کراندار",
    "assignment": "تخصیص یک‌به‌یک",
    "assignment_one_to_one": "تخصیص یک‌به‌یک",
    "routing.tsp_cycle.v1": "دور فروشندهٔ دوره‌گرد",
    "scheduling.job_shop.v1": "زمان‌بندی کارگاهی",
    "multiobjective": "مسئلهٔ چندهدفه",
    "unknown": "خانوادهٔ مسئله هنوز مشخص نیست",
    "unformulated": "صورت‌بندی کامل نشده است",
    "invalid_model": "صورت‌بندی نامعتبر",
    "executable_general": "مدل اجرایی عمومی",
    "nondeterministic": "مدل غیرقطعی",
    "unsupported": "خانوادهٔ خارج از مسیرهای تأییدشده",
}
ROUTING_DECISIONS = {
    "discovery": "گزینه‌های سازگار پیش از حل",
    "dispatch": "انتخاب برای اجرا",
    "rejected": "درخواست اجرا رد شد",
    "clarification": "نیازمند اطلاعات کاربر",
}
ROUTING_REASONS = {
    "BUDGET_POLICY_INCOMPATIBLE": "شمارش کامل ارزیابی تابع با سقف سخت کار سازگار نیست",
    "BUDGET_EXHAUSTED": "بودجهٔ باقی‌مانده کافی نیست",
    "DEPENDENCY_UNAVAILABLE": "وابستگی لازم در محیط نصب نشده یا در دسترس نیست",
    "RUNTIME_ENVIRONMENT_CHANGED": "محیط اجرا از زمان ثبت کار تغییر کرده است",
    "UNSUPPORTED_PROBLEM_REPRESENTATION": "نمایش مدل با این روش سازگار نیست",
    "SOLVER_NOT_REGISTERED": "روش ثبت‌شده در برنامه وجود ندارد",
    "AFFINE_OBJECTIVE_AND_CONSTRAINTS": "هدف‌ها و همهٔ قیود مدل خطی‌اند",
    "CONTINUOUS_VARIABLES": "همهٔ متغیرهای مدل حقیقی‌اند",
    "INTEGER_DOMAIN_PRESERVED": "مدل متغیر صحیح یا دودویی دارد؛ نوع متغیر در انتخاب روش حفظ می‌شود",
    "STRUCTURAL_SMOOTHNESS": "همواری مدل از ساختار عبارت‌ها احراز شده است",
    "NOT_AFFINE_MODEL": "دست‌کم یک عبارت هدف یا قید غیرخطی است",
    "BOUNDED_CATALOG_DOMAIN": "مدل تک‌هدفهٔ قطعی و حقیقی با کران متناهی و بدون قید عمومی با Catalog سازگار است",
    "ASSIGNMENT_FILE_BOUND": "ماتریس هزینه و الزام یک‌به‌یک به فایل ثبت‌شده و مدل دودویی متصل‌اند",
    "REGISTERED_CHECKER_BOUND": "قرارداد ساختاری با بررسی‌کنندهٔ مستقل ثبت‌شده سازگار است",
    "MULTIPLE_OBJECTIVES_NO_SCALARIZATION": "چند هدف ثبت شده‌اند و تبدیل خودکار به یک هدف مجاز نیست",
    "GLOBAL_OPTIMALITY_REQUIRED": "کاربر تضمین بهینگی خواسته است",
    "GLOBAL_SEARCH_REQUIRED": "کاربر جست‌وجوی سراسری خواسته است",
    "CATALOG_QUALIFICATION_REQUIRED": "صلاحیت همین پیکربندی احراز نشده است",
    "ROUTE_COMPATIBLE": "مدل و محدودیت‌های ثبت‌شده با این مسیر سازگارند",
    "FORMULATION_REQUIRED": "ابتدا اطلاعات صورت‌بندی لازم است",
}
ROUTING_EVIDENCE_LABELS = {
    "objective_count": "تعداد هدف‌ها",
    "objective_senses": "جهت هدف‌ها",
    "variable_types": "انواع متغیر",
    "constraint_count": "تعداد قیود",
    "check_count": "تعداد کنترل‌ها",
    "nonaffine_expression_count": "شمار عبارت‌های غیرخطی",
    "parameter_names": "نام پارامترها",
    "objective_affine": "خطی بودن هدف",
    "constraints_affine": "خطی بودن قیود",
    "deterministic": "قطعیت مدل",
    "smooth": "همواری مدل",
    "checker_id": "بررسی‌کنندهٔ ثبت‌شده",
    "representation": "نوع نمایش مدل",
    "variable_type_counts": "شمار هر نوع متغیر",
    "variable_count": "تعداد متغیرها",
    "finite_bound_count": "شمار کران‌های متناهی",
    "distinct_finite_bound_count": "شمار کران‌های متناهی متمایز",
    "affine_objectives": "خطی بودن هدف‌ها",
    "affine_constraints": "خطی بودن قیود",
    "nonaffine_expressions": "عبارت‌های غیرخطی",
    "smoothness_established": "شاهد همواری",
    "smoothness_failures": "عبارت‌های با همواری احرازنشده",
    "bounded_catalog_compatible": "سازگاری ساختاری با Catalog",
    "parameter_count": "شمار پارامترها",
    "data_refs": "ارجاع داده‌ها",
    "checker_bound": "اتصال به بررسی‌کننده",
    "assignment_bound": "اتصال به قرارداد تخصیص",
    "requirement": "خواستهٔ ثبت‌شدهٔ کاربر",
}
OPTIMALITY_LABELS = {
    "solver_reported_optimal": "حل‌گر وضعیت بهینه گزارش کرده است",
    "local_solution": "جواب محلی گزارش شده است",
    "no_global_guarantee": "تضمین بهینگی سراسری ثبت نشده است",
    "not_proven": "اثبات بهینگی سراسری ثبت نشده است",
    "unknown": "بهینگی نامعلوم است",
}


def _structured_value(value):
    return _literal(dumps(value, ensure_ascii=False, sort_keys=True)) if isinstance(value, (dict, list)) else _literal(value)


def _codes(codes):
    return "، ".join(f"{_text(ROUTING_REASONS.get(code, code))} ({_literal(code)})"
                     if code in ROUTING_REASONS else _literal(code) for code in codes) or "—"


def _routing_option(card):
    if not card:
        return "—"
    text = _literal(card.get("solver_id"))
    if card.get("version") is not None:
        text += " · نسخهٔ " + _literal(card["version"])
    for key, label in (("implementation_id", "پیاده‌سازی"), ("config_id", "پیکربندی"),
                       ("catalog_hash", "هش کاتالوگ")):
        if card.get(key):
            text += f"<br>{label} · " + _literal(card[key])
    return text


def _routing_outcome(outcome):
    status = STATUS_LABELS.get(outcome.get("status"), outcome.get("status"))
    actual = outcome.get("actual") or {}
    fields = [("وضعیت اجرا", _text(status))]
    if actual:
        fields.extend([
            ("روش و نسخهٔ اجراشده", _routing_option({**actual, "version": actual.get("solver_version")})),
            ("پارامترهای واقعی", _structured_value(actual.get("parameters"))),
            ("وضعیت حل‌گر", _literal(actual.get("backend_status"))),
            ("ادعای حل‌گر دربارهٔ بهینگی",
             _text(OPTIMALITY_LABELS.get(actual.get("optimality_status"), actual.get("optimality_status")))),
            ("علت توقف", _literal(actual.get("termination_reason"))),
        ])
    if actual.get("library"):
        fields.append(("کتابخانهٔ ثبت‌شده", _literal(actual["library"])))
    if actual.get("generated_method_metadata_recorded"):
        fields.append(("فرادادهٔ برنامهٔ تولیدشده", "در رکورد اجرای پیوندخورده ثبت شده است"))
    if actual.get("solver_tolerances"):
        fields.append(("تلرانس‌های حل‌گر", _structured_value(actual["solver_tolerances"])))
    if actual.get("mip_gap") is not None:
        fields.append(("فاصلهٔ MIP", _literal(actual["mip_gap"])))
    if actual.get("objective_bound") is not None:
        fields.append(("کران هدف گزارش‌شده", _literal(actual["objective_bound"])))
    if outcome.get("error_code"):
        fields.append(("علت خطا", _codes([outcome["error_code"]])))
    if outcome.get("run_ref"):
        fields.append(("ارجاع اجرا", _literal(outcome["run_ref"])))
    if outcome.get("candidate_refs"):
        fields.append(("ارجاع جواب‌ها", _structured_value(outcome["candidate_refs"])))
    if outcome.get("verification_ref"):
        fields.extend([
            ("ارجاع بررسی", _literal(outcome["verification_ref"])),
            ("وضعیت بررسی", _literal(outcome.get("verification_status"))),
        ])
    if outcome.get("checks"):
        fields.append(("کنترل مستقل هر جواب", _table(
            ("جواب", "نتیجهٔ بررسی", "سطح بررسی", "مقدار هدف بازحساب‌شده"),
            ((_literal(row["candidate_ref"]), _literal(row.get("validation_status", row.get("status"))),
              _literal(row.get("verification_level")), _structured_value(row.get("objective_values")))
             for row in outcome["checks"]))))
    usage = outcome.get("usage") or {}
    fields.extend([
        ("مصرف ارزیابی تابع هدف", "نامعلوم" if usage.get("objective_evaluations") is None
         and usage.get("evaluation_accounting") in ("unmetered", "partial") else _literal(usage.get("objective_evaluations"))),
        ("شیوهٔ شمارش", _literal(usage.get("evaluation_accounting"))),
        ("زمان محاسبه (ثانیه)", _literal(usage.get("compute_seconds"))),
    ])
    title = "بررسی ثبت‌شده" if outcome.get("phase") == "verification" else "نتیجهٔ اعزام"
    return f"<h4>{title}</h4>" + _table(("ویژگی", "مقدار"), ((_text(key), value) for key, value in fields))


def render_routing_decision(facts):
    """Render only persisted pre-solve decisions and their separately linked outcomes."""
    routing = facts.get("routing_decision") or {}
    decisions = routing.get("decisions") or []
    if not decisions:
        return ""
    content = ""
    for index, row in enumerate(decisions, 1):
        family = ROUTING_FAMILIES.get(row["family"], row["family"])
        decision = ROUTING_DECISIONS.get(row["decision"], row["decision"])
        content += f"<h3>{index} · {_text(decision)} · {_text(family)}</h3>"
        content += _table(("ویژگی پیش از حل", "مقدار"), (
            ("نسخه و هش مدل", _literal(row.get("problem_revision")) + " · " + _literal(row.get("problem_sha256"))),
            ("نسخهٔ سیاست", _literal(row.get("policy_version"))),
            ("اثر انگشت محیط", _literal(row.get("environment_fingerprint"))),
            ("سقف سخت ارزیابی تابع", "دارد" if row.get("hard_fe") else "ندارد"),
            ("بودجهٔ باقی‌مانده", _structured_value(row.get("remaining_budget"))),
            ("روش پیشنهادی", _routing_option(row.get("recommended"))),
            ("انتخاب عامل", _routing_option(row.get("proposed"))),
            ("دلیل ثبت‌شده", _codes(row.get("reason_codes") or [])),
        ))
        if row.get("question_fa"):
            content += f"<p>{_text(row['question_fa'])}</p>"
        evidence = row.get("evidence") or {}
        if isinstance(evidence, dict) and evidence:
            content += "<h4>شاهد تشخیص خانواده</h4>" + _table(
                ("ویژگی ساختاری", "شاهد ثبت‌شده"),
                ((_text(ROUTING_EVIDENCE_LABELS.get(key, key)), _structured_value(value))
                 for key, value in evidence.items()))
        elif evidence:
            content += f"<p>شاهد تشخیص · {_structured_value(evidence)}</p>"
        if row.get("input_bindings"):
            content += _table(("دادهٔ وابسته", "هش snapshot"),
                              ((_literal(file.get("filename")), _literal(file.get("snapshot_sha256")))
                               for file in row["input_bindings"]))
        for key, label in (("eligible", "گزینه‌های مجاز"), ("excluded", "گزینه‌های کنارگذاشته‌شده")):
            options = row.get(key) or []
            content += f"<details><summary>{label} ({len(options)})</summary>"
            if options:
                content += _table(("روش و نسخه", "شیوهٔ شمارش", "بررسی", "دلیل"),
                                  ((_routing_option(item), _literal(item.get("evaluation_accounting")),
                                    _structured_value(item.get("verification_support")),
                                    _codes(item.get("reason_codes") or [])) for item in options))
            else:
                content += "<p>موردی ثبت نشده است.</p>"
            content += "</details>"
        for outcome in routing.get("outcomes") or []:
            if (outcome.get("decision_ref") == row.get("ref")
                    and outcome.get("decision_sha256") == row.get("sha256")):
                content += _routing_outcome(outcome)
    return _section("انتخاب مسیر حل", content)



SELECTOR_STATUSES = {
    "OFF": "خاموش",
    "ABSTAINED": "خودداری از پیشنهاد",
    "OBSERVED": "پیشنهاد ثبت‌شده در حالت مشاهده",
    "SCORED": "دارای شاهد مقایسه‌ای",
    "NO_HISTORY": "بدون سابقه",
    "NOT_COMPARABLE": "فاقد سابقهٔ قابل قیاس",
}
SELECTOR_REASONS = {
    "NO_AUTHORIZED_TRAINING_DATA": "دادهٔ آموزشی مجاز در دسترس نیست",
    "SELECTOR_EVIDENCE_INVALID": "تطابق شواهد مشاهده قابل تأیید نیست",
    "OBSERVATION_MODE_P5_ROUTE_PRESERVED": "حالت مشاهده؛ مسیر مجاز P5 حفظ شد",
    "PROFILE_MISSING": "پروفایل قابل استفاده در این کار موجود نیست",
    "PROFILE_STALE": "پروفایل به نسخهٔ فعلی مسئله تعلق ندارد",
    "MODEL_UNAVAILABLE": "نسخهٔ انتخاب‌گر قابل استفاده نیست",
    "SELECTOR_DISABLED": "انتخاب‌گر خاموش است",
    "P5_DISPATCH_REJECTED": "درخواست اعزام طبق P5 رد شده است",
    "EXPLICIT_METHOD_REQUEST": "روش مشخصی در درخواست ثبت شده است",
    "P5_CLARIFICATION_REQUIRED": "صورت‌بندی به توضیح تکمیلی نیاز دارد",
    "P5_EXACT_OPTIMALITY_REQUIRED": "تضمین بهینگی از مسیر سازگار P5 لازم است",
    "P5_PRIORITY_METHOD": "روش اولویت‌دار P5 برقرار است",
    "OUTSIDE_SELECTOR_SCOPE": "مسئله خارج از دامنهٔ فعلی انتخاب‌گر است",
    "BUDGET_NOT_COMPARABLE": "بودجهٔ همان تصمیم برای مقایسه احراز نشده است",
    "BUDGET_OR_SCOPE_NOT_COMPARABLE": "سابقهٔ متناظر با بودجه و شرایط تصمیم وجود ندارد",
    "DIMENSION_NOT_OBSERVED": "برای این بُعد سابقهٔ معتبر وجود ندارد",
    "ENVIRONMENT_NOT_COMPARABLE": "محیط تصمیم و شواهد آموزشی قابل قیاس نیستند",
    "INSUFFICIENT_ELIGIBLE_OPTIONS": "کمتر از دو گزینهٔ قابل مقایسه در فهرست مجاز وجود دارد",
    "INSUFFICIENT_INDEPENDENT_NEIGHBORS": "سه مسئلهٔ مستقل با سابقهٔ معتبر در دسترس نیستند",
    "INSUFFICIENT_COMMON_OPTIONS": "دو گزینهٔ مشترک قابل قیاس میان همسایه‌ها یافت نشد",
    "PROFILE_EVIDENCE_INVALID": "تطابق شواهد پروفایل احراز نشده است",
    "SELECTOR_SETTINGS_INVALID": "تنظیمات مشاهدهٔ انتخاب‌گر معتبر نیست",
    "SELECTOR_EVIDENCE_UNAVAILABLE": "شواهد یا نسخهٔ انتخاب‌گر در دسترس نیست",
}
SELECTOR_SCOPE_LABELS = {
    "dimension": "بُعد",
    "total_fe": "سقف کل FE",
    "profile_fe": "FE پروفایل موجود",
    "remaining_fe": "FE باقی‌مانده",
    "total_seconds": "سقف کل محاسبات (ثانیه)",
    "remaining_seconds": "زمان باقی‌مانده (ثانیه)",
    "evaluator_version": "نسخهٔ ارزیاب",
    "objective_sense": "جهت هدف",
    "environment_fingerprint": "اثر انگشت محیط",
}


def _selector_reason(code):
    if not code:
        return "—"
    text = SELECTOR_REASONS.get(code)
    return _text(text) + " · " + _literal(code) if text else _literal(code)


def _selector_scores(rows):
    if not rows:
        return "<p>امتیاز قابل استناد ثبت نشده است.</p>"
    return _table(("روش و پیکربندی", "وضعیت سابقه", "میانگین پشیمانی نرمال‌شده", "شمار نمونه‌های پشتیبان"),
                  ((_routing_option(row),
                    _text(SELECTOR_STATUSES.get(row.get("status"), row.get("status"))),
                    _literal(row.get("score")) + (" · " + _literal(row["score_exact"])
                                                    if row.get("score_exact") is not None else ""),
                    _literal(row.get("support_count"))) for row in rows))


def _selector_outcome(outcome):
    actual = outcome.get("actual") or {}
    title = "بررسی مستقل پیوندخورده" if outcome.get("phase") == "verification" else "اجرای واقعی پیوندخورده"
    fields = [
        ("وضعیت", _text(STATUS_LABELS.get(outcome.get("status"), outcome.get("status")))),
        ("روش اجراشده", _routing_option({**actual, "version": actual.get("solver_version")}) if actual else "—"),
        ("هدف گزارش‌شده از اجرا", _structured_value(actual.get("reported_objective_values"))),
        ("ارجاع اجرای P5", _literal(outcome.get("run_ref"))),
        ("ارجاع شاهد نتیجهٔ P5", _literal(outcome.get("routing_outcome_ref"))),
        ("دلیل اختلاف پیشنهاد و اجرا", _selector_reason(outcome.get("difference_reason"))),
    ]
    if outcome.get("error_code"):
        fields.append(("علت خطا", _selector_reason(outcome["error_code"])))
    if outcome.get("verification_ref"):
        fields.extend([
            ("ارجاع بررسی", _literal(outcome["verification_ref"])),
            ("وضعیت بررسی", _literal(outcome.get("verification_status"))),
        ])
    if outcome.get("checks"):
        fields.append(("نتیجهٔ بازحساب‌شده", _table(
            ("نامزد", "وضعیت", "سطح بررسی", "مقدار هدف"),
            ((_literal(row.get("candidate_ref")), _literal(row.get("validation_status", row.get("status"))),
              _literal(row.get("verification_level")), _structured_value(row.get("objective_values")))
             for row in outcome["checks"]))))
    return f"<h4>{title}</h4>" + _table(("ویژگی", "مقدار"), ((_text(key), value) for key, value in fields))


def _experience_table(view):
    def name(card):
        if not card:
            return "—"
        identity = card.get("config_id")
        return _literal(card.get("solver_id")) + ("<br>" + _literal(identity[:12]) if identity else "")

    rows = []
    for item in view["rows"]:
        before, outcome = item.get("before") or {}, item.get("outcome") or {}
        if before.get("stage") == "discovery":
            continue
        checks = outcome.get("checks") or []
        verified = "<br>".join(_literal(c.get("status")) + " " + _structured_value(c.get("objective_values"))
                               for c in checks) or "—"
        rows.append((name(before.get("recommendation")), name(outcome.get("actual")),
                     _selector_reason(before.get("reason_code")), verified,
                     _literal(outcome.get("status")), "<br>".join(_literal(code) for code in item["exclusions"]) or "—"))
    if not rows:
        return ""
    return ("<h3>خلاصهٔ تصمیم‌های همین کار</h3>"
            "<p>در حالت مشاهده، پیشنهاد انتخاب‌گر روی حل اثر نمی‌گذارد. برای هر روش، ابتدای شناسهٔ پیکربندی نمایش داده می‌شود.</p>"
            + _table(("پیشنهاد انتخاب‌گر", "روش اجراشده", "علت خودداری", "بررسی مستقل و مقدار هدف",
                      "وضعیت اجرا", "دلیل کنارگذاری از تحلیل"), rows))


def render_selector_decision(facts):
    """Use one view of saved evidence in the UI and standalone HTML export."""
    if (facts.get("selector_status") or {}).get("mode") == "off":
        return _section("انتخاب‌گر مبتنی بر شواهد", _selector_reason("SELECTOR_DISABLED"))
    record = facts.get("selector_decision") or {}
    if not (decisions := record.get("decisions")):
        return ""
    content = _experience_table(facts["selector_experience"]) if facts.get("selector_experience") else ""
    for index, row in enumerate(decisions, 1):
        status = SELECTOR_STATUSES.get(row.get("status"), row.get("status"))
        content += f"<h3>{index} · {_text(status)}</h3>"
        if row.get("mode") == "observe":
            content += ("<p>در حالت مشاهده، پیشنهاد تنها ثبت شد و مسیر اجرای P5 حفظ شد.</p>"
                        if row.get("status") == "OBSERVED" else "<p>مسیر اجرای معتبر P5 حفظ شد.</p>")
        if row.get("model_data_kind") == "synthetic_contract":
            content += "<p>شاهد مصنوعی برای آزمون قرارداد انتخاب‌گر ثبت شده است.</p>"
        fields = [
            ("حالت فعالیت", _literal(row.get("mode"))),
            ("علت وضعیت", _selector_reason(row.get("reason_code"))),
            ("ارجاع و هش تصمیم P5", _literal(row.get("routing_decision_ref")) + " · " + _literal(row.get("routing_decision_sha256"))),
            ("نسخه و هش سیاست انتخاب‌گر", _literal(row.get("policy_version")) + " · " + _literal(row.get("policy_sha256"))),
            ("نسخه و هش مدل آموزش", _literal(row.get("model_version")) + " · " + _literal(row.get("model_manifest_sha256"))),
            ("هش مجموعهٔ آموزش", _literal(row.get("training_sha256"))),
            ("منشأ مدل", _literal(row.get("model_data_kind"))),
            ("هویت پروفایل", _literal(row.get("profile_ref")) + " · " + _literal(row.get("profile_sha256"))),
            ("وضعیت و علت پروفایل", _literal(row.get("profile_status")) + " · " + _selector_reason(row.get("profile_reason"))),
            ("روش پیشنهادی شواهد", _routing_option(row.get("recommendation"))),
            ("انتخاب مسیر P5", _routing_option(row.get("p5_proposed"))),
            ("زمان استنتاج (ثانیه)", _literal(row.get("inference_seconds"))),
            ("زمان کل وارسی و مشاهده (ثانیه)", _literal(row.get("observation_seconds"))),
            ("ارزیابی تازهٔ تابع برای انتخاب‌گر", _literal(row.get("objective_evaluations"))),
        ]
        content += _table(("ویژگی پیش از حل", "مقدار"), ((_text(key), value) for key, value in fields))
        if scope := row.get("scope"):
            content += "<details><summary>دامنهٔ مقایسه</summary>" + _table(
                ("ویژگی", "مقدار"),
                ((_text(SELECTOR_SCOPE_LABELS.get(key, key)), _literal(value)) for key, value in scope.items())) + "</details>"
        content += "<h4>سابقهٔ گزینه‌های مجاز Catalog</h4>" + _selector_scores(row.get("options"))
        if ranking := row.get("ranking"):
            content += "<h4>ترتیب پیشنهاد</h4>" + _selector_scores(ranking)
        if len(ties := row.get("ties") or []) > 1:
            content += "<h4>گزینه‌های هم‌امتیاز ثبت‌شده</h4>" + _selector_scores(ties)
        if neighbors := row.get("neighbors"):
            content += "<h4>همسایه‌ها و شواهد</h4>" + _table(
                ("شناسهٔ مسئله", "مجذور فاصلهٔ استانداردشده", "ارجاع سطرهای مجاز"),
                ((_literal(item.get("instance_id")), _literal(item.get("distance_squared")),
                  _structured_value(item.get("source_refs"))) for item in neighbors))
            content += "<p>فاصله‌ها نشان‌دهندهٔ فاصله در فضای ویژگی‌اند. امتیاز کمتر پشیمانی نرمال‌شدهٔ کمتری را نشان می‌دهد.</p>"
        for result in record.get("outcomes") or []:
            if result.get("decision_ref") == row.get("ref") and result.get("decision_sha256") == row.get("sha256"):
                content += _selector_outcome(result)
    return _section("انتخاب‌گر مبتنی بر شواهد", content)


ADAPTIVE_PHASE_LABELS = {
    "direct": "اجرای مستقیم", "comparison": "مقایسهٔ کوتاه", "main": "اجرای اصلی",
    "refinement": "پالایش", "verification": "بررسی مستقل", "preflight": "پیش‌آزمون",
    "profile": "نمونه‌گیری", "other": "سایر ابزارها", "profile_problem": "تحلیل ویژگی‌های مسئله",
    "verify_solution": "بررسی مستقل",
}
ADAPTIVE_RESULT_LABELS = {
    "REFINEMENT_NOT_ATTEMPTED": "پالایش اجرا نشده است.",
    "REFINEMENT_UNVERIFIED": "جواب پالایش بررسی مستقل موفق ندارد.",
    "ORIGINAL_UNVERIFIED": "برای نقطهٔ قبلی بررسی موفق ثبت نشده است.",
    "REFINEMENT_IMPROVED": "مقدار هدف بازحساب‌شده پس از پالایش بهبود یافته است.",
    "PREVIOUS_NOT_WORSE": "نقطهٔ قبلی با بررسی معتبر حفظ شد.",
}


def _adaptive_phase(phase):
    return _text(ADAPTIVE_PHASE_LABELS.get(phase, phase))


def _adaptive_link(row):
    fields = [("مرحله", _adaptive_phase(row.get("phase"))),
              ("روش تولیدکنندهٔ جواب", _routing_option(row)),
              ("بذر", _literal(row.get("seed"))),
              ("مقدار هدف بازحساب‌شده", _literal(row.get("objective_value"))),
              ("مقادیر جواب", _structured_value(row.get("values"))),
              ("ارجاع برنامه", _literal(row.get("plan_ref")) + " · " + _literal(row.get("plan_sha256"))),
              ("ارجاع اجرا", _literal(row.get("run_ref")) + " · " + _literal(row.get("run_sha256"))),
              ("ارجاع نامزد", _literal(row.get("candidate_ref")) + " · " + _literal(row.get("candidate_sha256"))),
              ("ارجاع بررسی", _literal(row.get("verification_ref")) + " · " + _literal(row.get("verification_sha256")))]
    if row.get("base_config_id") or row.get("effective_config_id"):
        fields.extend([("تنظیم پایه", _literal(row.get("base_config_id"))),
                       ("تنظیم مؤثر", _literal(row.get("effective_config_id")))])
    return _table(("ویژگی", "شاهد ثبت‌شده"), ((_text(key), value) for key, value in fields))


def _progress_section(facts):
    from .progress_replay import saved_observation

    row = saved_observation(facts)
    if row is None:
        return "<p>پیوند تصمیم فرضی با سوابق معتبر نیست. پیشنهادی نمایش داده نمی‌شود.</p>"
    action = {"switch": "بررسی تغییر روش", "continue": "حفظ روش فعلی",
              "refine": "بررسی پالایش محلی", "stop": "توقف بررسی و خودداری از پیشنهاد"}[row["action"]]
    reason = {
        "P11_PROGRESS_SUFFICIENT": "بهبود به آستانه رسیده یا از آن بیشتر است.",
        "P11_SLOW_DISTINCT_METHOD": "بهبود کمتر از آستانه است و یک روش متفاوت واجد شرایط است.",
        "P11_SLOW_VERIFIED_LOCAL": "بهبود کم است و نقطهٔ بررسی‌شده برای پالایش محلی در دسترس است.",
        "P11_NO_ALTERNATIVE": "روش جایگزین مجاز در دسترس نیست.",
        "P11_SWITCH_LIMIT": "سهم یک تغییر روش مصرف شده است.",
        "P7_REFINEMENT_SOURCE_INVALID": "نقطهٔ معتبر برای پالایش ثبت نشده است.",
        "P7_EXECUTION_STOPPED": "کار متوقف شده است.",
        "P7_BUDGET_EXHAUSTED": "بودجهٔ مرحله و ذخیرهٔ بررسی و پاسخ کافی نیست.",
        "P7_RESERVATION_CONFLICT": "تسویهٔ کار قطعی نیست.",
        "P7_CONFIG_REQUIRED": "صلاحیت پیکربندی تأیید نشد.",
        "P11_SETTLEMENT_MISMATCH": "تسویه با وضعیت یا مصرف ثبت‌شدهٔ مرحله تطبیق ندارد.",
        "P11_VERSION_MISMATCH": "نسخهٔ سیاست یا کتابخانه سازگار نیست.",
        "P11_SNAPSHOT_MISMATCH": "نسخهٔ کاتالوگ یا محیط سازگار نیست.",
    }.get(row["reason_code"], "شواهد لازم برای تصمیم در دسترس نیست.")
    body = ("<h3>تصمیم فرضی دربارهٔ پیشرفت</h3>"
            "<p>بازپخش مصنوعی است. این پیشنهاد اجرا نشده و برای آن هزینه یا نتیجه‌ای ثبت نشده است.</p>"
            f"<p><strong>{_text(action)}</strong> · {_text(reason)} {_literal(row['reason_code'])}</p>")
    if row["window"]:
        body += _table(("تعداد ارزیابی تابع", "بهترین مقدار شدنی تا این مرحله"),
                       ((_literal(point["fe"]), _literal(point["best_feasible"])) for point in row["window"]))
        body += (f'<p>بهبود نسبی {_literal(row["relative_improvement"])}'
                 f' · آستانهٔ آزمایشی {_literal(row["threshold"])}</p>')
    if row["target"]:
        start = ("شروع از نقطهٔ قبلی با بررسی مستقل" if row["start_kind"] == "verified_point"
                 else "شروع تازه با بذر ثبت‌شده، بدون ادامهٔ پردازهٔ قبلی")
        body += _table(("روش پیشنهادی", "نوع شروع فرضی", "بذر فرضی"),
                       [(_routing_option(row["target"]), _text(start), _literal(row["seed"]))])
    return body


def render_adaptive_execution(facts):
    """Render the common saved P7 trace for the HTML export and Streamlit."""
    trace = facts.get("execution_trace")
    if not trace:
        return ""
    content = f'<p>سیاست اجرای کار · {_literal(trace.get("execution_policy"))}</p>'
    if counts := (facts.get("presentation") or {}).get("comparison_counts"):
        content += _table(("اجرای مقایسه‌ای", "روش متمایز", "پیکربندی متمایز"),
                          [tuple(_literal(counts[key]) for key in
                                 ("executions", "distinct_methods", "distinct_configurations"))])
    if trace.get("progress_observation"):
        content += _progress_section(facts)
        content += "<h3>مراحل و مصرف ثبت‌شدهٔ کار</h3>"
    for row in trace.get("plans", []):
        content += f'<h3>{_adaptive_phase(row.get("phase"))}</h3>'
        fields = [
            ("ارجاع برنامه و هش", _literal(row.get("ref")) + " · " + _literal(row.get("sha256"))),
            ("ارجاع تصمیم P5", _literal(row.get("routing_decision_ref")) + " · " + _literal(row.get("routing_decision_sha256"))),
            ("نسخهٔ صورت‌بندی", _literal(row.get("problem_revision")) + " · " + _literal(row.get("problem_sha256"))),
            ("روش و تنظیم", _routing_option(row.get("chosen"))),
            ("بذر", _literal(row.get("seed"))),
            ("سهم ارزیابی تابع", _literal(row.get("quota"))),
            ("سهم زمان (ثانیه)", _literal(row.get("seconds"))),
            ("علت تصمیم", _structured_value(row.get("reason_code", row.get("reason_codes")))),
        ]
        pair = row.get("comparison_pair")
        if row.get("phase") == "comparison" and isinstance(pair, dict):
            fields.append(("ترتیب در درخواست مشترک", _literal(pair.get("position"))))
            if pair.get("position") == 1:
                fields.append(("دلیل مقایسه از دید عامل", _text(pair.get("reason"))))
        if source := row.get("input_binding"):
            fields += [("نقطهٔ آغاز پالایش (x0)", _structured_value(source.get("x0"))),
                       ("ترتیب متغیرها", _structured_value(source.get("variable_order"))),
                       ("ارجاع نامزد و بررسی آغاز", _literal(source.get("source_candidate_ref"))
                        + " · " + _literal(source.get("source_verification_ref")))]
        content += _table(("ویژگی پیش از اعزام", "مقدار"), ((_text(key), value) for key, value in fields))
        if ledger := row.get("ledger"):
            content += ("<details><summary>دفتر مصرف و رزرو پیش از تصمیم</summary>"
                        + _table(("واحد یا پارامتر", "مقدار"), ((_literal(key), _structured_value(value))
                                 for key, value in ledger.items())) + "</details>")
        for outcome in trace.get("outcomes") or []:
            if outcome.get("plan_ref") != row.get("ref") or outcome.get("plan_sha256") != row.get("sha256"):
                continue
            actual = outcome.get("usage") or {}
            content += _table(("وضعیت مرحله", "FE ثبت‌شده", "شمارش FE", "زمان محاسبه (ثانیه)", "تسویه", "علت خاتمه"),
                              [(_text(STATUS_LABELS.get(outcome.get("status"), outcome.get("status"))),
                                _literal(actual.get("objective_evaluations")), _literal(actual.get("evaluation_accounting")),
                                _literal(actual.get("compute_seconds")), _text({True: "قطعی", False: "مبهم"}.get(outcome.get("settled"))),
                                _literal(outcome.get("termination_reason")))])
            if outcome.get("run_ref") or outcome.get("verification_ref"):
                content += ("<p>ارجاع اجرا و بررسی · " + _literal(outcome.get("run_ref"))
                            + " · " + _literal(outcome.get("verification_ref")) + "</p>")
            if outcome.get("base_config_id") or outcome.get("effective_config_id"):
                content += ("<p>تنظیم پایه و مؤثر · " + _literal(outcome.get("base_config_id"))
                            + " · " + _literal(outcome.get("effective_config_id")) + "</p>")
    standalone = [row for row in trace.get("outcomes") or [] if not row.get("plan_ref")]
    if standalone:
        content += "<h3>فراخوانی‌های بدون اعزام قطعی</h3>" + _table(
            ("وضعیت", "علت خاتمه", "ارجاع فراخوانی", "تسویه"),
            ((_text(STATUS_LABELS.get(row.get("status"), row.get("status"))), _literal(row.get("termination_reason")),
              _literal(row.get("invocation_id")), _text({True: "قطعی", False: "مبهم"}.get(row.get("settled"))))
             for row in standalone))
    if rejected := trace.get("rejections"):
        content += "<h3>اعزام‌های ردشده</h3>" + _table(
            ("مرحله", "علت", "ارجاع"),
            ((_adaptive_phase(row.get("phase")), _literal(row.get("reason_code", row.get("code"))), _literal(row.get("ref")))
             for row in rejected))
    if book := trace.get("ledger"):
        content += "<h3>دفتر مصرف کار</h3>" + _table(
            ("ارزیابی معلوم", "کل ارزیابی قطعی", "ارزیابی رزرو", "شارژ نامعلوم FE", "پوشش شمارش"),
            [tuple(_literal(book.get(key)) for key in ("known_fe", "total_fe", "reserved_fe",
                                                       "unknown_fe_charged", "coverage"))])
        content += _table(("مرحله", "ارزیابی معلوم", "زمان محاسبه (ثانیه)", "تعداد فراخوانی"),
                          ((_adaptive_phase(phase), _literal(row.get("known_fe")), _literal(row.get("compute_seconds")),
                            _literal(row.get("invocations"))) for phase, row in (book.get("phases") or {}).items()))
        if samples := book.get("profile_breakdown"):
            content += _table(("پیش‌آزمون FE معلوم", "نمونه‌گیری FE معلوم"),
                              [(_literal(samples.get("preflight_known_fe")), _literal(samples.get("profile_sample_known_fe")))])
    if binding := facts.get("result_binding"):
        content += "<h3>پیوند بهترین جواب به بررسی</h3>"
        outcome = binding.get("refinement_decision")
        content += f'<p>{_text(ADAPTIVE_RESULT_LABELS.get(outcome, outcome))}</p>'
        if selected := binding.get("selected"):
            content += _adaptive_link(selected)
        else:
            content += f'<p>جواب عددی بررسی‌شده ثبت نشده است. {_literal(binding.get("reason_code"))}</p>'
        if previous := binding.get("previous"):
            content += "<h4>جواب معتبر پیش از پالایش</h4>" + _adaptive_link(previous)
        if refinement := binding.get("refinement"):
            content += "<h4>جواب بررسی‌شدهٔ پالایش</h4>" + _adaptive_link(refinement)
    return _section("اجرای تطبیقی در بودجهٔ ثابت", content)


def report_sections(workspace, events, facts, usage, narrative, origin, termination_reason):
    presentation = presentation_from_report(facts, usage, termination_reason)
    identity = facts.get("identity") or {}
    header = _table(("شناسهٔ کار", "نسخه", "SHA کد", "نوع اجرای مدل", "مدل", "نمایش مدل", "زمان ثبت"),
                    (tuple(_literal(identity.get(key)) for key in ("job_id", "package_version", "code_sha",
                           "execution_mode", "model", "representation", "created_at")),)) if identity else ""
    explanation = _section(NARRATIVE_LABELS[origin], f"<article>{narrative}</article>")
    return (explanation + header + _submission(workspace) + _formulation(workspace, facts) + _answer(facts, presentation)
            + render_configuration_analysis(configuration_analysis_view(facts))
            + render_method_evidence(facts)
            + render_routing_decision(facts)
            + render_selector_decision(facts)
            + render_adaptive_execution(facts)
            + _methods(facts, presentation) + _activities(events, facts) + _usage(presentation["usage"], termination_reason))


def render_method_evidence(facts):
    """The same escaped projection appears in the workspace and downloadable HTML."""
    trace = facts.get("method_evidence") or {}
    if not trace.get("claims"):
        return ""
    content = "<p>ادعای منبع، وضعیت نصب و نتیجهٔ اجرا جداگانه ثبت می‌شوند. تطبیق به‌تنهایی مجوز اجرا نیست.</p>"
    for row in trace["claims"]:
        claim, match = row["claim"], row["match"]
        content += "<h3>" + _literal(claim["class_path"]) + "</h3>"
        if row.get("conflicts") or row.get("conflicting_values"):
            content += "<p>ادعاهای متعارض ثبت شده‌اند. بررسی هر دو مرجع لازم است.</p>"
        if row.get("stale"):
            content += "<p>شاهد در زمان بازیابی قدیمی بوده است.</p>"
        content += _table(("منبع", "نسخهٔ اعلام‌شده", "نسخهٔ نصب", "نتیجهٔ تطبیق"),
                          [(_literal(row["source_id"]), _literal(claim.get("version_range")),
                            _literal(match["installed_version"]), _literal(match["reason"]))])
        if row.get("content_withheld"):
            content += "<p>بازنشر متن این منبع مجاز نیست.</p>"
        else:
            content += _table(("کاربرد اعلام‌شده", "نوع متغیر", "قیود"),
                              [tuple(_text(claim.get(key)) for key in ("application", "variables", "constraints"))])
        content += "<details><summary>منشأ و محل شاهد</summary>" + _table(
            ("نسخه", "شناسهٔ شاهد", "بازه و هش قطعه"),
            [(_literal(row["version_id"]), _literal(row["evidence_id"]),
              _literal(f'{row["start"]}..{row["end"]} / {row["passage_sha256"]}'))]) + "</details>"
    if decisions := trace.get("decisions"):
        content += _table(("روش و تنظیم", "تصمیم و علت", "اجرای ثبت‌شده", "نتیجهٔ مشاهده‌شده"),
                          ((_literal(d["implementation_id"]) + "<br>" + _literal(d["config_id"]),
                            _literal(d["disposition"]) + "<br>" + _literal(", ".join(d["reasons"])),
                            _literal(d["run_ref"]), _literal(d["observation"])) for d in decisions))
    else:
        content += "<p>تصمیم اجرایی مرتبط با این شواهد ثبت نشده است.</p>"
    return _section("شواهد روش‌ها", content)
