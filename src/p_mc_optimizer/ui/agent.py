"""Agent workspace, run selection, and user actions."""
from hashlib import sha256
import json
from uuid import UUID, uuid4

import streamlit as st

from p_mc_optimizer.agent.contracts import CreateJob
from p_mc_optimizer.agent.report import report_html, report_markdown
from p_mc_optimizer.ui.agent_views import (
    JOB_STATUS, TERMINATION, answer_view, event_rows, explanation_view, formulation_view, label_value, number,
    submitted_view, technical, text_block, timeline,
)

COMPUTE_BACKENDS = {
    "docker": "کانتینر Docker",
    "local_process": "پردازهٔ محلی Python",
}
POLL_STATES = {"queued", "running", "waiting_review", "waiting_user"}
REPORT_STATES = {"completed", "failed", "cancelled", "interrupted"}
VIEW_TABS = ("مسئله و مدل", "جواب و مقایسه", "گزارش")
EXAMPLE = ("تابع زیر را کمینه کنید. x1، x2 و x3 حقیقی‌اند و هر سه کران [-10, 10] دارند.\n"
           "(x1-3)**2 + (x2+2)**2 + (x3-5)**2")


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


def health_panel(attempt, open_connections, open_library, health):
    if not health:
        return None
    with st.expander("آمادگی ابزارها و منابع"):
        selected = compute_settings(attempt)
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
            if st.button("باز کردن منابع و ابزارها"):
                open_library()
                st.rerun()


def _selected_job():
    value = st.query_params.get("agent_job")
    try:
        return str(UUID(value)) if value else None
    except ValueError:
        return None


def _leave_job():
    st.query_params.pop("agent_job", None)


def reset_agent_draft():
    _leave_job()
    st.session_state["agent-engine-choice"] = "عامل با ابزارها"
    st.session_state["agent-draft-id"] = str(uuid4())
    st.session_state.pop("agent-draft-uploads", None)
    st.session_state.pop("agent-draft-submitting", None)


def _select_job(identity):
    st.query_params["agent_job"] = identity


def _fill_sample(widget_key):
    st.session_state[widget_key] = EXAMPLE


def _research_choices(draft):
    search = st.checkbox("پژوهش از منابع مجاز در صورت نیاز", value=True, key=f"research-{draft}",
                         help="با خاموش کردن پژوهش، دریافت وب و استفاده از نسخهٔ قدیمی هم غیرفعال می‌شوند.")
    web = st.checkbox("دریافت تازه از وب در محدودهٔ منابع مجاز", key=f"web-{draft}")
    stale = st.checkbox("استفاده از نسخهٔ ذخیره‌شدهٔ قدیمی با ذکر تاریخ", key=f"stale-{draft}")
    return {"search": search, "web": web, "stale": stale}


def _solve_request(message, *, review, search, web, stale, profile=False, adaptive=False, fixed=False,
                   fe_limit=None, compute_limit=None, conditional_limit=None):
    """One sparse CreateJob request for both screens. Only automatic mode has a conditional cap."""
    limits = {key: int(value) for key, value in (
        ("objective_evaluations", fe_limit), ("compute_seconds", compute_limit),
    ) if value is not None}
    automatic = conditional_limit is not None
    job = CreateJob(
        message=message, review_formulation=review, search_allowed=search,
        web_allowed=search and web, allow_stale_sources=search and stale,
        configuration_policy="ela_de_v1" if automatic or profile else "off",
        execution_policy="adaptive_v1" if automatic or adaptive else "off",
        fixed_method_requested=fixed, adaptive_evaluation_limit=conditional_limit, budget_overrides=limits,
    )
    return {**job.model_dump(mode="json", exclude_defaults=True), "review_formulation": review}


