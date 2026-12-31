"""Read-only views of a single agent job and its recorded evidence."""
from datetime import datetime
from html import escape
from math import isfinite
import re

import streamlit as st

from p_mc_optimizer.reporting.landscape import configuration_analysis_view, render_configuration_analysis

from p_mc_optimizer.agent.report_sections import (
    NARRATIVE_LABELS, render_adaptive_execution, render_assignment_check, render_routing_decision,
    render_method_evidence, render_selector_decision,
)
from p_mc_optimizer.agent.feedback import response_outcome
from p_mc_optimizer.agent.workspace_read import (
    EVALUATION_LABELS, METHOD_ORIGINS, SOLVE_PROVENANCE_LABELS, USAGE_LABELS, display_usage, presentation_from_report,
    registered_method_metadata, report_view,
)


JOB_STATUS = {
    "queued": ("schedule", "در صف"),
    "running": ("pending", "در حال اجرا"),
    "waiting_user": ("chat", "منتظر پاسخ شما"),
    "waiting_review": ("rate_review", "در انتظار بازبینی"),
    "completed": ("check_circle", "پایان اجرا"),
    "failed": ("error", "اجرا با خطا پایان یافت"),
    "cancelled": ("cancel", "لغوشده"),
    "interrupted": ("pause_circle", "اجرا متوقف شده است"),
}
TOOL_STATUS = {
    "succeeded": ("check_circle", "موفق"),
    "reserved": ("pending", "در حال اجرا"),
    "partial": ("info", "خروجی ناقص"),
    "rejected": ("warning", "درخواست رد شد"),
    "failed": ("warning", "ابزار با خطا پایان یافت"),
    "timed_out": ("schedule", "مهلت ابزار تمام شد"),
    "cancelled": ("cancel", "لغوشده"),
    "outcome_unknown": ("help", "نتیجه نامعلوم"),
}
TOOL_LABEL = {
    "list_capabilities": ("آمادگی ابزارها بررسی شد", "بررسی آمادگی ابزارها"),
    "read_data": ("فایل خوانده شد", "خواندن فایل"),
    "read_source": ("متن منبع خوانده شد", "خواندن متن منبع"),
    "search_sources": ("منابع بررسی شدند", "بررسی منابع"),
    "register_problem": ("ثبت صورت‌بندی بررسی شد", "ثبت صورت‌بندی"),
    "profile_problem": ("نمونه‌های مسئله تحلیل شدند", "تحلیل نمونه‌های مسئله"),
    "run_solver": ("حل‌گر اجرا شد", "اجرای حل‌گر"),
    "run_python": ("Python اجرا شد", "اجرای Python"),
    "verify_solution": ("بررسی مستقل انجام شد", "بررسی مستقل جواب"),
}
EVENT_LABEL = {
    "queued": ("check_circle", "درخواست دریافت شد"),
    "running": ("pending", "اجرا آغاز شد"),
    "model_reserved": ("schedule", "بودجهٔ درخواست مدل رزرو شد"),
    "model_sending": ("send", "درخواست مدل به رابط اجرا واگذار شد"),
    "model_response_received": ("check_circle", "پاسخ مدل دریافت شد"),
    "problem_saved": ("check_circle", "صورت‌بندی ثبت شد"),
    "problem_registered": ("check_circle", "ارجاع صورت‌بندی آماده شد"),
    "problem_referenced": ("link", "صورت‌بندی موجود استفاده شد"),
    "waiting_user": ("chat", "برنامه منتظر پاسخ شماست"),
    "user_answered": ("reply", "پاسخ کاربر ثبت شد"),
    "formulation_review_requested": ("rate_review", "صورت‌بندی برای بازبینی آماده شد"),
    "formulation_review_approved": ("check_circle", "صورت‌بندی به تأیید کاربر رسید"),
    "formulation_revision_requested": ("edit_note", "کاربر درخواست اصلاح داد"),
    "contract_feedback": ("warning", "خطا برای اصلاح به عامل برگشت"),
    "provider_error": ("warning", "ارتباط با مدل خطا داد"),
    "cancellation_requested": ("cancel", "درخواست لغو ثبت شد"),
    "resumed": ("play_circle", "اجرا ادامه یافت"),
}
TERMINATION = {
    "final_answer": "پاسخ نهایی ثبت شد",
    "budget_exhausted": "بودجهٔ اجرا پایان یافت",
    "user_cancelled": "کاربر اجرا را لغو کرد",
    "runtime_shutdown": "سرویس محلی متوقف شد",
    "tool_outcome_unknown": "نتیجهٔ ابزاری پس از وقفه قطعی نیست",
    "contract_error": "خروجی معتبر برای ادامه ثبت نشد",
    "provider_error": "اجرای مدل با خطا متوقف شد",
}
ORIGIN = {
    "registered_problem": "صورت‌بندی ثبت‌شده پیش از محاسبه",
    "post_python": "صورت‌بندی ثبت‌شده پس از اجرای Python",
    "review_proposal": "صورت‌بندی پیشنهادی برای بازبینی پیش از حل",
    "tool_input": "صورت‌بندی از ورودی ابزار",
}
VERIFICATION = {
    "verified_feasible": "بررسی مستقل موفق",
    "invalid_candidate": "نامعتبر در بررسی مستقل",
    "verification_unavailable": "بررسی مستقل در دسترس نبود",
    "custom_unverified": "جواب سفارشی بدون بررسی مستقل",
}
OPTIMALITY = {"solver_reported_optimal": "حل‌گر وضعیت بهینه گزارش کرد",
              "not_proven": "اثبات بهینگی سراسری ثبت نشده است",
              "unknown": "بهینگی سراسری نامشخص است"}
