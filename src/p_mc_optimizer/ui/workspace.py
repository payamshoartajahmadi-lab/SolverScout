"""Navigation shared by the desktop sidebar and the narrow workspace menu."""

from __future__ import annotations

import streamlit as st

ASSISTANT = "assistant"
PROBLEM = "problem"
RUNS = "runs"
LIBRARY = "library"
SETTINGS = "settings"

_DESTINATIONS = (
    (ASSISTANT, "دستیار", ":material/chat_bubble:"),
    (PROBLEM, "اجرای دستی", ":material/play_arrow:"),
    (RUNS, "اجراهای من", ":material/layers:"),
    (LIBRARY, "منابع و ابزارها", ":material/menu_book:"),
    (SETTINGS, "تنظیمات", ":material/settings:"),
)


def navigate(page: str) -> None:
    st.session_state["workspace-page"] = page
    if page == ASSISTANT:
        st.query_params.pop("agent_job", None)
        st.query_params.pop("manual", None)
        st.query_params["assistant"] = st.session_state.get("assistant-job") or "new"
    elif page in {PROBLEM, RUNS}:
        st.query_params.pop("assistant", None)
        if page == PROBLEM:
            st.query_params["manual"] = "1"
        else:
            st.query_params.pop("manual", None)
    if page != SETTINGS:
        st.session_state.pop("connection-return", None)
        st.session_state.pop("connection-focus", None)


def select_conversation(identity: str | None) -> None:
    st.session_state["assistant-job"] = identity
    navigate(ASSISTANT)


def _select_destination(page: str) -> None:
    st.session_state["workspace-menu"] = False
    if page == PROBLEM:
        from p_mc_optimizer.ui.agent import reset_agent_draft

        reset_agent_draft()
    elif page == RUNS:
        st.session_state.pop("job_id", None)
        st.query_params.pop("agent_job", None)
    navigate(page)


def _links(surface: str, active: str) -> None:
    for page, label, icon in _DESTINATIONS:
        with st.container(key=f"{surface}-{'selected' if active == page else 'link'}-{page}"):
            st.button(
                label, key=f"{surface}-{page}", icon=icon, type="tertiary", width="stretch",
                on_click=_select_destination, args=(page,),
            )


def navigation() -> str:
    landing = PROBLEM if st.query_params.get("agent_job") or st.query_params.get("manual") else ASSISTANT
    active = st.session_state.setdefault("workspace-page", landing)
    with st.sidebar:
        with st.container(key="workbench-brand"):
            st.markdown("**SolverScout**")
        _links("desktop-nav", active)
    with st.container(key="mobile-navigation", horizontal=True, horizontal_alignment="distribute", vertical_alignment="center"):
        with st.popover("منو", icon=":material/menu:", key="workspace-menu", on_change="rerun") as menu:
            if menu.open:
                _links("mobile-nav", active)
        st.markdown("**SolverScout**")
    return active