def _submit(attempt, draft, problem, files, *, on_created=None, **options):
    if not problem.strip():
        st.error("متن مسئله را وارد کنید.")
        return
    if len(files) > 20:
        st.error("حداکثر ۲۰ فایل را می‌توانید به یک مسئله اضافه کنید.")
        return
    prefix = "assistant-draft" if on_created else "agent-draft"
    if st.session_state.get(f"{prefix}-submitting") or (not on_created and _selected_job()):
        return
    session = st.session_state.setdefault("agent-session", str(uuid4()))
    request = _solve_request(problem, **options)
    contents = [(file.name, file.getvalue()) for file in files]
    signature = (draft, request, [(name, sha256(body).hexdigest()) for name, body in contents])
    cache = st.session_state.get(f"{prefix}-uploads") or {}
    if cache.get("signature") != signature:
        cache = {"signature": signature, "refs": [], "key": str(uuid4())}
        st.session_state[f"{prefix}-uploads"] = cache
    st.session_state[f"{prefix}-submitting"] = True
    try:
        for name, body in contents[len(cache["refs"]):]:
            uploaded = attempt("POST", "/agent/artifacts", files={"file": (name, body)}, agent_session=session)
            if not uploaded:
                return
            cache["refs"].append(uploaded["artifact_ref"])
        created = attempt("POST", "/agent/jobs", {**request, "upload_refs": list(cache["refs"])},
                          agent_session=session, idempotency_key=cache["key"])
        if created:
            (on_created or _select_job)(created["job_id"])
            st.session_state[f"{prefix}-id"] = str(uuid4())
            st.session_state.pop(f"{prefix}-uploads", None)
            st.rerun()
    finally:
        st.session_state.pop(f"{prefix}-submitting", None)


def _draft(attempt):
    draft = st.session_state.setdefault("agent-draft-id", str(uuid4()))
    widget_key = f"agent-text-{draft}"
    with st.container(border=True, key="agent-draft", gap="xsmall"):
        st.subheader("مسئلهٔ جدید")
        st.button("ورود نمونهٔ سه‌متغیره", icon=":material/content_paste:", type="tertiary",
                  key=f"agent-example-{draft}", on_click=_fill_sample, args=(widget_key,))
        with st.form(f"agent-draft-form-{draft}", border=False):
            problem = st.text_area("مسئله را توضیح دهید", height=145, max_chars=24000, key=widget_key)
            files = st.file_uploader("فایل‌های ورودی", type=["csv", "tsv", "json", "xlsx", "txt", "md", "pdf"],
                                     accept_multiple_files=True)
            review = st.checkbox("بازبینی صورت‌بندی پیش از حل", value=False,
                                 help="حل‌گر و Python تا تأیید شما روی همان نسخهٔ مدل اجرا نمی‌شوند.")
            with st.expander("تنظیمات پیشرفته"):
                adaptive = st.checkbox(
                    "پیشنهاد تنظیم الگوریتم با تحلیل نمونه‌های مسئله",
                    help="عامل در صورت نیاز برای تحلیل یک مسئلهٔ عبارتی سازگار تا ۵۰۰ ارزیابی تابع هدف مصرف می‌کند.",
                )
                if adaptive:
                    st.caption("سقف هزینهٔ نمونه‌گیری اختیاری عامل ۵۰۰ ارزیابی تابع هدف است.")
                adaptive_execution = st.checkbox(
                    "اجرای تطبیقی در بودجهٔ ثابت",
                    value=False,
                    help="با سقف ارزیابی مشخص، عامل می‌تواند مقایسهٔ محدود و یک پالایش بررسی‌شده را پیشنهاد دهد. "
                         "پیشنهاد انتخاب‌گر P6 در حالت مشاهده باقی می‌ماند.",
                )
                fixed_method = st.checkbox("روش مشخص‌شده در درخواست من ثابت بماند", value=False)
                fe_limit = st.number_input("سقف کل ارزیابی تابع", min_value=1, max_value=1000000,
                                           value=None, step=1,
                                           help="برای مقایسه و پالایش تطبیقی لازم است. مقدار خالی، مسیر مستقیم زمانی را حفظ می‌کند.")
                compute_limit = st.number_input("سقف کل زمان محاسبه (ثانیه)", min_value=11, max_value=1800,
                                                value=None, step=1,
                                                help="مقدار خالی از سقف زمانی استاندارد کار استفاده می‌کند.")
                research = _research_choices(draft)
            if st.form_submit_button("شروع حل", type="primary", icon=":material/play_arrow:", width="stretch"):
                _submit(attempt, draft, problem, files, review=review, profile=adaptive, adaptive=adaptive_execution,
                        fixed=fixed_method, fe_limit=fe_limit, compute_limit=compute_limit, **research)


