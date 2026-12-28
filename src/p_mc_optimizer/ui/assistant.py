"""Conversational entry point over the same authenticated job API as manual execution."""
from html import escape
import re
from uuid import UUID, uuid4

import streamlit as st

from p_mc_optimizer.agent.report_sections import NARRATIVE_LABELS
from p_mc_optimizer.ui.agent import (
    EXAMPLE, POLL_STATES, REPORT_STATES, _controls, _problem_view, _run_title, _submit,
)
from p_mc_optimizer.ui.agent_views import event_rows, technical, text_block
from p_mc_optimizer.ui.assistant_math import render_message
from p_mc_optimizer.ui.assistant_status import render_status, status_text
from p_mc_optimizer.ui.assistant_theme import ASSISTANT_CSS
from p_mc_optimizer.ui.connections import PROFILE_ROUTE
from p_mc_optimizer.ui.workspace import RUNS, navigate, select_conversation


def _new():
    st.session_state.pop("assistant-thread-new", None)
    st.session_state.pop("assistant-draft-uploads", None)
    select_conversation(None)


def _details(identity):
    navigate(RUNS)
    st.session_state.pop("job_id", None)
    st.query_params["agent_job"] = identity


@st.dialog("انتخاب اجرا", width="medium")
def _choose(attempt):
    result = attempt("GET", "/agent/jobs")
    if result is None:
        return
    jobs = {row["job_id"]: row for row in result["jobs"]}
    if not jobs:
        st.info("هنوز اجرایی ثبت نشده است.")
        return

    def label(identity):
        row = jobs[identity]
        title = row.get("title") or "بدون عنوان"
        return f'{status_text(row)} · {identity[:8]} · {title[:48]}'

    with st.container(key="assistant-chooser"):
        identity = st.selectbox("جست‌وجو در اجراها", list(jobs), format_func=label)
        text_block(jobs[identity].get("title") or "بدون عنوان")
        if st.button("باز کردن در دستیار", type="primary"):
            select_conversation(identity)
            st.rerun()


def _core(label, *, large=False, tone="ready"):
    size = "welcome" if large else "compact"
    heading = "<h1>چه مسئله‌ای را حل کنیم؟</h1>" if large else ""
    st.html(f'<div class="ss-core {size} {tone}">'
            '<img src="/app/static/assistant-core.png" alt="">'
            f'<div role="status">{escape(label)}</div>{heading}</div>')


def _history(turns, draft):
    messages = []
    for row in turns[-6:]:
        messages.extend([{"role": "user", "content": row["message"]},
                         {"role": "assistant", "content": row["answer"]}])
    if draft and draft["text"].strip():
        messages.append({"role": "assistant", "content": draft["text"]})
    return messages[-12:]


_LTR_RUN = re.compile(r"([ -~×÷±−≈≤≥∑π⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻₀-₉]+)")


def _bubble(text):
    message = "".join(technical(part) if i % 2 and part.strip() else escape(part)
                      for i, part in enumerate(_LTR_RUN.split(text)))
    return '<div class="ss-user">' + message + '</div>'


def _conversation(turns, *, key="assistant-transcript"):
    if not turns:
        return
    with st.container(key=key, height="content" if len(turns) == 1 else 320,
                      border=False, autoscroll=len(turns) > 1):
        for index, turn in enumerate(turns):
            st.html(_bubble(turn["message"]))
            with st.container(key=f"ss-reply-{key}-{index}", gap="xsmall"):
                st.html('<div class="ss-response"><strong>دستیار</strong></div>')
                render_message(turn["answer"])


