"""Verify that final-reference repair details reach the mocked model wire."""
import json

from p_mc_optimizer.agent import storage as db

from test_engine import checked, reply, result_of, setup, start, tool


def _feedback(body):
    content = next(message["content"] for message in reversed(body["messages"])
                   if (message["content"] or "").startswith("بازخورد قرارداد برنامه:"))
    return json.loads(content.split("\n", 1)[1])


def _final(source_refs):
    return reply(content={"kind": "final", "answer_type": "partial_result",
                          "answer_markdown": "داده‌ها خوانده شدند.", "source_refs": source_refs})


def test_input_file_as_source_has_actionable_feedback_and_retry(tmp_path):
    seen = []

    def model(body):
        seen.append(body)
        if len(seen) == 1:
            return reply(calls=[tool("csv", "read_data", {"artifact_ref": "input_1"})])
        artifact = result_of(body, "csv")["data"]["artifact_ref"]
        if len(seen) == 2:
            return _final([artifact])
        feedback = _feedback(body)
        assert feedback["code"] == "INVALID_REFERENCE"
        assert feedback["details"] == {
            "field_path": "source_refs[0]",
            "expected": ["source"],
            "repair_hint": "فقط source_ref ثبت‌شدهٔ خروجی search_sources را وارد کن. فایل ورودی از data_refs "
                           "صورت‌بندی و سوابق ابزار قابل پیگیری است. در این کار منبع پژوهشی ثبت نشده است. "
                           "source_refs را [] بگذار.",
            "allowed_refs": [],
            "allowed_refs_truncated": False,
        }
        assert artifact not in db.dump(feedback)
        return _final([])

    engine, client = setup(tmp_path, model)
    artifact = checked(client.post("/agent/artifacts", files={"file": ("input.csv", b"a,b\n1,2\n")}), 201)
    job = start(client, "فایل را بدون پژوهش بخوان.", upload_refs=[artifact["artifact_ref"]],
                search_allowed=False, budget_overrides={"model_calls": 3})
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer"
    assert report["final"]["source_refs"] == []
    assert report["usage"]["model_calls"] == len(seen) == 3
    assert report["usage"]["search_invocations"] == 0


def test_foreign_source_is_rejected_with_capped_same_job_suggestions(tmp_path):
    issued = []
    seen = []

    def model(body):
        seen.append(body)
        if len(seen) == 1:
            return _final([issued[0], foreign])
        feedback = _feedback(body)
        assert feedback["code"] == "INVALID_REFERENCE"
        assert feedback["details"]["field_path"] == "source_refs[1]"
        assert feedback["details"]["expected"] == ["source"]
        assert feedback["details"]["allowed_refs_truncated"] is True
        assert feedback["details"]["allowed_refs"] == list(reversed(issued[1:]))
        assert foreign not in db.dump(body["messages"])
        assert "foreign title" not in db.dump(body["messages"])
        return _final([issued[0]])

    engine, client = setup(tmp_path, model)
    other_job = start(client, "کار دیگر")
    checked(client.post(f"/agent/jobs/{other_job}/cancel"), 202)
    job = start(client, "فقط به منابع همین کار ارجاع بده.", budget_overrides={"model_calls": 2})
    with engine.repo.transaction() as conn:
        foreign = db.add_ref(conn, other_job, "source", {"title": "foreign title"})
        for index in range(11):
            issued.append(db.add_ref(conn, job, "source", {"title": f"local source {index}"}))
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer"
    assert report["final"]["source_refs"] == [issued[0]]
    assert report["usage"]["model_calls"] == len(seen) == 2