def _header(title, *, status=None, model=None, usage=None):
    with st.container(key="agent-header"):
        st.title(title, anchor=False)
        with st.container(horizontal=True, gap="small", key="agent-metadata"):
            if status is None:
                st.badge("پیش‌نویس", color="gray", icon=":material/edit_note:")
            else:
                icon, label = JOB_STATUS.get(status, ("info", status))
                color = {"waiting_review": "orange", "waiting_user": "orange", "running": "blue",
                         "completed": "green", "failed": "red"}.get(status, "gray")
                st.badge(label, icon=f":material/{icon}:", color=color)
            if model:
                label_value("مدل", model)
            if usage is not None:
                if "live_api_attempts" in usage:
                    label_value("تلاش ارسال به API", number(usage["live_api_attempts"]))
                else:
                    label_value("تماس با منشأ نامعلوم", number(usage.get("model_calls")))


def agent_page(attempt, open_connections, open_library):
    if identity := _selected_job():
        if current := attempt("GET", f"/agent/jobs/{identity}"):
            show_job(attempt, identity, current)
        elif st.button("ورود مسئلهٔ جدید", on_click=reset_agent_draft):
            st.rerun()
        return
    with st.container(key="agent-workspace"):
        main, progress = st.columns([2.4, 1], gap="medium")
        with main, st.container(key="agent-main"):
            health = attempt("GET", "/agent/health")
            profile = (health or {}).get("profile")
            _header("حل مسئله با عامل", model=(profile or {}).get("model"))
            tabs = st.tabs(VIEW_TABS, key="agent-draft-tabs", on_change="rerun")
            if tabs[0].open:
                with tabs[0]:
                    _draft(attempt)
                    health_panel(attempt, open_connections, open_library, health)
            if tabs[1].open:
                with tabs[1]:
                    st.info("پس از شروع و حل مسئله، جواب همین اجرا اینجا در دسترس است.")
            if tabs[2].open:
                with tabs[2]:
                    st.info("گزارش پس از پایان اجرا آماده می‌شود.")
        with progress, st.container(key="agent-timeline"):
            with st.expander("روند اجرای زنده", expanded=True, icon=":material/timeline:"):
                timeline([])


def agent_history_page(attempt, show_legacy=None):
    if identity := _selected_job():
        st.button("بازگشت به اجراهای من", icon=":material/arrow_forward:", type="tertiary", on_click=_leave_job)
        if current := attempt("GET", f"/agent/jobs/{identity}"):
            show_job(attempt, identity, current)
        return
    st.title("اجراهای من", anchor=False)
    history = (attempt("GET", "/agent/jobs") or {}).get("jobs", [])
    if history:
        jobs = {row["job_id"]: row for row in history}

        def display(identity):
            row = jobs[identity]
            label = JOB_STATUS.get(row["status"], ("", row["status"]))[1]
            title = row.get("title") or "اجرای ثبت‌شده"
            return f"{title} · {label} · {identity[:8]}"

        choice = st.selectbox("انتخاب اجرا", list(jobs), index=None, format_func=display, placeholder="یک اجرا را انتخاب کنید")
        if st.button("مشاهدهٔ اجرا", disabled=choice is None, type="primary"):
            _select_job(choice)
            st.rerun()
    else:
        st.info("هنوز اجرای عاملی ثبت نشده است.")
    if show_legacy:
        with st.expander("اجراهای گردش‌کار قبلی"):
            show_legacy()