def _proposal(attempt, thread, identity):
    draft = thread.get("draft")
    if not draft:
        return
    with st.container(key="assistant-proposal", gap="xsmall"):
        if draft.pop("refresh", False) or draft["id"] not in st.session_state:
            st.session_state[draft["id"]] = draft["text"]
        st.text_area("پیش‌نویس قابل ویرایش", key=draft["id"], max_chars=8000,
                     height=108, on_change=_edit, args=(draft,))
        automatic = st.toggle("انتخاب خودکار روش", value=True, key=f'auto-{draft["id"]}')
        with st.expander("بودجه، فایل‌های ورودی و بازبینی پیش از حل"):
            limit = st.number_input(
                "سقف ارزیابی تابع برای حل تطبیقی", min_value=1, max_value=1_000_000, value=6000,
                key=f'adaptive-limit-{draft["id"]}', disabled=not automatic,
                help="این سقف فقط برای مسائل غیرخطی سازگار است و روی حل مستقیم مسائل خطی و صحیح اعمال نمی‌شود.",
            )
            files = st.file_uploader("فایل‌های این اجرا", type=["csv", "tsv", "json", "xlsx", "txt", "md", "pdf"],
                                     max_upload_size=20, accept_multiple_files=True, key=f'files-{draft["id"]}')
            review = st.checkbox("بازبینی صورت‌بندی پیش از حل", key=f'review-{draft["id"]}')
        options = {"review_formulation": review}
        if automatic:
            options.update(configuration_policy="ela_de_v1", execution_policy="adaptive_v1",
                           adaptive_evaluation_limit=limit)
            count = f"{limit:,}".translate(str.maketrans("0123456789,", "۰۱۲۳۴۵۶۷۸۹٬"))
            st.caption(f"سقف حل تطبیقی {count} ارزیابی است. در صورت نیاز و با بودجهٔ کافی، دستیار می‌تواند تا ۵۰۰ "
                       "ارزیابی از همین سهم را به تحلیل ویژگی‌های مسئله (ELA) اختصاص دهد و دو پیکربندی تأییدشده "
                       "را با بودجهٔ برابر مقایسه کند.")
        else:
            st.caption("حل مستقیم بدون نمونه‌گیری و مقایسهٔ تطبیقی انجام می‌شود.")
        with st.container(horizontal=True, vertical_alignment="center"):
            start = st.button("شروع حل تازه" if identity else "شروع حل", key=f'start-{draft["id"]}',
                              type="primary", icon=":material/play_arrow:")
            if st.button("کنار گذاشتن پیش‌نویس", type="tertiary"):
                thread.pop("draft")
                st.rerun()

        if start:
            def created(new_id):
                thread.pop("draft")
                if not identity:
                    st.session_state.pop("assistant-thread-new")
                    st.session_state[f"assistant-thread-{new_id}"] = {
                        "turns": [], "preparation": thread["turns"], "id": str(uuid4()),
                    }
                select_conversation(new_id)

            _submit(attempt, st.session_state[draft["id"]], files, options, on_created=created)


def _edit(draft):
    draft["text"] = st.session_state[draft["id"]]


def _live(attempt, identity, current):
    """Refresh only the run. Typing, file selection and chat requests stay outside the timer."""
    @st.fragment(run_every=1.5 if current["status"] in POLL_STATES else None)
    def progress():
        job = attempt("GET", f"/agent/jobs/{identity}") if current["status"] in POLL_STATES else current
        if not job or job["job_id"] != identity:
            return
        status = job["status"]
        if status != current["status"]:
            st.rerun()
        key = f"agent-events-{identity}"
        state = event_rows(attempt, identity, st.session_state.get(key, (0, [])))
        st.session_state[key] = state
        workspace = job.get("workspace") or {}
        tone = {"queued": "working", "running": "working", "waiting_user": "attention",
                "waiting_review": "attention", "failed": "attention", "cancelled": "attention",
                "interrupted": "attention"}.get(status, "ready")
        if job.get("termination_reason") == "budget_exhausted":
            tone = "attention"
        _core(status_text(job), tone=tone)
        st.html(f'<h1 class="ss-job-title">{escape(_run_title(workspace, job))}</h1>')
        st.html(render_status(job, state[1]))
        if status == "waiting_review":
            _problem_view(attempt, identity, job, workspace)
        _controls(attempt, identity, job)
        if status in REPORT_STATES:
            report = attempt("GET", f"/agent/jobs/{identity}/report")
            if report and report["job_id"] == identity:
                from .agent import local_explanation
                if report.get("facts", {}).get("private_narrative"):
                    report = local_explanation(attempt, report)
                with st.expander("پاسخ ثبت‌شده", expanded=not bool(
                        st.session_state.get(f"assistant-thread-{identity}", {}).get("turns"))):
                    st.subheader(NARRATIVE_LABELS[report["narrative_origin"]])
                    with st.container(key=f"ss-reply-saved-{identity}", gap="xsmall"):
                        render_message(report["answer_markdown"])
        if st.button("گزارش و جزئیات اجرا" if status in REPORT_STATES else "جزئیات اجرا",
                     key=f"details-{identity}", icon=":material/description:"):
            _details(identity)
            st.rerun()

    progress()


