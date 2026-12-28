"""Offline Streamlit interactions through the workspace's API boundary."""
import re
import sys

from streamlit.testing.v1 import AppTest


FIRST = "10000000-0000-4000-8000-000000000001"
SECOND = "10000000-0000-4000-8000-000000000002"


def _workspace():
    import streamlit as st

    from p_mc_optimizer.ui.agent import agent_history_page, agent_page, reset_agent_draft

    first = "10000000-0000-4000-8000-000000000001"
    second = "10000000-0000-4000-8000-000000000002"

    def attempt(method, route, data=None, **kwargs):
        if route == "/agent/health":
            return {"profile": {"model": "offline-fixture", "available": True},
                    "tool_calling": {"status": "not_tested"},
                    "capabilities": {"runtime": {"available": True, "backend": "local_process"}, "items": []}}
        if route == "/agent/settings/compute":
            return {"backend": "local_process"}
        if route == "/agent/sources":
            return {"source_policy": {"source_ids": []}}
        if route == "/agent/jobs" and method == "POST":
            st.session_state["submitted"] = [*st.session_state.get("submitted", []), data]
            return {"job_id": first}
        if route == "/agent/jobs":
            return {"jobs": [{"job_id": first, "title": "اجرای سه‌متغیره", "status": "waiting_review"},
                             {"job_id": second, "title": "اجرای قبلی", "status": "waiting_user"}]}
        identity = route.split("/")[3]
        assert identity in {first, second}, route
        if "/events?" in route:
            cursor = int(route.split("=")[-1])
            recorded = [(2, "queued"), (5, "formulation_review_requested")] if identity == first else [(9, "queued")]
            fresh = [(seq, kind) for seq, kind in recorded if seq > cursor]
            return {"events": [{"sequence": seq, "type": kind} for seq, kind in fresh[:1]],
                    "has_more": len(fresh) > 1}
        assert method == "GET" and route == f"/agent/jobs/{identity}"
        mine = identity == first
        variables = ("x1", "x2", "x3") if mine else ("y1", "y2")
        problem_ref = "three-variable-model" if mine else "other-model"
        row = {"ref": problem_ref, "revision": 1, "origin": "review_proposal" if mine else "tool_input",
               "problem": {"variables": [{"name": name, "type": "real", "lower": -10.0, "upper": 10.0}
                                         for name in variables],
                           "objectives": [{"name": "f", "sense": "minimize",
                                           "expression": "(x1-3)**2 + (x2+2)**2 + (x3-5)**2" if mine else "y1+y2"}]}}
        if mine:
            row["problem"]["title"] = "تابع سه‌متغیرهٔ استاد"
        pending = {"review_id": "review-id", "problem_ref": problem_ref, "problem_sha256": "digest"} if mine else None
        text = st.session_state["submitted"][0]["message"] if mine else "متن اجرای قدیمی"
        return {"job_id": identity, "status": "waiting_review" if mine else "waiting_user", "messages": [],
                "review": {"pending": pending}, "usage": {"model_calls": 1},
                "workspace": {"title": "اجرای سه‌متغیره" if mine else "اجرای قبلی", "model": "offline-fixture",
                              "submitted": {"text": text}, "active_problem_ref": problem_ref, "formulations": [row]}}

    st.button("پیش‌نویس تازه", on_click=reset_agent_draft)
    if st.toggle("نمایش تاریخچه"):
        agent_history_page(attempt)
    else:
        agent_page(attempt, lambda *_: None, lambda: None)


def _button(app, label):
    return next(button for button in app.button if button.label == label)


def _rendered_variables(app):
    table = next(element.proto.body for element in app.get("html")
                 if '<table class="agent-record-table">' in element.proto.body)
    return re.findall(r"<tr><td><bdi>(x[123]|y[12])</bdi>", table)


def test_draft_submission_history_and_cursor_are_bound_to_the_run(monkeypatch):
    monkeypatch.setitem(sys.modules, "__main__", sys.modules["__main__"])
    app = AppTest.from_function(_workspace).run()
    assert not app.exception and app.text_area[0].value == ""
    _button(app, "ورود نمونهٔ سه‌متغیره").click().run()
    assert "(x3-5)**2" in app.text_area[0].value
    app.text_area[0].input("متن دقیق مسئلهٔ تازه")
    next(box for box in app.checkbox if box.label == "بازبینی صورت‌بندی پیش از حل").check()
    _button(app, "شروع حل").click().run()
    assert not app.exception and app.query_params["agent_job"] == FIRST
    assert len(app.session_state["submitted"]) == 1
    assert app.session_state["submitted"][0]["message"] == "متن دقیق مسئلهٔ تازه"
    assert app.session_state["submitted"][0]["review_formulation"] is True
    assert app.title[0].value == "تابع سه‌متغیرهٔ استاد"
    assert _rendered_variables(app) == ["x1", "x2", "x3"]
    assert _button(app, "مدل درست است؛ اجرا کن")
    app.run()
    assert [row["sequence"] for row in app.session_state[f"agent-events-{FIRST}"][1]] == [2, 5]

    app.toggle[0].set_value(True).run()
    _button(app, "بازگشت به اجراهای من").click().run()
    app.selectbox[0].select(SECOND).run()
    _button(app, "مشاهدهٔ اجرا").click().run()
    assert not app.exception and app.query_params["agent_job"] == SECOND
    assert app.title[0].value == "اجرای قبلی"
    assert _rendered_variables(app) == ["y1", "y2"]
    assert [row["sequence"] for row in app.session_state[f"agent-events-{SECOND}"][1]] == [9]
    assert len(app.session_state["submitted"]) == 1

    _button(app, "پیش‌نویس تازه").click()
    app.toggle[0].set_value(False).run()
    assert not app.exception and "agent_job" not in app.query_params
    assert app.text_area[0].value == ""
