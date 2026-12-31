"""Cross-view checks on existing saved jobs. No invocation, dispatch or new FE."""
import json
from pathlib import Path
import sqlite3

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.assistant import _job_evidence
from p_mc_optimizer.agent.report import report_html, report_markdown
from p_mc_optimizer.agent.workspace_read import report_view

ROOT = Path(__file__).resolve().parents[2] / "docs/product/evidence/p7_adaptive_execution"
DIRECT = "numerical/direct"
ADAPTIVE = "numerical/adaptive"
SAME_METHOD = "controls/agent_integration/equal-comparison-refinement-better"


def _load(path):
    return json.loads((ROOT / path / "report.json").read_text(encoding="utf-8"))


def _chat(report, active=None):
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(db.SCHEMA)
        job = dict(job_id=report["job_id"], status="completed", report=report,
                   active_problem_ref=active or report["facts"]["problem_ref"])
        conn.execute("INSERT INTO agent_jobs VALUES(?,?,?)", (job["job_id"], job["status"], db.dump(job)))
        conn.execute("PRAGMA query_only=ON")
        return _job_evidence(conn, job["job_id"])


@pytest.mark.parametrize("path", [DIRECT, ADAPTIVE, SAME_METHOD, "controls/binding_controls/worse"])
def test_saved_answer_is_identical_across_views_without_rewriting_archive(path):
    report = _load(path)
    before = db.dump(report)
    exported = report_view(report)
    original = report["facts"]["selected"]
    chat = _chat(report)
    presentation = exported["facts"]["presentation"]
    assert chat["objective_values"] == presentation["objective_values"] == original["check"]["objective_values"]
    assert chat["solution"] == presentation["solution"] == original["candidate"]["values"]
    assert chat["validation_status"] == presentation["validation_status"] == "passed"
    assert chat["method"]["name"] == original["run"]["solver_id"]
    assert "invocation_id" not in db.dump(chat)
    assert original["candidate"]["ref"] in report_html(report)
    assert original["run"]["ref"] in report_markdown(report)
    assert report_view(exported) == exported
    assert db.dump(report) == before


@pytest.mark.parametrize("path", [DIRECT, ADAPTIVE])
@pytest.mark.parametrize("change", ["run", "verification", "candidate", "view", "formulation", "active"])
def test_damaged_or_superseded_report_withholds_number_method_and_narrative(path, change):
    report = _load(path)
    facts = report["facts"]
    row = facts["selected"]
    report["answer_markdown"] = "invalid-narrative"
    active = None
    if change == "view":
        facts["presentation"]["objective_values"] = [-123.5]
    elif change == "formulation":
        facts["problem"]["problem"]["title"] = "invalid-formulation"
    elif change == "active":
        active = "newer-revision"
    else:
        ref = row["verification_ref"] if change == "verification" else row[change]["ref"]
        record = next(x for x in facts["records"] if x["ref"] == ref)
        record["tampered_value"] = "invalid-record"
    before = db.dump(report)
    exported = report_view(report, active_problem_ref=active)
    chat = _chat(report, active)
    assert exported["facts"]["selected"] is None
    assert exported["facts"]["presentation"]["validation_status"] == chat["validation_status"] == "unavailable"
    assert exported["facts"]["presentation"]["objective_values"] == []
    assert not {"method", "solution", "objective_values", "narrative"}.intersection(chat)
    for output in (db.dump(chat), db.dump(exported), report_html(exported), report_markdown(exported)):
        assert "invalid-record" not in output and "invalid-formulation" not in output
        assert "invalid-narrative" not in output
    assert exported["usage"] == report["usage"]
    assert report_view(exported) == exported
    assert db.dump(report) == before


@pytest.mark.parametrize("path,methods", [(SAME_METHOD, 1), (ADAPTIVE, 2)])
def test_distinct_method_count_is_not_configuration_count(path, methods):
    report = _load(path)
    counts = report_view(report)["facts"]["presentation"]["comparison_counts"]
    assert counts == _chat(report)["method_selection"]["comparison_counts"]
    assert counts == {"executions": 2, "distinct_methods": methods, "distinct_configurations": 2}
    html = report_html(report)
    assert "روش متمایز" in html and "پیکربندی متمایز" in html