def _review_actions(attempt, identity, pending):
    evidence = {key: pending[key] for key in ("review_id", "problem_ref", "problem_sha256", "revision")
                if key in pending}
    route = f"/agent/jobs/{identity}/review"
    with st.container(border=True, key="agent-review-actions", gap="xsmall"):
        st.subheader("بازبینی مدل پیش از حل")
        st.caption("صورت‌بندی را با متن اصلی و فایل‌ها تطبیق دهید.")
        with st.expander("روش‌های سازگار با این صورت‌بندی"):
            st.caption("بررسی محلی بدون حل، فهرست مجاز این کار را تثبیت می‌کند. لغو صلاحیت همچنان اعمال می‌شود.")
            if st.button("بررسی گزینه‌ها", key=f'options-{pending["review_id"]}'):
                path = f'/agent/jobs/{identity}/method-options/{pending["review_id"]}'
                options = attempt("POST", path)
                if options and options["problem_ref"] == pending["problem_ref"]:
                    for group, label in (("eligible", "مجاز"), ("excluded", "کنارگذاشته‌شده")):
                        rows = options[group]
                        st.caption(f"{label} · {len(rows)}")
                        if rows:
                            st.dataframe([{"روش": r["solver_id"], "تنظیم": r.get("config_id"),
                                           "علت": "، ".join(r.get("reason_codes") or []),
                                           "صلاحیت": r.get("qualification_sha256")} for r in rows], hide_index=True)
        approve, revise = st.columns([1.2, 1])
        if approve.button("مدل درست است؛ اجرا کن", key=f'approve-{pending["review_id"]}',
                          icon=":material/play_arrow:", type="primary", width="stretch"):
            if attempt("POST", route, {**evidence, "decision": "approve"}):
                st.rerun()
        with revise.popover("مدل نیاز به اصلاح دارد", icon=":material/edit_note:", width="stretch"):
            with st.form(f'revise-{pending["review_id"]}'):
                comment = st.text_area("چه چیزی باید در صورت‌بندی اصلاح شود؟", max_chars=2000)
                if st.form_submit_button("ثبت توضیح و درخواست اصلاح"):
                    if not comment.strip():
                        st.error("توضیح اصلاح را بنویسید.")
                    elif attempt("POST", route, {**evidence, "decision": "revise", "comment": comment}):
                        st.rerun()


def _problem_view(attempt, identity, job, workspace):
    submitted = workspace.get("submitted") or {}
    submitted_view(submitted)
    versions = {row["ref"]: row for row in workspace.get("formulations", [])}
    review = job.get("review") or workspace.get("review") or {}
    pending = review.get("pending") if job["status"] == "waiting_review" else None
    active = (pending or {}).get("problem_ref") or workspace.get("active_problem_ref")
    selection = active
    if len(versions) > 1:
        ordered = list(reversed(versions))
        selection = st.selectbox(
            "نسخهٔ صورت‌بندی", ordered, index=ordered.index(active) if active in versions else 0,
            format_func=lambda ref: f'نسخهٔ {versions[ref]["revision"]}' + (" · فعال" if ref == active else ""),
            key=f"agent-revision-{identity}-{active}",
        )
    formulation_view(versions.get(selection), active=selection == active, submitted=submitted, review=review)
    if pending and selection == pending["problem_ref"] and selection in versions:
        _review_actions(attempt, identity, pending)
    elif pending:
        st.info("برای پاسخ به بازبینی، نسخهٔ فعال صورت‌بندی را انتخاب کنید.")
    messages = [row for row in job["messages"] if row["role"] == "user"]
    if len(messages) > 1:
        with st.expander("پیام‌های تکمیلی"):
            for row in messages[1:]:
                text_block(row["content"])


def _controls(attempt, identity, job):
    status = job["status"]
    if status in POLL_STATES:
        if job.get("cancel_requested"):
            st.caption("درخواست توقف ثبت شده است.")
        elif st.button("توقف اجرا", key=f"{identity}-cancel", icon=":material/stop_circle:", type="tertiary"):
            if attempt("POST", f"/agent/jobs/{identity}/cancel"):
                st.rerun()
    if status == "waiting_user" and (question := job.get("question")):
        with st.container(border=True):
            st.subheader("پرسش عامل")
            st.text(question["message_fa"])
            for item in question["questions"]:
                st.text(item["text_fa"])
            with st.form(f"{identity}-answer"):
                answer = st.text_area("پاسخ شما")
                if st.form_submit_button("ثبت پاسخ و ادامه") and answer.strip():
                    if attempt("POST", f"/agent/jobs/{identity}/messages",
                               {"message": answer, "client_message_id": str(uuid4())}):
                        st.rerun()
    if status == "interrupted":
        if st.button("بررسی اجرای قبلی و ادامه", key=f"{identity}-resume", icon=":material/play_arrow:"):
            if attempt("POST", f"/agent/jobs/{identity}/resume"):
                st.rerun()


def local_explanation(attempt, report):
    if attempt and report["facts"].get("private_narrative"):
        local = attempt("GET", f"/agent/jobs/{report['job_id']}/local-explanation")
        if local and local.get("job_id") == report["job_id"]:
            st.caption("توضیح اصلی فقط برای مطالعهٔ محلی است. متن آن در دانلود عمومی قرار نمی‌گیرد.")
            return {**report, **local}
    return report


