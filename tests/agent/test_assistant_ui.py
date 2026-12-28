"""Offline Streamlit acceptance tests. No provider, worker or user data needed."""
from streamlit.testing.v1 import AppTest

from test_agent_workspace_ui import FIRST, SECOND, _button


def _app():
    import streamlit as st
    from p_mc_optimizer.ui.assistant import assistant_workspace
    from p_mc_optimizer.ui.workspace import ASSISTANT, navigation

    first = "10000000-0000-4000-8000-000000000001"
    second = "10000000-0000-4000-8000-000000000002"
    state = st.session_state
    state.setdefault("posts", [])

    def attempt(method, route, data=None, **options):
        if route == "/settings/llm/profile":
            return {"profile": {"model": "offline"}, "credential_status": {"available": not state.get("missing")}}
        if method == "POST":
            state.posts.append((route, data, options))
            if route == "/agent/assistant":
                if data["message"] == "خطا":
                    st.error("عدم دسترسی")
                    return None
                if data["job_id"]:
                    return {"answer": "فقط اجرای فعلی", "problem": None}
                if data["message"] == "کران بالا را ۴ بگیر":
                    return {"answer": "پیش‌نویس تازه آماده است.", "problem": "تابع x**2 را در [2,4] کمینه کن."}
                return {"answer": "بررسی کنید. <script>alert('unsafe')</script>",
                        "problem": "تابع x**2 را در [0,5] کمینه کن."}
            if route == "/agent/jobs":
                state["job-status"] = "running"
                return {"job_id": first}
            if route.endswith("/messages") or route.endswith("/review"):
                state["job-status"] = "queued"
                return {"status": "queued"}
            if route.endswith("/cancel"):
                state["job-status"] = "cancelled"
                return {"status": "cancelled"}
            raise AssertionError(route)
        if route == "/agent/jobs":
            return {"jobs": [{"job_id": first, "status": "completed", "title": "یک"},
                             {"job_id": second, "status": "failed", "title": "دو"}]}
        job = route.split("/")[3]
        assert job in {first, second}
        if "/events?" in route:
            return {"events": [{"sequence": 1, "type": "queued"}] if route.endswith("=0") else []}
        if route.endswith("/report"):
            return {"job_id": job, "answer_markdown": "گزارش ذخیره شد.", "narrative_origin": "llm"}
        return {"job_id": job, "status": state.get("job-status", "completed"),
                "workspace": {"title": "درخواست", "formulations": [
                    {"ref": "form", "revision": 1, "problem": {"title": "مسئله"}}]},
                "messages": [], "usage": {"tool_invocations": 2},
                "question": {"message_fa": "کران؟", "questions": [{"text_fa": "حد بالا؟"}]},
                "review": {"pending": {"problem_ref": "form", "review_id": "id",
                                       "revision": 1, "problem_sha256": "hash"}}}

    active = navigation()
    if active == ASSISTANT:
        assistant_workspace(attempt, lambda _: None)
    else:
        st.text(active)


def ui(**params):
    app = AppTest.from_function(_app)
    app.query_params.update(params)
    return app.run()


def _send(app, message):
    app.chat_input[0].set_value(message).run()
    assert not app.exception


