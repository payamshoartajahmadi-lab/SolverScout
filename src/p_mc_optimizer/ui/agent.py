"""Conversation and stored numerical artifacts for agent jobs."""
import json
from uuid import uuid4

import streamlit as st

from p_mc_optimizer.agent.report import report_html, report_markdown

STATUS = {
    "queued": "در صف", "running": "در حال اجرا", "waiting_user": "منتظر پاسخ شما",
    "completed": "پایان اجرا", "failed": "خطا", "cancelled": "لغوشده", "interrupted": "متوقف‌شده",
}
COMPUTE_BACKENDS = {
    "docker": "کانتینر Docker",
    "local_process": "پردازهٔ محلی Python",
}


def compute_settings(attempt):
    settings = attempt("GET", "/agent/settings/compute")
    current = (settings or {}).get("backend")
    if current not in COMPUTE_BACKENDS:
        return None
    with st.form(f"agent-compute-{current}"):
        backend = st.radio(
            "محیط اجرای ابزار Python",
            tuple(COMPUTE_BACKENDS),
            index=list(COMPUTE_BACKENDS).index(current),
            format_func=COMPUTE_BACKENDS.__getitem__,
        )
        st.caption("انتخاب برای کارهای جدید است. پردازهٔ محلی بدون جداسازی امنیتی و با دسترسی‌های حساب شما اجرا می‌شود.")
        if st.form_submit_button("ذخیرهٔ محیط اجرا") and backend != current:
            if attempt("PUT", "/agent/settings/compute", {"backend": backend}):
                st.session_state["agent-compute-saved"] = True
                st.rerun()
    if st.session_state.pop("agent-compute-saved", False):
        st.success("محیط اجرای Python ذخیره شد.")
    return current


def compute_status(runtime, selected):
    backend = runtime.get("backend") or selected
    if backend == "local_process":
        if runtime["available"]:
            st.success("پردازهٔ محلی Python آماده است.")
        else:
            st.info("محیط Python برنامه آماده نیست. نصب وابستگی‌ها را در محیط مجازی برنامه بررسی کنید.")
    elif runtime["available"]:
        architecture = runtime.get("architecture")
        architecture_label = f" ({architecture})" if architecture else ""
        st.success(f"کانتینر Python آماده است{architecture_label}.")
    else:
        st.info("برای اجرای کانتینر، Docker را روشن و تصویر را با prepare-agent-runtime آماده کنید.")
    reason = runtime.get("reason_code")
    if not runtime["available"] and reason:
        st.caption(reason)


def health_panel(attempt, open_connections, open_library):
    with st.expander("آمادگی ابزارها و منابع"):
        selected = compute_settings(attempt)
        health = attempt("GET", "/agent/health")
        if not health:
            return
        profile = health["profile"]
        if profile and profile["available"]:
            st.write(f"مدل: {profile['model']}")
        else:
            st.info("برای شروع حل، مدل و کلید API را در تنظیمات وارد کنید.")
        if st.button("تنظیم اتصال مدل", key="agent-model-settings"):
            open_connections("llm")
            st.rerun()
        probe = health["tool_calling"]
        st.caption(f"آزمون فراخوانی ابزار: {probe.get('code') or probe['status']}")
        if st.button("آزمون فراخوانی ابزار (یک تماس API)", disabled=not (profile and profile["available"])):
            result = attempt("POST", "/agent/health/test-tool-calling")
            if result:
                st.write(result.get("code") or "فراخوانی بومی ابزار تأیید شد.")
        capabilities = health["capabilities"]
        compute_status(capabilities["runtime"], selected)
        st.dataframe([{"ابزار یا روش": row["id"], "آماده": row["available"], "نسخه": row.get("version"),
                       "علت": row.get("reason_code")} for row in capabilities["items"]], hide_index=True)
        sources = attempt("GET", "/agent/sources")
        if sources:
            ids = sources["source_policy"]["source_ids"]
            if ids:
                st.write("منابع مجاز: " + "، ".join(ids))
            else:
                st.info("هیچ منبعی فعال نیست. برای پژوهش، از صفحهٔ منابع یک منبع اضافه یا فعال کنید.")
            if st.button("باز کردن منابع و الگوریتم‌ها"):
                open_library()
                st.rerun()


def show_report(report):
    st.caption("متن مدل" if report["narrative_origin"] == "llm" else "گزارش خودکار برنامه")
    st.markdown(report["answer_markdown"])
    facts = report["facts"]
    selected = facts.get("selected")
    if selected:
        st.subheader("جواب بررسی‌شده")
        model = (facts.get("problem") or {}).get("problem", {})
        labels = {variable["name"]: variable.get("label_fa") for variable in model.get("variables", [])}
        binary_selected = [name for name, value in selected["candidate"]["values"].items()
                           if value > 0.5 and any(v["name"] == name and v["type"] == "binary"
                                                 for v in model.get("variables", []))]
        if binary_selected and all(labels.get(name) for name in binary_selected):
            st.dataframe([{"گزینهٔ انتخاب‌شده": labels[name]} for name in binary_selected], hide_index=True)
        st.dataframe([{"متغیر": name, "عنوان": labels.get(name) or name, "مقدار": value} for name, value in
                      selected["candidate"]["values"].items()], hide_index=True)
        st.write("مقادیر هدف", selected["check"]["objective_values"])
        run = selected["run"] or {}
        st.write("روش تولیدکنندهٔ جواب", run.get("solver_id"))
        with st.expander("بررسی قیدها"):
            st.json(selected["check"], expanded=False)
    if facts.get("comparisons"):
        with st.expander("مقایسهٔ اجراهای ثبت‌شده"):
            st.json(facts["comparisons"], expanded=False)
    with st.expander("صورت‌بندی و فرض‌ها"):
        st.json(facts.get("problem"), expanded=False)
    sources = [x for x in facts["records"] if x["kind"] == "source"]
    if sources:
        with st.expander("منابع خوانده‌شده"):
            for item in sources:
                st.text(item.get("title") or item["ref"])
                st.text(item.get("url") or "")
    with st.expander("مصرف و مراحل اجرا"):
        st.json({"مصرف": report["usage"], "مراحل": facts["steps"]}, expanded=False)
    columns = st.columns(3)
    columns[0].download_button("گزارش HTML", report_html(report), "agent-report.html", "text/html")
    columns[1].download_button("گزارش JSON", json.dumps(report, ensure_ascii=False, indent=2),
                               "agent-report.json", "application/json")
    columns[2].download_button("گزارش Markdown", report_markdown(report), "agent-report.md", "text/markdown")