def show_report(report, *, workspace, events, attempt=None):
    with st.container(border=True, key="agent-report"):
        explanation_view(local_explanation(attempt, report))
        filename = f'agent-report-{report["job_id"][:8]}'
        with st.container(horizontal=True):
            st.download_button("دانلود HTML", report_html(report, workspace=workspace, events=events),
                               filename + ".html", "text/html", on_click="ignore",
                               icon=":material/download:", type="primary")
            st.download_button("JSON", json.dumps(report, ensure_ascii=False, indent=2),
                               filename + ".json", "application/json", on_click="ignore")
            st.download_button("Markdown", report_markdown(report), filename + ".md", "text/markdown",
                               on_click="ignore")


def _run_title(workspace, job):
    review = job.get("review") or workspace.get("review") or {}
    pending = review.get("pending") if job["status"] == "waiting_review" else None
    active = (pending or {}).get("problem_ref") or workspace.get("active_problem_ref")
    formulations = workspace.get("formulations") or []
    revision = next((row for row in formulations if row["ref"] == active), None) if active else (
        formulations[-1] if formulations else None
    )
    title = ((revision or {}).get("problem") or {}).get("title")
    if isinstance(title, str) and (short := " ".join(title.split())):
        return short if len(short) <= 100 else short[:100].rstrip() + "…"
    return workspace.get("title") or "جزئیات اجرا"


def show_job(attempt, identity, current):
    from p_mc_optimizer.ui.workspace import select_conversation

    st.button("گفت‌وگو دربارهٔ این اجرا", icon=":material/chat_bubble:", key=f"discuss-{identity}",
              on_click=select_conversation, args=(identity,))

    @st.fragment(run_every=1.0 if current["status"] in POLL_STATES else None)
    def progress():
        job = attempt("GET", f"/agent/jobs/{identity}")
        if not job or job["job_id"] != identity:
            return
        status = job["status"]
        report = attempt("GET", f"/agent/jobs/{identity}/report") if status in REPORT_STATES else None
        if report and report["job_id"] != identity:
            report = None
        facts = (report or {}).get("facts", {})
        current_workspace = job.get("workspace") or {}
        workspace = facts.get("workspace") or current_workspace
        model = workspace.get("model") or (facts.get("provider") or {}).get("model")
        events_key = f"agent-events-{identity}"
        event_state = st.session_state.get(events_key, (0, []))
        st.session_state[events_key] = event_rows(attempt, identity, event_state)
        events = st.session_state[events_key][1]
        with st.container(key="agent-workspace"):
            main, activity = st.columns([2.4, 1], gap="medium")
            with main, st.container(key="agent-main"):
                _header(_run_title(workspace, job), status=status, model=model, usage=job["usage"])
                if reason := TERMINATION.get(job.get("termination_reason")):
                    st.caption(reason)
                with st.expander("شناسه و محیط اجرا"):
                    if backend := COMPUTE_BACKENDS.get(job.get("python_backend")):
                        st.write(backend)
                    label_value("شناسهٔ اجرا", identity)
                    limit = job.get("budget", {}).get("model_calls")
                    if limit is not None:
                        label_value("سقف ارسال مدل همین اجرا", limit)
                tab_state = "report" if report else "active"
                tabs = st.tabs(VIEW_TABS, key=f"agent-tabs-{identity}-{tab_state}", on_change="rerun",
                               default="گزارش" if report else "مسئله و مدل")
                if tabs[0].open:
                    with tabs[0]:
                        _problem_view(attempt, identity, job, workspace)
                if tabs[1].open:
                    with tabs[1]:
                        if report:
                            answer_view(report)
                        else:
                            st.info("گزارش عددی نهایی هنوز ذخیره نشده است.")
                if tabs[2].open:
                    with tabs[2]:
                        if report:
                            show_report(report, workspace=workspace, events=events, attempt=attempt)
                        else:
                            st.info("گزارش پس از پایان اجرا آماده می‌شود.")
                _controls(attempt, identity, job)
            with activity, st.container(key="agent-timeline"):
                with st.expander("روند اجرای زنده", expanded=True, icon=":material/timeline:"):
                    timeline(events)
        if current["status"] in POLL_STATES and status not in POLL_STATES:
            st.rerun()
    progress()
