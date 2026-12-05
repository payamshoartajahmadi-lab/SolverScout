"""Verify that the readable workspace and downloadable report bind to the same job."""
from hashlib import sha256

from p_mc_optimizer.agent import storage as db

from test_engine import QUADRATIC, checked, reply, result_of, setup, start, tool


THREE_VARIABLES = {
    "title": "کمینه‌سازی سه‌متغیره",
    "variables": [{"name": f"x{i}", "type": "real", "lower": -10, "upper": 10} for i in range(1, 4)],
    "objectives": [{"name": "f", "sense": "minimize", "expression": "(x1-3)**2 + (x2+2)**2 + (x3-5)**2"}],
}


def test_workspace_binds_submission_formulation_and_verification_across_two_jobs(tmp_path, monkeypatch):
    seen = []
    older_message = "مسئلهٔ قبلی با متغیر x"
    fresh_message = (
        "مسئلهٔ تازه را کمینه کن.\n(x1-3)**2 + (x2+2)**2 + (x3-5)**2\n"
        "سه متغیر حقیقی در بازهٔ [-10,10]\n<script>ignored</script>"
    )

    def model(body):
        seen.append(body)
        if len(seen) in {1, 4}:
            problem = QUADRATIC if len(seen) == 1 else THREE_VARIABLES
            return reply(calls=[tool("s", "run_solver", {"problem": problem, "solver_id": "scipy.minimize.slsqp"})])
        run = result_of(body, "s")["data"]
        if len(seen) in {2, 5}:
            return reply(calls=[tool("v", "verify_solution", {"target_ref": run["run_ref"],
                                                              "problem_ref": run["problem_ref"]})])
        verification = result_of(body, "v")["data"]
        return reply(content={"kind": "final", "answer_type": "computed_result",
                              "answer_markdown": "جواب بررسی شد.", "problem_ref": run["problem_ref"],
                              "result_refs": [run["run_ref"]], "verification_refs": [verification["verification_ref"]]})

    engine, client = setup(tmp_path, model)
    historical = start(client, older_message)
    assert engine.run_one()
    data = b"symbol,value\na,1\n"
    upload = checked(client.post("/agent/artifacts", files={"file": ("fresh.csv", data)}), 201)
    fresh = start(client, fresh_message, upload_refs=[upload["artifact_ref"]])
    fresh_view = checked(client.get(f"/agent/jobs/{fresh}"))
    assert fresh_view["workspace"]["submitted"]["text"] == fresh_message
    assert fresh_view["workspace"]["formulations"] == []
    assert fresh_view["workspace"]["active_problem_ref"] is None
    assert fresh_view["usage"]["model_calls"] == 0
    assert engine.run_one()

    old_view = checked(client.get(f"/agent/jobs/{historical}"))
    fresh_view = checked(client.get(f"/agent/jobs/{fresh}"))
    report = checked(client.get(f"/agent/jobs/{fresh}/report"))
    facts = report["facts"]
    workspace = fresh_view["workspace"]
    assert workspace["submitted"]["text"] == fresh_message
    assert old_view["workspace"]["submitted"]["text"] == older_message
    assert old_view["workspace"]["active_problem_ref"] != workspace["active_problem_ref"]
    assert workspace == facts["workspace"]
    assert workspace["submitted"]["files"] == [{
        "alias": "input_1", "filename": "fresh.csv", "artifact_ref": upload["artifact_ref"],
        "size_bytes": len(data), "snapshot_sha256": sha256(data).hexdigest(),
    }]
    revision, = workspace["formulations"]
    assert revision["origin"] == "tool_input" and revision["registered_at"]
    assert revision["ref"] == workspace["active_problem_ref"] == facts["selected"]["candidate"]["problem_ref"]
    assert revision["problem"]["objectives"] == THREE_VARIABLES["objectives"]
    assert [row["name"] for row in revision["problem"]["variables"]] == ["x1", "x2", "x3"]
    assert facts["selected"]["check"]["status"] == "verified_feasible"
    assert facts["events"][-1]["reason"] == "final_answer"

    events = checked(client.get(f"/agent/jobs/{fresh}/events"))["events"]
    solves = [event for event in events if event.get("tool") == "run_solver"]
    assert [event["type"] for event in solves] == ["tool_started", "tool_finished"]
    assert solves[0]["invocation"]["result"] is None
    assert solves[0]["invocation"]["arguments"]["problem"] == THREE_VARIABLES
    assert solves[1]["invocation"]["result"]["data"]["problem_ref"] == revision["ref"]
    assert solves[1]["duration_seconds"] > 0
    assert "storage_name" not in db.dump(workspace)

    def unexpected_execution(*args, **kwargs):
        raise AssertionError("Reading a workspace report triggered a solve")

    monkeypatch.setattr(engine.executor, "run", unexpected_execution)
    html = checked_html(client, fresh)
    assert older_message not in html and fresh_message.splitlines()[0] in html
    assert "<h3>متغیرها (3)</h3>" in html and THREE_VARIABLES["objectives"][0]["expression"] in html
    assert "&lt;script&gt;ignored&lt;/script&gt;" in html and "<script>" not in html
    assert "بازمحاسبهٔ تابع هدف" in html and "گزارش نهایی آماده شد" in html
    assert checked(client.get(f"/agent/jobs/{fresh}/report")) == report
    assert len(seen) == 6 and not engine.run_one()

    # Replay a historical report that predates workspace/events. The endpoint
    # reads only this job's original rows and leaves its stored report unchanged.
    with engine.repo.transaction() as conn:
        old_job = db.get_job(conn, historical)
        archived = old_job["report"]
        archived["facts"].pop("workspace")
        archived["facts"].pop("events")
        db.update_job(conn, old_job)
    html = checked_html(client, historical)
    assert older_message in html and fresh_message.splitlines()[0] not in html
    assert checked(client.get(f"/agent/jobs/{historical}/report")) == archived
    assert len(seen) == 6 and not engine.run_one()


def test_event_cursor_covers_more_than_one_api_page_without_leaks_or_duplicates(tmp_path):
    def model(body):
        raise AssertionError("Reading events called the model")

    engine, client = setup(tmp_path, model)
    current = start(client, "تاریخچهٔ همین کار")
    other = start(client, "تاریخچهٔ کار دیگر")
    with engine.repo.transaction() as conn:
        for index in range(530):
            db.event(conn, current, "fixture", index=index)
            db.event(conn, other, "fixture_other", index=index)
    next_cursor = 0
    seen = []
    while True:
        page = checked(client.get(f"/agent/jobs/{current}/events?after_seq={next_cursor}&limit=500"))
        seen.extend(page["events"])
        assert page["next_after_seq"] > next_cursor
        next_cursor = page["next_after_seq"]
        if not page["has_more"]:
            break
    assert len(seen) == 531
    sequences = [event["sequence"] for event in seen]
    assert sequences == sorted(set(sequences))
    assert [event["index"] for event in seen if event["type"] == "fixture"] == list(range(530))
    assert not any(event["type"] == "fixture_other" for event in seen)
    assert checked(client.get(f"/agent/jobs/{current}/events?after_seq={next_cursor}")) == {
        "events": [], "has_more": False, "next_after_seq": next_cursor,
    }


def checked_html(client, job):
    response = client.get(f"/agent/jobs/{job}/report?format=html")
    assert response.status_code == 200
    return response.text
