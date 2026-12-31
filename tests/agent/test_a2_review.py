"""Read-only review of saved answer bindings, without model calls or computation."""
import json

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.report import report_html
from p_mc_optimizer.agent.workspace_read import report_view

from test_a2_evidence import ADAPTIVE, DIRECT, ROOT, SAME_METHOD, _chat, _load


def _rehash(row):
    row["sha256"] = db.digest({k: v for k, v in row.items() if k not in ("ref", "kind", "sha256")})


@pytest.mark.parametrize("damage", ["point", "revision", "formulation", "failed_check", "wrong_check_tool"])
def test_direct_rejects_inconsistent_saved_evidence(damage):
    report = _load(DIRECT)
    facts = report["facts"]
    if damage == "point":
        candidate = facts["selected"]["candidate"]
        candidate["values"] = {"x": 8.25, "y": 8.25}
        _rehash(candidate)
        next(r for r in facts["records"] if r["ref"] == candidate["ref"]).update(candidate)
        facts["presentation"]["solution"] = candidate["values"]
    elif damage == "revision":
        facts["problem"]["revision"] += 1
    elif damage == "formulation":
        # Keep the copy in records in sync, but leave the actual workspace untouched.
        other = _load(SAME_METHOD)["facts"]["problem"]
        facts["problem"].update(problem=other["problem"], sha256=other["sha256"])
        next(r for r in facts["records"] if r["ref"] == facts["problem_ref"]).update(facts["problem"])
    else:
        step = next(r for r in facts["steps"] if r["tool"] == "verify_solution")
        step.update({"status": "failed"} if damage == "failed_check" else {"tool": "run_solver"})
    assert report_view(report)["facts"]["selected"] is None
    assert _chat(report)["validation_status"] == "unavailable"


@pytest.mark.parametrize("path", [DIRECT, ADAPTIVE])
@pytest.mark.parametrize("damage", ["result_refs", "verification_refs", "malformed"])
def test_final_answer_must_refer_to_the_selected_result_and_its_check(path, damage):
    report = _load(path)
    if damage == "malformed":
        report["final"] = ["invalid"]
    else:
        report["final"][damage] = ["other"]
    report["answer_markdown"] = "unbound-narrative"
    assert _chat(report)["validation_status"] == "unavailable"
    assert "unbound-narrative" not in report_html(report)


def test_rebuild_cached_candidate_proof_and_check_details_from_saved_verification():
    report = _load(DIRECT)
    presentation = report["facts"]["presentation"]
    presentation["candidate_statuses"][0]["optimality_evidence"] = "invalid-proof"
    presentation["checks_summary"][0]["passed"] = False
    original = db.dump(report)
    view = report_view(report)["facts"]["presentation"]
    assert view["candidate_statuses"][0]["optimality_evidence"] == "none"
    assert view["checks_summary"][0]["passed"] is True
    assert "invalid-proof" not in report_html(report)
    assert db.dump(report) == original


@pytest.mark.parametrize("case", ["candidate", "interrupted", "failed", "old", "signed_zero"])
def test_compatible_evidence_stays_readable(case):
    report = _load(DIRECT)
    if case == "candidate":
        report["final"]["result_refs"] = [report["facts"]["selected"]["candidate"]["ref"]]
    elif case in {"interrupted", "failed"}:
        report.update(status=case, final=None)
        report["facts"]["steps"].append({"tool": "verify_solution", "invocation_id": "later", "status": "failed"})
    else:
        path = ("p3_1/campaign/B-report.json" if case == "old" else
                "p5_numerical_acceptance/base/evidence/P5-05-original/report.json")
        report = json.loads((ROOT.parent / path).read_text(encoding="utf-8"))
    original = db.dump(report)
    assert report_view(report)["facts"]["selected"] == report["facts"]["selected"]
    assert _chat(report)["validation_status"] == "passed"
    assert db.dump(report) == original