def test_conversation_edit_start_and_followup_are_explicit_and_scoped():
    app = ui()
    assert not app.exception and not app.session_state.posts
    _button(app, "یک مثال بزن").click().run()
    assert not app.session_state.posts
    _send(app, "لطفاً حل کن <img src=x>")
    assert [r for r, *_ in app.session_state.posts] == ["/agent/assistant"]
    html = "".join(el.proto.body for el in app.get("html"))
    assert "<img src=x>" not in html and "<script>" not in html
    assert "x**2" in app.text_area[0].value
    assert app.toggle[0].value and app.number_input[0].value == 6000
    assert "۶٬۰۰۰" in app.caption[0].value and "۵۰۰" in app.caption[0].value
    edited = "تابع x**2 را فقط در [2,3] کمینه کن."
    app.text_area[0].input(edited).run()
    next(box for box in app.checkbox if box.label == "بازبینی صورت‌بندی پیش از حل").check()
    _button(app, "شروع حل").click().run()
    assert not app.exception and app.query_params["assistant"] == FIRST
    chat, run = app.session_state.posts
    assert run[0] == "/agent/jobs" and run[1] == {
        "message": edited, "review_formulation": True, "upload_refs": [],
        "configuration_policy": "ela_de_v1", "execution_policy": "adaptive_v1", "adaptive_evaluation_limit": 6000,
    }
    assert chat[2]["agent_session"] == run[2]["agent_session"]
    app.run()
    assert len(app.session_state.posts) == 2
    app.session_state["job-status"] = "completed"
    app.run()
    assert any("گزارش ذخیره شد" in el.proto.body for el in app.get("html"))
    _send(app, "دلیل روش؟")
    route, payload, _ = app.session_state.posts[-1]
    assert route == "/agent/assistant" and payload["job_id"] == FIRST and payload["history"] == []
    _send(app, "بیشتر بگو")
    assert app.session_state.posts[-1][1]["history"][-1]["content"] == "فقط اجرای فعلی"
    assert sum(r == "/agent/jobs" for r, *_ in app.session_state.posts) == 1
    _button(app, "گفت‌وگوی تازه").click().run()
    _send(app, "مسئلهٔ دوم")
    assert app.session_state.posts[-1][1]["history"] == [] and app.session_state.posts[-1][1]["job_id"] is None


def test_adaptive_ceiling_follows_draft_revision_and_resets_for_next_job():
    app = ui()
    _send(app, "مسئله را آماده کن")
    field = app.number_input[0]
    assert field.min == 1 and field.max == 1_000_000
    field.set_value(4321).run()
    _send(app, "کران بالا را ۴ بگیر")
    assert app.number_input[0].value == 4321 and "۴٬۳۲۱" in app.caption[0].value
    assert [r for r, *_ in app.session_state.posts] == ["/agent/assistant"] * 2
    _button(app, "شروع حل").click().run()
    assert not app.exception
    _, payload, _ = app.session_state.posts[-1]
    assert "[2,4]" in payload["message"] and payload["adaptive_evaluation_limit"] == 4321
    assert "budget_overrides" not in payload
    _button(app, "گفت‌وگوی تازه").click().run()
    _send(app, "مسئلهٔ بعدی")
    assert app.number_input[0].value == 6000


def test_opt_out_preserves_direct_request_without_adaptive_budget():
    app = ui()
    _send(app, "مسئله را آماده کن")
    app.number_input[0].set_value(1234).run()
    app.toggle[0].set_value(False).run()
    assert app.number_input[0].disabled
    message = app.text_area[0].value
    _button(app, "شروع حل").click().run()
    assert not app.exception
    chat, run = app.session_state.posts
    assert chat[0] == "/agent/assistant"
    assert run[0] == "/agent/jobs" and run[1] == {"message": message, "review_formulation": False, "upload_refs": []}


def test_manual_and_saved_job_routes_remain_available():
    app = ui(agent_job=FIRST)
    assert app.text[0].value == "problem"
    app = ui()
    app.button(key="desktop-nav-problem").click().run()
    assert app.text[0].value == "problem"
    assert not app.session_state.posts
    app = ui(assistant=SECOND)
    _button(app, "گزارش و جزئیات اجرا").click().run()
    assert app.query_params["agent_job"] == SECOND and "assistant" not in app.query_params
    assert app.text[0].value == "runs" and not app.session_state.posts


