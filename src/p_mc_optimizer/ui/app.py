"""Persian Streamlit client. All state mutations go through the local API."""

from __future__ import annotations

import os

import httpx
import streamlit as st

from p_mc_optimizer.ui.catalog import catalog_page
from p_mc_optimizer.ui.connections import connections_page, model_settings
from p_mc_optimizer.ui.executions import executions_page
from p_mc_optimizer.ui.library import library_page
from p_mc_optimizer.ui.research import research
from p_mc_optimizer.ui.results import report_panel
from p_mc_optimizer.ui.theme import UI_CSS
from p_mc_optimizer.ui.web_research import source_settings
from p_mc_optimizer.ui.wizard import reset_wizard, wizard
from p_mc_optimizer.ui.workspace import ASSISTANT, LIBRARY, PROBLEM, RUNS, SETTINGS, navigate, navigation


class ApiFailure(Exception):
    pass


def call(method, route, data=None, *, idempotency_key=None, files=None, agent_session=None):
    headers = {"X-PMC-Internal-Token": os.environ["PMC_INTERNAL_TOKEN"]}
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    if agent_session:
        headers["X-PMC-Agent-Session"] = agent_session
    args = {"json": data} if data is not None else {}
    if files:
        args["files"] = files
    try:
        with httpx.Client(base_url=os.environ["PMC_API_URL"], trust_env=False, timeout=315) as client:
            reply = client.request(method, route, headers=headers, **args)
    except httpx.HTTPError:
        raise ApiFailure("ارتباط با سرویس محلی برقرار نشد.") from None
    if reply.is_error:
        try:
            body = reply.json()
            error = body.get("detail", body)
            raise ApiFailure(f"{error.get('error_code', '')} · {error.get('message_fa', 'درخواست پذیرفته نشد.')}")
        except (ValueError, AttributeError):
            raise ApiFailure("سرویس محلی پاسخ معتبر نداد.") from None
    return reply.content if route.startswith("/artifacts/") else reply.json()


def attempt(method, route, data=None, **kwargs):
    try:
        return call(method, route, data, **kwargs)
    except ApiFailure as error:
        st.error(str(error))
        return None


def open_problem(problem=None):
    reset_wizard(problem)
    st.query_params.pop("agent_job", None)
    st.session_state["agent-engine-choice"] = "گردش‌کار قبلی"
    navigate(PROBLEM)


def open_library():
    navigate(LIBRARY)


def open_connections(focus):
    st.session_state["connection-return"] = st.session_state.get("workspace-page", PROBLEM)
    st.session_state["connection-focus"] = focus
    navigate(SETTINGS)


def return_from_connections():
    navigate(st.session_state.get("connection-return", PROBLEM))


def open_execution(job_id):
    st.query_params.pop("agent_job", None)
    st.session_state.job_id = job_id
    st.session_state.pop("run-problem-summary", None)
    navigate(RUNS)
    st.rerun()


def show_report(job_id, job):
    report_panel(attempt, job_id, job, open_problem,
                 load_artifact=lambda artifact_id: call("GET", f"/artifacts/{artifact_id}"))


def library():
    st.title("منابع و ابزارها")
    st.caption("منابع مجاز جست‌وجو و روش‌هایی را که این محیط می‌تواند اجرا کند بررسی کنید.")
    documents, sources, catalog, experiments = st.tabs(
        ["کتابخانهٔ منابع", "مجوز منابع", "الگوریتم‌ها", "آزمایش پژوهشی"],
        key="library-tab", on_change="rerun",
    )
    if documents.open:
        with documents:
            library_page(attempt)
    if sources.open:
        with sources:
            source_settings(attempt)
    if catalog.open:
        with catalog:
            catalog_page(attempt)
    if experiments.open:
        with experiments:
            research(attempt, open_execution=open_execution)


def connections():
    connections_page(
        attempt,
        on_back=return_from_connections if st.session_state.get("connection-return") else None,
        focus=st.session_state.get("connection-focus"),
    )


@st.cache_data(ttl=15, show_spinner=False)
def read_runtime(api_url):
    return call("GET", "/runtime")


def runtime_notice():
    url = os.environ.get("PMC_API_URL")
    if not url:
        return
    try:
        status = read_runtime(url)
    except ApiFailure:
        return
    if status.get("drift") == "changed":
        st.warning("فایل‌های برنامه تغییر کرده‌اند. برای استفاده از نسخهٔ تازه، برنامه را دوباره اجرا کنید.")
        with st.expander("جزئیات نسخهٔ در حال اجرا"):
            st.text("RUNTIME_RESTART_REQUIRED")
            st.json(status, expanded=False)


def assistant_page():
    from p_mc_optimizer.ui.assistant import assistant_workspace

    assistant_workspace(attempt, open_connections)


def problem_page():
    from p_mc_optimizer.ui.agent import agent_page

    active_agent_job = st.query_params.get("agent_job")
    mode = st.session_state.get("agent-engine-choice", "عامل با ابزارها")
    if not active_agent_job and mode == "گردش‌کار قبلی":
        wizard(attempt, open_execution, open_connections, open_library)
    else:
        agent_page(attempt, open_connections, open_library)
    if not active_agent_job:
        with st.expander("پیشرفته · مسیر حل"):
            st.radio("مسیر حل", ["عامل با ابزارها", "گردش‌کار قبلی"], horizontal=True, key="agent-engine-choice")


def run_history():
    from p_mc_optimizer.ui.agent import agent_history_page

    def legacy():
        executions_page(attempt, open_problem, model_settings, show_report)

    if st.session_state.get("job_id"):
        legacy()
    else:
        agent_history_page(attempt, show_legacy=legacy)


def main():
    st.set_page_config(page_title="SolverScout Agent — University Demo", layout="wide", initial_sidebar_state="expanded")
    st.html(UI_CSS)
    runtime_notice()
    pages = {
        ASSISTANT: assistant_page,
        PROBLEM: problem_page,
        RUNS: run_history,
        LIBRARY: library,
        SETTINGS: connections,
    }
    pages[navigation()]()


if __name__ == "__main__":
    main()
