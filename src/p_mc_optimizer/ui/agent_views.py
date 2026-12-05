"""Read-only views of a single agent job and its recorded evidence."""
from datetime import datetime
from html import escape
from math import isfinite
import re

import streamlit as st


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
    "search_sources": ("منابع بررسی شدند", "بررسی منابع"),
    "run_solver": ("حل‌گر اجرا شد", "اجرای حل‌گر"),
    "run_python": ("Python اجرا شد", "اجرای Python"),
    "verify_solution": ("بررسی مستقل انجام شد", "بررسی مستقل جواب"),
}
EVENT_LABEL = {
    "queued": ("check_circle", "درخواست دریافت شد"),
    "running": ("pending", "اجرا آغاز شد"),
    "model_sending": ("send", "درخواست به مدل ارسال شد"),
    "problem_saved": ("check_circle", "صورت‌بندی ثبت شد"),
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
    st.html(f'<span>{escape(label)}</span> {technical(value)}')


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
    st.dataframe(rows, hide_index=True, width="stretch", on_select="ignore")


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
    from p_mc_optimizer.agent.report import render_answer_markdown

    st.caption("توضیح ثبت‌شدهٔ مدل" if report["narrative_origin"] == "llm" else "گزارش خودکار برنامه")
    st.html(render_answer_markdown(report["answer_markdown"]))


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


def _method_view(facts, report):
    runs = [row for row in facts.get("records", []) if row["kind"] == "run"
            and row.get("problem_ref") == facts.get("problem_ref")]
    st.subheader("چرا این روش؟")
    method_names = sorted({row["solver_id"] for row in runs if row.get("solver_id")})
    if len(method_names) == 1:
        st.html(f'روش ثبت‌شده برای این صورت‌بندی {technical(method_names[0])}')
    elif len(method_names) > 1:
        _table([{"روش": row.get("solver_id") or "—", "وضعیت اجرا": TOOL_STATUS.get(row.get("status"), ("", "—"))[1],
                 "مقدار گزارش‌شده": "، ".join(number(value) for value in (row.get("reported_objective_values") or []))
                 or "—", "ارزیابی معلوم": number((row.get("usage") or {}).get("objective_evaluations"))}
                for row in runs])
        comparisons = facts.get("comparisons") or []
        if not comparisons:
            st.caption("رکورد مقایسهٔ قابل رتبه‌بندی برای این روش‌ها ثبت نشده است.")
        for group in comparisons:
            if group.get("status") == "complete" and group.get("scores"):
                st.caption("مقایسهٔ ثبت‌شده با میانهٔ مقدار تابع هدف")
                _table([{"روش": name, "میانه": number(score),
                         "انتخاب": "منتخب" if name == group.get("winner") else "—"}
                        for name, score in group["scores"].items()])
            elif group.get("reason"):
                st.caption(group["reason"])
    if report["narrative_origin"] == "llm":
        explanation_view(report)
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
    fields = {
        "model_calls": "ارسال واقعی مدل",
        "tool_invocations": "ابزارهای ثبت‌شده",
        "active_seconds": "زمان فعال عامل (ثانیه)",
        "compute_seconds": "زمان محاسبه (ثانیه)",
        "known_objective_evaluations": "ارزیابی‌های معلوم تابع هدف (همهٔ ابزارها)",
        "known_solver_objective_evaluations": "ارزیابی‌های معلوم تابع هدف (فقط حل‌گر)",
    }
    no_evaluations = usage.get("evaluation_coverage") == "not_applicable"
    _table([{"مصرف ثبت‌شده": title, "مقدار": number(usage.get(key)) if
             not (no_evaluations and key.startswith("known_")) else "اندازه‌گیری نشده"}
            for key, title in fields.items()])
    if usage.get("evaluation_coverage") == "partial":
        st.caption("پوشش شمارش ارزیابی‌ها جزئی است. مقادیر جدول فقط ارزیابی‌های معلوم را نشان می‌دهد.")


def answer_view(report):
    facts = report["facts"]
    selected = facts.get("selected")
    with st.container(border=True, key="agent-answer", gap="xsmall"):
        st.subheader("جواب و بررسی مستقل")
        if not selected or (selected.get("candidate") or {}).get("problem_ref") != facts.get("problem_ref"):
            st.info("برای صورت‌بندی این گزارش، جواب بررسی‌شده ثبت نشده است.")
        else:
            candidate, check, run = selected["candidate"], selected["check"], selected.get("run") or {}
            model = facts.get("problem") or {}
            labels = {row["name"]: row.get("label_fa") for row in model.get("problem", {}).get("variables", [])}
            if values := candidate.get("values"):
                _table([{"متغیر": name, "عنوان": labels.get(name) or "—", "مقدار": number(value)}
                        for name, value in values.items()])
            if objectives := check.get("objective_values"):
                st.html(f'مقدار هدف در بررسی مستقل {technical(", ".join(number(value) for value in objectives))}')
            if run.get("solver_id"):
                label_value("روش اجراشده", run["solver_id"])
            if candidate.get("origin"):
                origin = {"generated_code": "کد Python تولیدشده", "registered_solver": "حل‌گر ثبت‌شده"}
                st.caption("منشأ جواب · " + origin.get(candidate["origin"], candidate["origin"]))
            status = check.get("status")
            if status in VERIFICATION:
                st.badge(VERIFICATION[status], icon=":material/fact_check:", color="green" if
                         status == "verified_feasible" else "orange")
            st.caption(OPTIMALITY.get(run.get("optimality_status"), "اثبات بهینگی سراسری ثبت نشده است"))
            if model.get("revision") is not None:
                label_value("نسخهٔ صورت‌بندی این جواب", model["revision"])
            with st.expander("پیوند جواب به صورت‌بندی و بررسی"):
                for label, ref in (("صورت‌بندی", facts.get("problem_ref")), ("اجرا", run.get("ref")),
                                   ("جواب", candidate.get("ref")), ("بررسی", selected.get("verification_ref"))):
                    if ref:
                        label_value(label, ref)
            _verification_view(check)
    _method_view(facts, report)
    usage_view(report["usage"])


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
    for row in events:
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
            if invocation.get("arguments") is not None:
                st.markdown("**ورودی ابزار**")
                st.json(invocation["arguments"], expanded=False)
            if invocation.get("result") is not None:
                st.markdown("**خروجی ابزار**")
                st.json(invocation["result"], expanded=False)