def test_draft_edit_reaches_chat_and_revision_keeps_review_option_without_starting():
    app = ui()
    _send(app, "مسئله را آماده کن")
    app.text_area[0].input("تابع x**2 را در [2,5] کمینه کن.").run()
    app.checkbox[0].check().run()
    _send(app, "کران بالا را ۴ بگیر")
    assert "[2,5]" in app.session_state.posts[-1][1]["history"][-1]["content"]
    assert "[2,4]" in app.text_area[0].value and app.checkbox[0].value
    _button(app, "کنار گذاشتن پیش‌نویس").click().run()
    assert not app.text_area and not app.exception
    _button(app, "ساخت پیش‌نویس از پیام من").click().run()
    assert app.text_area[0].value == "کران بالا را ۴ بگیر"
    assert [r for r, *_ in app.session_state.posts] == ["/agent/assistant"] * 2


def test_waiting_answer_review_and_cancel_target_same_run():
    app = ui(assistant=FIRST)
    app.session_state["job-status"] = "waiting_user"
    app.run()
    app.text_area[0].input("۵")
    _button(app, "ثبت پاسخ و ادامه").click().run()
    assert app.session_state.posts[-1][0] == f"/agent/jobs/{FIRST}/messages"
    assert app.session_state.posts[-1][1]["message"] == "۵"
    app.session_state["job-status"] = "waiting_review"
    app.run()
    _button(app, "مدل درست است؛ اجرا کن").click().run()
    assert app.session_state.posts[-1][:2] == (f"/agent/jobs/{FIRST}/review", {
        "problem_ref": "form", "problem_sha256": "hash", "review_id": "id", "revision": 1, "decision": "approve"})
    _button(app, "توقف اجرا").click().run()
    assert [route.rsplit("/", 1)[1] for route, *_ in app.session_state.posts] == ["messages", "review", "cancel"]
    assert app.query_params["assistant"] == FIRST and not app.exception


def test_unavailable_connection_and_failures_never_automatically_resend():
    app = ui()
    app.session_state["missing"] = True
    app.run()
    assert app.chat_input[0].disabled and _button(app, "تنظیم اتصال مدل")
    assert not app.session_state.posts
    app.session_state["missing"] = False
    app.run()
    _send(app, "خطا")
    assert any('class="ss-user">خطا</div>' in e.proto.body for e in app.get("html"))
    assert not any('class="ss-pending"' in e.proto.body for e in app.get("html"))
    app.run()
    assert any('class="ss-user">خطا</div>' in e.proto.body for e in app.get("html"))
    _button(app, "برگرداندن متن پیام").click().run()
    assert len(app.session_state.posts) == 1 and not app.exception


def test_message_visible_before_dispatch_and_only_one_turn_after(monkeypatch):
    from p_mc_optimizer.ui import assistant

    pending = []
    thread = {"turns": []}
    message = "سؤال من <script>bad</script>"

    class Slot:
        def html(self, body):
            pending.append(body)

    def attempt(method, route, payload, **kwargs):
        assert method == "POST" and route == "/agent/assistant"
        assert len(pending) == 1 and "سؤال من" in pending[0] and "<script>" not in pending[0]
        assert 'role="status"' in pending[0] and "در حال پاسخ" in pending[0]
        assert payload["history"] == [] and payload["message"] == message and not thread["turns"]
        return {"answer": "پاسخ"}

    monkeypatch.setattr(assistant.st, "session_state", {})
    monkeypatch.setattr(assistant.st, "rerun", lambda: None)
    assistant._ask(attempt, FIRST, thread, message, Slot())
    assert thread == {"turns": [{"message": message, "answer": "پاسخ"}]}


def test_one_bubble_after_reply_and_no_resend_on_rerun():
    app = ui(assistant=FIRST)
    _send(app, "علت خطا چه بود؟")
    app.run()
    html = "".join(el.proto.body for el in app.get("html"))
    assert html.count('class="ss-user"') == 1 and 'class="ss-pending"' not in html
    assert len(app.session_state.posts) == 1 and not app.exception


def test_invalid_job_link_fails_closed():
    app = ui(assistant="bad")
    assert app.error and not app.chat_input and not app.session_state.posts