def test_damaged_pilot_cannot_inflate_comparison_or_hide_main_answer():
    report = _load(ADAPTIVE)
    facts = report["facts"]
    first = next(o for o in facts["execution_trace"]["outcomes"] if o["phase"] == "comparison")
    pilot = next(r for r in facts["records"] if r["ref"] == first["run_ref"])
    pilot["solver_id"] = "invalid-method"
    facts["presentation"]["comparison_counts"] = {"executions": 10}
    exported = report_view(report)
    chat = _chat(report)
    assert chat["objective_values"] == facts["selected"]["check"]["objective_values"]
    assert chat["method_selection"]["comparison_counts"] == exported["facts"]["presentation"]["comparison_counts"]
    assert chat["method_selection"]["comparison_counts"]["executions"] == 1
    assert "invalid-method" not in db.dump(exported) + db.dump(chat) + report_html(report)


@pytest.mark.parametrize("path", [DIRECT, ADAPTIVE])
def test_duplicate_reference_never_silently_resolves_to_last_record(path):
    report = _load(path)
    facts = report["facts"]
    facts["records"].insert(0, {**facts["selected"]["run"], "solver_id": "invalid-method"})
    assert report_view(report)["facts"]["evidence_error"] == _chat(report)["evidence_error"] == "ANSWER_MISMATCH"


def test_direct_cached_optimality_cannot_override_verified_evidence():
    report = _load(DIRECT)
    report["facts"]["presentation"]["optimality_evidence"] = "invalid-proof"
    assert report_view(report)["facts"]["presentation"]["optimality_evidence"] == "none"
    assert _chat(report)["optimality_evidence"] == "none"
    assert "invalid-proof" not in report_html(report)


@pytest.mark.parametrize("field", ["presentation", "execution_trace", "result_binding"])
def test_malformed_evidence_fails_closed_in_both_views(field):
    report = _load(ADAPTIVE)
    report["facts"][field] = ["not-a-record"]
    exported = report_view(report)
    assert exported["facts"]["evidence_error"] == _chat(report)["evidence_error"] == "ANSWER_MISMATCH"
    assert exported["facts"]["selected"] is None and exported["usage"] == report["usage"]


@pytest.mark.parametrize("damage", ["foreign_target", "missing_run"])
def test_direct_requires_the_target_and_producing_run_even_with_intact_digests(damage):
    report = _load(DIRECT)
    facts = report["facts"]
    selected = facts["selected"]
    verification = next(r for r in facts["records"] if r["ref"] == selected["verification_ref"])
    candidate = next(r for r in facts["records"] if r["ref"] == selected["candidate"]["ref"])
    verification["target_ref"] = "foreign" if damage == "foreign_target" else candidate["ref"]
    if damage == "missing_run":
        candidate["run_ref"] = selected.pop("run")["ref"]
        facts["presentation"].pop("presented_run_ref")
        selected["candidate"] = candidate
    for row in (verification, candidate):
        row["sha256"] = db.digest({k: v for k, v in row.items() if k not in {"ref", "kind", "sha256"}})
    assert report_view(report)["facts"]["evidence_error"] == _chat(report)["evidence_error"] == "ANSWER_MISMATCH"


def test_legacy_method_metadata_does_not_grant_a_verified_answer_to_chat():
    report = _load(DIRECT)
    report.pop("schema_version")
    facts = report["facts"]
    selected = facts["selected"]
    run = dict(selected["run"])
    run.pop("sha256")
    report["facts"] = {
        "problem_ref": facts["problem_ref"], "records": [run], "workspace": facts["workspace"],
        "presentation": {"presented_candidate_ref": selected["candidate"]["ref"],
                         "candidate_statuses": [], "optimality_evidence": "none"},
    }
    assert report_view(report)["facts"]["presentation"]["methods"][0]["ref"] == run["ref"]
    chat = _chat(report)
    assert chat["evidence_error"] == "HISTORICAL_EVIDENCE_UNAVAILABLE"
    assert "objective_values" not in chat and "narrative" not in chat
    report["facts"]["presentation"]["objective_values"] = [123.0]
    assert report_view(report)["facts"]["evidence_error"] == "PROBLEM_MISMATCH"