VARIABLE_KIND = {"real": "حقیقی", "integer": "صحیح", "binary": "دودویی"}
RELATION = {"le": "≤", "eq": "=", "ge": "≥"}
ASCII_RUN = re.compile(r"([ -~]+)")


def number(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return "—"
    if isinstance(value, float) and not isfinite(value):
        return "—"
    if isinstance(value, float) and value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return str(value)


def timestamp(value, *, short=False):
    if not isinstance(value, str):
        return None
    try:
        recorded = datetime.fromisoformat(value)
    except ValueError:
        return None
    if recorded.tzinfo is None:
        return None
    return recorded.astimezone().strftime("%H:%M:%S" if short else "%Y-%m-%d · %H:%M:%S")


def technical(value):
    return f'<bdi dir="ltr" class="agent-technical">{escape(str(value))}</bdi>'


def label_value(label, value):
    st.html(f'<div class="agent-labeled-value"><span>{escape(label)}</span>{technical(value)}</div>')


def text_block(text):
    def render_line(line):
        if line.isascii():
            return f'<div dir="ltr">{escape(line) or "&nbsp;"}</div>'
        parts = (technical(part) if part.strip() and part.isascii() else escape(part)
                 for part in ASCII_RUN.split(line))
        return '<div dir="rtl">' + "".join(parts) + "</div>"

    paragraphs = (
        render_line(line) for line in text.split("\n")
    )
    st.html('<div class="agent-submitted-text">' + "".join(paragraphs) + "</div>")


def _table(rows):
    if not rows:
        return
    # Preserve virtualization for long records. Small read-only tables stay in
    # the document flow so canvas sizing cannot obscure nearby text in RTL.
    if len(rows) > 100:
        st.dataframe(rows, hide_index=True, width="stretch", on_select="ignore")
        return
    headers = tuple(rows[0])
    head = "".join(f'<th scope="col"><bdi>{escape(name)}</bdi></th>' for name in headers)
    body = []
    for row in rows:
        cells = "".join(f'<td><bdi>{escape(str(row[name]))}</bdi></td>' for name in headers)
        body.append(f"<tr>{cells}</tr>")
    st.html('<div class="agent-record-table-scroll">'
            f'<table class="agent-record-table"><thead><tr>{head}</tr></thead>'
            f'<tbody>{"".join(body)}</tbody></table></div>')


def _report_text(markdown):
    from p_mc_optimizer.agent.report import render_answer_markdown

    # Streamlit's HTML sanitizer removes native MathML. Keep its escaped source visible.
    st.html(render_answer_markdown(markdown, native_math=False))


def submitted_view(submitted):
    with st.container(border=True, key="agent-original", gap="xsmall"):
        st.subheader("ورودی اصلی شما")
        if isinstance(submitted.get("text"), str) and submitted["text"]:
            text_block(submitted["text"])
        else:
            st.info("متن اولیه در سوابق این اجرا در دسترس نیست.")
        files = submitted.get("files", [])
        if files:
            st.markdown("**فایل‌های ثبت‌شده**")
            for file in files:
                st.html(f'{technical(file["alias"])} <bdi>{escape(file["filename"])}</bdi>')
            with st.expander("شناسه و هش فایل‌ها"):
                st.json(files, expanded=False)


def formulation_view(revision, *, active, submitted, review):
    with st.container(border=True, key="agent-formulation", gap="xsmall"):
        st.subheader("صورت‌بندی ریاضی")
        if revision is None:
            st.info("صورت‌بندی این مسئله هنوز ثبت نشده است.")
            return
        model = revision.get("problem") or {}
        meta = f'نسخهٔ {revision["revision"]}' + (" · فعال" if active else "")
        written = timestamp(revision.get("registered_at"))
        suffix = f" · {technical(written)}" if written is not None else ""
        st.html(f'<small class="agent-recorded-meta">{escape(meta)}{suffix}</small>')
        if origin := ORIGIN.get(revision.get("origin")):
            st.caption(origin)
        if model.get("title"):
            st.text(model["title"])
        approved = any(item.get("decision") == "approve" and item.get("problem_ref") == revision["ref"]
                       and item.get("problem_sha256") == revision.get("sha256")
                       for item in review.get("history", []))
        if approved and revision.get("origin") != "post_python":
            st.badge("تأیید کاربر", icon=":material/check_circle:", color="green")
        if model.get("schema_version") == "agent.executable_problem/1":
            _report_text(model["statement_markdown"])
            _table([{"هدف": row["name"], "عنوان": row["label_fa"],
                     "جهت": {"minimize": "کمینه‌سازی", "maximize": "بیشینه‌سازی"}[row["sense"]],
                     "واحد": row.get("unit") or "—"} for row in model["objectives"]])
            if model["checks"]:
                _table([{"کنترل": row["name"], "شرح": row["description_fa"],
                         "نوع": RELATION.get(row.get("relation"), "شرط منطقی")} for row in model["checks"]])
            with st.expander("ساختار جواب و ارزیاب تولیدشده"):
                st.json(model["solution_schema"], expanded=False)
                st.code(model["evaluator"]["code"], language="python")
            if bindings := revision.get("source_bindings"):
                with st.expander("منشأ منابع صورت‌بندی"):
                    st.json(bindings, expanded=False)
        else:
            for objective in model.get("objectives", []):
                direction = {"minimize": "کمینه‌سازی", "maximize": "بیشینه‌سازی"}.get(objective["sense"], objective["sense"])
                st.html(f'<strong>هدف · {direction}</strong> {technical(objective["name"])}')
                st.html(f'<pre class="agent-formula" dir="ltr" tabindex="0">{escape(objective["expression"])}</pre>')
            variables = model.get("variables", [])
            st.markdown(f"**متغیرها ({len(variables)})**")
            if variables:
                _table([{"متغیر": row["name"], "نوع": VARIABLE_KIND.get(row["type"], row["type"]),
                         "کران پایین": number(row["lower"]) if row.get("lower") is not None else "بدون کران",
                         "کران بالا": number(row["upper"]) if row.get("upper") is not None else "بدون کران"}
                        for row in variables])
            constraints = model.get("constraints", [])
            if constraints:
                st.markdown("**قیود**")
                _table([{"قید": item["name"],
                         "عبارت": f'\u2066{item["lhs"]} {RELATION.get(item["relation"], item["relation"])} {item["rhs"]}\u2069'}
                        for item in constraints])
            else:
                st.caption("قیدی در مدل ثبت نشده است.")
        if parameters := model.get("parameters"):
            st.markdown("**پارامترها**")
            for name, value in parameters.items():
                label_value(name, str(value))
        if data_refs := model.get("data_refs"):
            st.markdown("**داده‌های وابسته**")
            files = {item["artifact_ref"]: item for item in submitted.get("files", [])}
            for ref in data_refs:
                file = files.get(ref)
                st.html(f'{technical(file["alias"])} <bdi>{escape(file["filename"])}</bdi>' if file else technical(ref))
        if assumptions := model.get("assumptions"):
            st.markdown("**فرض‌های ثبت‌شده**")
            st.html("<ul>" + "".join(f"<li>{escape(text)}</li>" for text in assumptions) + "</ul>")
        with st.expander("جزئیات فنی صورت‌بندی"):
            st.json(revision, expanded=False)


def explanation_view(report):
    st.subheader(NARRATIVE_LABELS[report["narrative_origin"]])
    _report_text(report["answer_markdown"])


def _verification_view(check):
    objectives = check.get("objectives") or []
    if objectives:
        _table([{"هدف": row["name"], "بازمحاسبه": number(row.get("value")),
                 "وضعیت": "پذیرفته" if row.get("passed") else "رد شده"} for row in objectives])
    domains = check.get("domains") or []
    if domains:
        st.markdown("**کران‌ها و نوع متغیرها**")
        _table([{"متغیر": row["variable"], "آزمون": "نوع متغیر" if row["kind"] == "integrality"
                 else "کران بالا" if row.get("relation") == "le" else "کران پایین",
                 "مقدار": number(row.get("value", row.get("lhs"))),
                 "مرجع": number(row.get("nearest_integer", row.get("rhs"))),
                 "وضعیت": "پذیرفته" if row.get("passed") else "رد شده"} for row in domains])
    if constraints := check.get("constraints"):
        st.markdown("**کنترل قیود**")
        _table([{"قید": row["name"], "سمت چپ": number(row.get("lhs")), "سمت راست": number(row.get("rhs")),
                 "نقض": number(row.get("violation")), "وضعیت": "پذیرفته" if row.get("passed") else "رد شده"}
                for row in constraints])


def _method_view(facts, report, presentation):
    runs = [row for row in facts.get("records", []) if row["kind"] == "run"
            and row.get("problem_ref") == facts.get("problem_ref")]
    st.subheader("چرا این روش؟")
    method_names = sorted({row["solver_id"] for row in runs if row.get("solver_id")})
    methods = presentation["methods"]
    has_generated = any(row["execution_path"] == "python.generated" for row in methods)
    if methods and (presentation["representation"] == "agent.executable_problem/1" or has_generated):
        _table([{"روش": row["name"] or "ثبت نشده", "کتابخانه": row["library"] or "ثبت نشده",
                 "منشأ نام و کتابخانه": METHOD_ORIGINS.get(row["method_origin"], "ثبت نشده"),
                 "وضعیت": TOOL_STATUS.get(row["status"], ("", "—"))[1],
                 "هدف گزارش‌شده": str(row["objective_values"] or "—"),
                 "زمان محاسبه": number(row["compute_seconds"])} for row in methods])
    elif len(method_names) == 1:
        st.html(f'روش ثبت‌شده برای این صورت‌بندی {technical(method_names[0])}')
    elif len(method_names) > 1:
        _table([{"روش": row.get("solver_id") or "—", "وضعیت اجرا": TOOL_STATUS.get(row.get("status"), ("", "—"))[1],
                 "مقدار گزارش‌شده": "، ".join(number(value) for value in (row.get("reported_objective_values") or []))
                 or "—", "ارزیابی معلوم": number((row.get("usage") or {}).get("objective_evaluations"))}
                for row in runs])
    for row in methods:
        generated = row["execution_path"] == "python.generated"
        recorded_settings = registered_method_metadata(row)
        if not generated and not row["runtime_fingerprint"] and not recorded_settings:
            continue
        with st.expander(f'فرادادهٔ اجرا · {row["ref"]}'):
            label_value("مسیر اجرا", row["execution_path"])
            if row["backend"]:
                label_value("محیط اجرا", row["backend"])
            for key, label in SOLVE_PROVENANCE_LABELS.items():
                if generated or row[key] is not None:
                    label_value(label, row[key] if row[key] is not None else "ثبت نشده")
            for label, value in recorded_settings.items():
                if isinstance(value, dict):
                    st.caption(label)
                    st.json(value, expanded=False)
                else:
                    label_value(label, value)
    for run in runs:
        if run.get("config_id") and run.get("catalog_hash"):
            with st.expander(f'پیکربندی ثبت‌شده · {run["ref"]}'):
                label_value("روش", run["solver_id"])
                label_value("شناسهٔ پیکربندی", run["config_id"])
                label_value("هش کاتالوگ", run["catalog_hash"])
                st.json(run.get("parameters") or {}, expanded=False)
    comparisons = facts.get("comparisons") or []
    if len(method_names) > 1 and not comparisons:
        st.caption("رکورد مقایسهٔ قابل رتبه‌بندی برای این روش‌ها ثبت نشده است.")
    for group in comparisons:
        if group.get("status") == "complete" and group.get("scores"):
            st.caption("مقایسهٔ ثبت‌شده با میانهٔ مقدار تابع هدف")
            _table([{"روش": name, "میانه": number(score),
                     "انتخاب": "منتخب" if name == group.get("winner") else "—"}
                    for name, score in group["scores"].items()])
        elif group.get("reason"):
            st.caption(group["reason"])
    sources = [row for row in facts.get("records", []) if row["kind"] == "source"]
    if sources:
        cited = set((report.get("final") or {}).get("source_refs", []))
        with st.expander("منابع ثبت‌شده"):
            for row in sources:
                st.text(row.get("title") or row["ref"])
                if row["ref"] in cited:
                    st.caption("ارجاع‌شده در پاسخ نهایی")
                if row.get("url"):
                    st.html(technical(row["url"]))


def usage_view(usage):
    st.subheader("مصرف و زمان این اجرا")
    usage = display_usage(usage)
    fields = {
        **USAGE_LABELS,
        "tool_invocations": "ابزارهای ثبت‌شده",
        "active_seconds": "زمان فعال عامل (ثانیه)",
        "compute_seconds": "زمان محاسبه (ثانیه)",
        "known_objective_evaluations": "ارزیابی‌های معلوم تابع هدف (همهٔ ابزارها)",
        "known_solver_objective_evaluations": "ارزیابی‌های معلوم تابع هدف (فقط حل‌گر)",
        **({"known_profile_objective_evaluations": "ارزیابی‌های معلوم نمونه‌گیری",
            "known_verification_objective_evaluations": "ارزیابی‌های معلوم بررسی مستقل"}
           if "known_profile_objective_evaluations" in usage else {}),
        **EVALUATION_LABELS,
    }
    coverage = usage.get("evaluation_coverage")
    rows = []
    for key, title in fields.items():
        if key == "total_objective_evaluations" and coverage == "partial":
            value = "نامعلوم"
        elif key.startswith("known_") and coverage == "not_applicable":
            value = "اندازه‌گیری نشده"
        else:
            value = number(usage.get(key))
        rows.append({"مصرف ثبت‌شده": title, "مقدار": value})
    _table(rows)
    if coverage == "partial":
        st.caption("پوشش شمارش تابع هدف جزئی است. فراخوانی مشاهده‌شدهٔ ارزیاب فقط برای همان مرحله ثبت می‌شود.")


def answer_view(report):
    report = report_view(report)
    facts = report["facts"]
    selected = facts.get("selected")
    presentation = presentation_from_report(facts, report["usage"], report["termination_reason"])
    with st.container(border=True, key="agent-explanation"):
        explanation_view(report)
    with st.container(border=True, key="agent-answer", gap="xsmall"):
        st.subheader("جواب و شواهد بررسی")
        if not selected or (selected.get("candidate") or {}).get("problem_ref") != facts.get("problem_ref"):
            st.info(presentation["validation_label_fa"])
        else:
            candidate, check, run = selected["candidate"], selected["check"], selected.get("run") or {}
            model = facts.get("problem") or {}
            labels = {row["name"]: row.get("label_fa") for row in model.get("problem", {}).get("variables", [])}
            solution = presentation.get("solution") or {}
            if assignment := render_assignment_check(check):
                st.html(assignment)
            elif presentation["representation"] == "agent.executable_problem/1":
                if route := solution.get("route"):
                    st.html(f'ترتیب مسیر {technical(" → ".join(map(str, route)))}')
                elif tasks := solution.get("tasks"):
                    _table([{"سفارش": row["job"], "عملیات": row["operation"], "ماشین": row["machine"],
                             "شروع": row["start"], "پایان": row["end"]} for row in tasks])
                else:
                    st.json(solution)
                if checks := check.get("checks"):
                    _table([{"کنترل": row["name"], "وضعیت": "پذیرفته" if row["passed"] else "رد شده"}
                            for row in checks])
            elif values := solution:
                _table([{"متغیر": name, "عنوان": labels.get(name) or "—", "مقدار": number(value)}
                        for name, value in values.items()])
            if objectives := presentation["objective_values"]:
                st.html(f'مقدار هدف بازحساب‌شده {technical(", ".join(number(value) for value in objectives))}')
            if run.get("solver_id") and run["solver_id"] != "python.generated":
                label_value("روش اجراشده", run["solver_id"])
            if candidate.get("origin"):
                origin = {"generated_code": "کد Python تولیدشده", "registered_solver": "حل‌گر ثبت‌شده"}
                st.caption("منشأ جواب · " + origin.get(candidate["origin"], candidate["origin"]))
            st.badge(presentation["validation_label_fa"], icon=":material/fact_check:", color="green")
            if limit := presentation.get("verification_limit_fa"):
                st.caption(limit)
            st.caption({"registered_solver_report": "بهینگی گزارش‌شده توسط حل‌گر ثبت‌شده",
                        "generated_program_report": "بهینگی ادعایی برنامهٔ تولیدشده"}.get(
                            presentation["optimality_evidence"], "اثبات بهینگی سراسری ثبت نشده است"))
            if model.get("revision") is not None:
                label_value("نسخهٔ صورت‌بندی این جواب", model["revision"])
            with st.expander("پیوند جواب به صورت‌بندی و بررسی"):
                for label, ref in (("صورت‌بندی", facts.get("problem_ref")), ("اجرا", run.get("ref")),
                                   ("جواب", candidate.get("ref")), ("بررسی", selected.get("verification_ref"))):
                    if ref:
                        label_value(label, ref)
            _verification_view(check)
    if analysis := render_configuration_analysis(configuration_analysis_view(facts)):
        st.html(analysis)
    if evidence := render_method_evidence(facts):
        st.html(evidence)
    if routing := render_routing_decision(facts):
        st.html(routing)
    if selector := render_selector_decision(facts):
        st.html(selector)
    if adaptive := render_adaptive_execution(facts):
        st.html(adaptive)
    _method_view(facts, report, presentation)
    usage_view(presentation["usage"])


def event_rows(attempt, identity, state):
    cursor, rows = state
    while True:
        page = attempt("GET", f"/agent/jobs/{identity}/events?after_seq={cursor}")
        if page is None:
            break
        fresh = sorted((row for row in page.get("events", []) if row["sequence"] > cursor),
                       key=lambda row: row["sequence"])
        for row in fresh:
            if row["sequence"] > cursor:
                rows.append(row)
                cursor = row["sequence"]
        if not fresh or not page.get("has_more", len(fresh) >= 500):
            break
    return cursor, rows


def timeline(events):
    if not events:
        st.caption("هنوز فعالیتی ثبت نشده است.")
    for index, row in enumerate(events):
        kind, tool = row["type"], row.get("tool")
        invocation = row.get("invocation") or {}
        result = invocation.get("result") or {}
        if kind in {"tool_started", "tool_finished"}:
            status = row.get("status", "reserved")
            icon, state = TOOL_STATUS.get(status, ("info", status))
            names = TOOL_LABEL.get(tool, ("پایان ابزار", "اجرای ابزار"))
            title = names[0] if status == "succeeded" else names[1]
            label = f"{title} · {state}"
            if tool:
                label += f" · \u2066{tool}\u2069"
        elif kind == "stopped":
            icon, label = JOB_STATUS.get(row.get("status"), ("info", "اجرا پایان یافت"))
            label = "گزارش نهایی آماده شد" if row.get("reason") == "final_answer" else (
                f'{label} · {TERMINATION[row["reason"]]}' if row.get("reason") in TERMINATION else label
            )
        elif kind == "contract_feedback" and response_outcome(events, index)["resolution"] == "corrected":
            icon, label = "check_circle", "پاسخ مدل اصلاح شد"
        else:
            icon, label = EVENT_LABEL.get(kind, ("info", kind))
        display_time = timestamp(row.get("time"), short=True)
        if display_time:
            label += f" · \u2066{display_time}\u2069"
        with st.expander(label, icon=f":material/{icon}:", expanded=False):
            detail = timestamp(row.get("time"))
            if detail:
                label_value("زمان ثبت", detail)
            duration = row.get("duration_seconds")
            if number(duration) != "—" and duration >= 0:
                label_value("مدت ثبت‌شده (ثانیه)", number(duration))
            if tool:
                st.html(technical(tool))
            if row.get("revision") is not None:
                label_value("نسخهٔ صورت‌بندی", row["revision"])
            data = result.get("data") or {}
            if data.get("summary"):
                st.text(data["summary"])
            if data.get("filename"):
                label_value("فایل ثبت‌شده", data["filename"])
            if data.get("row_count") is not None:
                label_value("تعداد ردیف", data["row_count"])
            if isinstance(data.get("passages"), list):
                label_value("قطعه‌های پژوهشی ثبت‌شده", len(data["passages"]))
            if data.get("verification_status") in VERIFICATION:
                st.write(VERIFICATION[data["verification_status"]])
            error = result.get("error") or {}
            if text := error.get("message_fa"):
                st.text(text)
            if code := row.get("code") or error.get("code"):
                st.html(technical(code))
            if kind == "contract_feedback" and (diagnosis := row.get("diagnosis")):
                st.text(diagnosis["reason_fa"])
                st.caption(f'محل خطا در پاسخ مدل · سطر {diagnosis["line"]}، ستون {diagnosis["column"]}')
            if invocation.get("arguments") is not None:
                st.markdown("**ورودی ابزار**")
                st.json(invocation["arguments"], expanded=False)
            if invocation.get("result") is not None:
                st.markdown("**خروجی ابزار**")
                st.json(invocation["result"], expanded=False)
