"""A live decision summary must not restore scores withheld by the paired result."""
import json

import pytest

from p_mc_optimizer.agent import adaptive_execution as ae, paired_comparison, storage as db
from test_a3_admission import _admit, _finish, pair_db  # noqa: F401


@pytest.mark.parametrize("mutation", [
    "none", "route", "usage", "missing_request", "wrong_request", "short", "call_id", "wrong_tool",
])
def test_pair_summary_matches_admitted_evidence(pair_db, mutation):
    conn, job, _, _, pair = pair_db
    job_id = job["job_id"]
    native = db.messages(conn, job_id)[0]["tool_calls"]
    calls = paired_comparison.expand(dict(job, pending_comparison_sha256=pair["request_sha256"]), native)
    _finish(pair_db, _admit(pair_db, 1))
    _finish(pair_db, _admit(pair_db, 2), count=499 if mutation == "short" else 500)
    if mutation == "route":
        conn.execute("UPDATE agent_refs SET digest='changed' WHERE kind='routing_decision'")
    elif mutation == "usage":
        conn.execute("UPDATE agent_invocations SET result=json_set(result, '$.usage.objective_evaluations', 499) "
                     "WHERE id='pilot-2'")
    elif mutation == "missing_request":
        conn.execute("DELETE FROM agent_messages")
    elif mutation == "wrong_request":
        changed = json.loads(native[0]["function"]["arguments"])
        changed["comparison"]["reason"] = "other"
        conn.execute("UPDATE agent_messages SET payload=json_set(payload, '$.tool_calls[0].function.arguments', ?)",
                     (db.dump(changed),))
    elif mutation == "call_id":
        conn.execute("UPDATE agent_invocations SET call_id='different' WHERE id='pilot-2'")
    elif mutation == "wrong_tool":
        conn.execute("UPDATE agent_invocations SET tool='run_python' WHERE id='pilot-2'")

    state = ae.model_summary(conn, job)
    answer = paired_comparison.result(conn, job, "decision", calls)["data"]
    assert state["comparison_status"] == answer["comparison_status"] == ("COMPLETE" if mutation == "none" else "INCOMPLETE")
    assert bool(state["comparison_winner"]) == bool(answer["comparison_winner"]) == (mutation == "none")
    assert state["pending_comparison"] is None
    for index, (stage, pilot) in enumerate(zip(state["stages"], answer["pilots"], strict=True)):
        score = [1. + index] if mutation == "none" or (
            index == 0 and mutation not in {"route", "missing_request", "wrong_request"}) else None
        assert stage.get("reported_objective_values") == pilot.get("reported_objective_values") == score
        assert stage.get("run_ref") == pilot.get("run_ref")
        if score is None:
            assert not stage.get("candidate_refs")
    assert len(db.refs(conn, job_id, "execution_plan")) == 2



@pytest.mark.parametrize("mutation", ["original", "changed", "different_job", "different_revision"])
def test_only_current_intact_reason_in_chat_and_html(tmp_path, monkeypatch, mutation):
    from test_a3_recovery import _scenario
    from test_engine import checked
    from p_mc_optimizer.agent.report import report_html
    from p_mc_optimizer.agent.report_evidence import validated_report
    from p_mc_optimizer.agent.report_sections import render_adaptive_execution

    case = _scenario(tmp_path, monkeypatch)
    assert case.engine.run_one()
    report = checked(case.client.get(case.url + "/report"))
    first = report["facts"]["execution_trace"]["plans"][0]
    if mutation == "changed":
        first["comparison_pair"]["reason"] = "Untrusted replacement"
    if mutation.startswith("different_"):
        key = "job_id" if mutation == "different_job" else "problem_revision"
        first[key] = "other" if key == "job_id" else 2
        first["sha256"] = db.digest({k: v for k, v in first.items() if k not in {"sha256", "ref", "kind"}})
    reason = first["comparison_pair"]["reason"]
    frozen = db.digest(report)
    view, selection = validated_report(report)
    valid = mutation == "original"
    assert (selection.get("comparison_reason") == reason) is valid
    assert (reason in render_adaptive_execution(view["facts"])) is valid
    visible, marker, archive = report_html(report).partition('<details><summary>شواهد و مصرف</summary><pre dir="ltr">')
    assert marker and reason in archive  # technical history is kept verbatim
    assert (reason in visible) is valid
    assert db.digest(report) == frozen