def _ask(attempt, identity, thread, message, pending):
    history = _history(thread["turns"], thread.get("draft"))
    session = st.session_state.setdefault("agent-session", str(uuid4()))
    thread.pop("failed", None)
    # Show the message above the sticky input before the blocking request.
    # Only complete pairs enter history, and a rerun never resends pending text.
    pending.html('<div class="ss-pending">' + _bubble(message) +
                 '<div role="status">دستیار در حال پاسخ دادن است…</div></div>')
    result = attempt("POST", "/agent/assistant",
                     {"job_id": identity, "request_id": str(uuid4()), "message": message,
                      "history": history}, agent_session=session)
    if not result:
        thread["failed"] = message
        pending.html(_bubble(message))
        return
    thread["turns"].append({"message": message, "answer": result["answer"]})
    if result.get("problem"):
        draft = thread.setdefault("draft", {"id": str(uuid4())})
        draft.update(text=result["problem"], refresh=True)
    st.rerun()


def _prefill(key, message):
    st.session_state[key] = message


def _restore(key, thread):
    _prefill(key, thread.pop("failed"))


def assistant_workspace(attempt, open_connections):
    st.html(ASSISTANT_CSS)
    with st.container(horizontal=True, horizontal_alignment="distribute", key="assistant-toolbar"):
        if st.button("انتخاب اجرا", icon=":material/history:", key="assistant-select"):
            _choose(attempt)
        st.button("گفت‌وگوی تازه", icon=":material/add:", key="assistant-new", on_click=_new)
    target = st.query_params.get("assistant", "new")
    try:
        identity = str(UUID(target)) if target != "new" else None
    except ValueError:
        st.error("شناسهٔ اجرا معتبر نیست. از فهرست اجراها انتخاب کنید.")
        return
    st.session_state["assistant-job"] = identity
    thread = st.session_state.setdefault(f"assistant-thread-{identity or 'new'}", {"turns": [], "id": str(uuid4())})
    composer = f'ask-{thread["id"]}'
    idle = not identity and not thread["turns"]
    settings = attempt("GET", PROFILE_ROUTE)
    ready = bool(settings and settings.get("profile") and (settings.get("credential_status") or {}).get("available"))
    with st.container(key="assistant-body", gap="small"):
        current = None
        if identity:
            current = attempt("GET", f"/agent/jobs/{identity}")
            if not current or current.get("job_id") != identity:
                st.warning("اجرای انتخابی در دسترس نیست. از فهرست اجراها انتخاب کنید.")
                return
            _live(attempt, identity, current)
            if thread.get("preparation"):
                with st.expander("گفت‌وگو پیش از اجرا"):
                    _conversation(thread["preparation"], key="assistant-preparation")
        else:
            _core("آمادهٔ گفت‌وگو" if ready else "تنظیم مدل لازم است",
                  large=idle, tone="ready" if ready else "attention")
        _conversation(thread["turns"])
        if not ready:
            st.button("تنظیم اتصال مدل", on_click=open_connections, args=("llm",), icon=":material/settings:")
        if ready and (not current or current["status"] in REPORT_STATES):
            if not current and thread["turns"] and not thread.get("draft") and st.button(
                    "ساخت پیش‌نویس از پیام من", icon=":material/edit_note:", type="tertiary"):
                thread["draft"] = {"id": str(uuid4()), "text": thread["turns"][-1]["message"]}
                st.rerun()
            _proposal(attempt, thread, identity)
        prompt = "مسئله یا سؤالتان را بنویسید…" if not identity else "دربارهٔ این اجرا از دستیار بپرسید…"
        with st.container(key="assistant-composer", gap="xsmall"):
            pending = st.empty()
            message = st.chat_input(prompt, key=composer, max_chars=8000, disabled=not ready, submit_mode="disable")
        if message and message.strip() and ready:
            _ask(attempt, identity, thread, message.strip(), pending)
        elif thread.get("failed"):
            pending.html(_bubble(thread["failed"]))
        if thread.get("failed"):
            st.button("برگرداندن متن پیام", on_click=_restore, args=(composer, thread))
        if idle:
            with st.container(horizontal=True, horizontal_alignment="center", key="assistant-samples"):
                st.button("یک مثال بزن", icon=":material/lightbulb:", disabled=not ready,
                          on_click=_prefill, args=(composer, EXAMPLE))
                if st.button("بررسی اجرای قبلی", icon=":material/history:"):
                    _choose(attempt)
        elif ready:
            st.caption("پیام‌ها در همین نشست می‌مانند. هر پیام یک درخواست جدا از بودجهٔ حل به مدل می‌فرستد.")
