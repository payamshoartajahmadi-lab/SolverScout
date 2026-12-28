"""The final model narrative leads the result views and is replayed without new calls."""
import json

import pytest
from streamlit.testing.v1 import AppTest

from p_mc_optimizer.agent.report import render_answer_markdown, report_markdown
from p_mc_optimizer.agent.storage import dump
from test_engine import checked, reply, setup, start


NARRATIVE = (
    "مسئله دربارهٔ مفهوم بهینه‌سازی است. تابع هدف معیار مقایسهٔ جواب‌های مجاز را مشخص می‌کند.\n\n"
    "برای این توضیح مفهومی محاسبهٔ عددی انجام نشده است."
)


@pytest.fixture
def saved_report(tmp_path):
    sends = []

    def provider(request):
        sends.append(request)
        system = request["messages"][0]["content"]
        assert "به فارسی روان و با لحن خنثی و علمی" in system
        assert "اگر مقایسه اجرا نشده، برتری تجربی ادعا نکن" in system
        assert "شمار مشاهده‌شده را به‌عنوان شمار کل معرفی نکن" in system
        return reply(content={"kind": "final", "answer_type": "conceptual", "answer_markdown": NARRATIVE})

    engine, client = setup(tmp_path / "workspace", provider)
    job = start(client, "مفهوم تابع هدف را توضیح بده.")
    assert engine.run_one()
    assert not engine.run_one()
    assert len(sends) == 1
    route = f"/agent/jobs/{job}"
    report = checked(client.get(route + "/report"))
    html = client.get(route + "/report?format=html").text
    with engine.repo.connect() as conn:
        original = conn.execute("SELECT document FROM agent_jobs WHERE id=?", (job,)).fetchone()[0]

    assert report["narrative_origin"] == "llm"
    assert report["answer_markdown"] == report["final"]["answer_markdown"] == NARRATIVE
    assert report["usage"]["model_call_records"] == 1
    assert report["usage"]["tool_invocations"] == report["usage"]["live_api_attempts"] == 0
    assert html.index("<h2>توضیح کلی مدل</h2>") < html.index("<h2>صورت‌بندی ریاضی</h2>")
    text = render_answer_markdown(NARRATIVE)
    assert html.count(text) == 1
    assert report_markdown(report).startswith("# گزارش SolverScout\n\n" + NARRATIVE)
    assert checked(client.get(route + "/report")) == report
    assert client.get(route + "/report?format=html").text == html
    assert len(sends) == 1

    current = checked(client.get(route))
    archive = tmp_path / "saved.json"
    archive.write_text(json.dumps({"job": current, "report": report}, ensure_ascii=False))
    yield archive, report

    with engine.repo.connect() as conn:
        assert conn.execute("SELECT document FROM agent_jobs WHERE id=?", (job,)).fetchone()[0] == original
    assert len(sends) == 1


def test_completed_job_opens_on_model_summary(saved_report):
    archive, report = saved_report
    source = f"""
import json
from pathlib import Path
import streamlit as st
from p_mc_optimizer.ui.agent import show_job
saved = json.loads(Path({str(archive)!r}).read_text())
job = saved["job"]
identity = job["job_id"]

def attempt(method, route, **kwargs):
    assert method == "GET"
    if route == f"/agent/jobs/{{identity}}":
        return job
    if route == f"/agent/jobs/{{identity}}/report":
        return saved["report"]
    if "/events?" in route:
        return {{"events": []}}
    raise AssertionError(route)

show_job(attempt, identity, job)
"""
    app = AppTest.from_string(source).run()
    assert not app.exception
    assert app.session_state[f"agent-tabs-{report['job_id']}-report"] == "گزارش"
    assert "توضیح کلی مدل" in [element.value for element in app.subheader]
    text = render_answer_markdown(NARRATIVE, native_math=False)
    assert [element.proto.body for element in app.get("html")].count(text.strip()) == 1
    assert len(app.get("download_button")) == 3
    app.run()
    assert not app.exception


@pytest.mark.parametrize("origin", ["llm", "deterministic_fallback"])
def test_summary_in_answer_view_preserves_text_and_origin(saved_report, tmp_path, origin):
    _, report = saved_report
    if origin == "deterministic_fallback":
        report = {**report, "narrative_origin": origin, "answer_markdown": "اجرا بدون پاسخ معتبر مدل پایان یافت.",
                  "final": None}
    original = dump(report)
    archive = tmp_path / "answer.json"
    archive.write_text(original)
    app = AppTest.from_string(
        "import json\nfrom pathlib import Path\nfrom p_mc_optimizer.ui.agent_views import answer_view\n"
        f"answer_view(json.loads(Path({str(archive)!r}).read_text()))\n"
    ).run()
    assert not app.exception
    headings = [element.value for element in app.subheader]
    assert headings[:2] == [
        "توضیح کلی مدل" if origin == "llm" else "خلاصهٔ خودکار اجرا", "جواب و شواهد بررسی"
    ]
    text = render_answer_markdown(report["answer_markdown"], native_math=False)
    assert [element.proto.body for element in app.get("html")].count(text.strip()) == 1
    assert dump(report) == original