def agent_page(attempt, open_connections, open_library):
    st.title("حل مسئله با عامل")
    if "agent-session" not in st.session_state:
        st.session_state["agent-session"] = str(uuid4())
    session = st.session_state["agent-session"]
    health_panel(attempt, open_connections, open_library)
    history = attempt("GET", "/agent/jobs")
    job_ids = [x["job_id"] for x in (history or {}).get("jobs", [])]
    if st.session_state.get("agent-active") not in job_ids:
        st.session_state["agent-active"] = None
    active = st.session_state["agent-active"]
    choice = st.selectbox("گفتگو", [None, *job_ids], index=job_ids.index(active) + 1 if active else 0,
                          format_func=lambda x: x if x else "مسئلهٔ جدید")
    if choice:
        current = attempt("GET", f"/agent/jobs/{choice}")
        if current:
            show_job(attempt, choice, current)
        return
    with st.form("agent-new-job"):
        problem = st.text_area("مسئله را توضیح دهید", height=180, max_chars=24000)
        files = st.file_uploader("فایل داده", type=["csv", "tsv", "json", "xlsx", "txt", "md", "pdf"],
                                 accept_multiple_files=True)
        search = st.checkbox("عامل در صورت نیاز از منابع مجاز استفاده کند", value=True)
        web = st.checkbox("دریافت تازه از وب در محدودهٔ منابع مجاز")
        stale = st.checkbox("استفاده از نسخهٔ ذخیره‌شدهٔ قدیمی با ذکر تاریخ")
        if st.form_submit_button("شروع حل", type="primary"):
            if not problem.strip():
                st.error("متن مسئله را وارد کنید.")
                return
            refs = []
            for file in files:
                result = attempt("POST", "/agent/artifacts", files={"file": (file.name, file.getvalue())},
                                 agent_session=session)
                if not result:
                    return
                refs.append(result["artifact_ref"])
            result = attempt("POST", "/agent/jobs", {"message": problem, "upload_refs": refs,
                "search_allowed": search, "web_allowed": web, "allow_stale_sources": stale}, agent_session=session)
            if result:
                st.session_state["agent-active"] = result["job_id"]
                st.rerun()


def show_job(attempt, identity, current):
    @st.fragment(run_every=1.0 if current["status"] in {"queued", "running"} else None)
    def progress():
        job = attempt("GET", f"/agent/jobs/{identity}")
        if not job:
            return
        status = job["status"]
        st.write(STATUS[status])
        if backend := COMPUTE_BACKENDS.get(job.get("python_backend")):
            st.caption(f"محیط Python این کار: {backend}")
        events = attempt("GET", f"/agent/jobs/{identity}/events")
        if events and events["events"]:
            last = events["events"][-1]
            if last.get("tool"):
                st.caption(f"{last['tool']} · {last.get('status', 'در حال اجرا')}")
            if last.get("code"):
                st.caption(last["code"])
        usage = job["usage"]
        st.caption(f"تماس مدل {usage['model_calls']} از {job['budget']['model_calls']} · "
                   f"ابزار {usage['tool_invocations']} از {job['budget']['tool_invocations']} · "
                   f"زمان فعال {usage['active_seconds']:.1f} ثانیه")
        for item in job["messages"]:
            if item["role"] == "user":
                with st.chat_message("user"):
                    st.text(item["content"])
        if status in {"queued", "running", "waiting_user"}:
            if st.button("توقف اجرا", key=f"{identity}-cancel"):
                attempt("POST", f"/agent/jobs/{identity}/cancel")
                st.rerun()
        if status == "waiting_user":
            question = job["question"]
            st.markdown(question["message_fa"])
            for item in question["questions"]:
                st.write(item["text_fa"])
            with st.form(f"{identity}-answer"):
                answer = st.text_area("پاسخ شما")
                if st.form_submit_button("ثبت پاسخ و ادامه") and answer.strip():
                    if attempt("POST", f"/agent/jobs/{identity}/messages",
                               {"message": answer, "client_message_id": str(uuid4())}):
                        st.rerun()
        if status == "interrupted":
            if st.button("بررسی اجرای قبلی و ادامه"):
                if attempt("POST", f"/agent/jobs/{identity}/resume"):
                    st.rerun()
        if status in {"completed", "failed", "cancelled", "interrupted"}:
            report = attempt("GET", f"/agent/jobs/{identity}/report")
            if report:
                show_report(report)
        if current["status"] != status and status not in {"queued", "running"}:
            st.rerun()
    progress()
