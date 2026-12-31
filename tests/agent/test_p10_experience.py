"""Job-local observations only. Uses the scripted P2/P5/P6 workers, never a provider or solver."""
from copy import deepcopy
import json
import os
from pathlib import Path

import pytest

from p_mc_optimizer import selector
from p_mc_optimizer.agent import selector_records, storage as db
from p_mc_optimizer.agent.report_sections import render_selector_decision
from p_mc_optimizer.agent.selector_experience import experience_view
from p_mc_optimizer.agent.selector_export import FIELDS, PURPOSE, research_projection
from p_mc_optimizer.persistence import Repository
from test_engine import setup, start
from test_p6_observation_integration import _replay
from test_p6_selector_records import _model, _no_provider, _observation, _route, _dispatch, _verify


def _save(name, payload):
    if target := os.environ.get("P10_CONTROL_OUTPUT"):
        path = Path(target)
        path.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True,
                                            allow_nan=False) + "\n", encoding="utf-8")


def _manual(conn, job_id):
    job = db.get_job(conn, job_id)
    route, cards = _route(conn, job, _model(conn, job), db.new_id())
    observation = _observation(job, route, cards, status="ABSTAINED")
    selector_records.record_decision(conn, job, route, observation=observation)
    return job, route, cards


def test_p10_01_same_job_one_row_foreign_verification_rejected(tmp_path):
    engine, client = setup(tmp_path / "workspace", _no_provider)
    first, other = (start(client, "نمونه") for _ in range(2))
    with engine.repo.transaction() as conn:
        for key in (first, other):
            job, route, cards = _manual(conn, key)
            before = experience_view(conn, key)
            run, candidate, *_ = _dispatch(conn, job, route, cards[2])
            _verify(conn, job, route, run, candidate)
            after = experience_view(conn, key)
            assert len(after["rows"]) == 1
            row, = after["rows"]
            assert row["before"] == before["rows"][0]["before"]
            assert row["before_sha256"] == before["rows"][0]["before_sha256"]
            assert row["outcome"]["run_ref"] == run and row["outcome"]["checks"][0]["objective_values"] == [-1.]
            assert {"PROFILE_UNAVAILABLE", "EFFECTIVE_CONFIGURATION_UNCONFIRMED"} <= set(row["exclusions"])
            assert experience_view(conn, key) == after
        valid = experience_view(conn, first)
        other_check = after["rows"][0]["outcome"]["checks"][0]
        foreign = db.get_ref(conn, other, other_check["verification_ref"], {"verification"})
        # Re-seal the selector record to ensure the rejection is not merely a bad outer digest.
        linked = next(s for s in db.refs(conn, first, "selector_outcome") if s["phase"] == "verification")
        payload = selector_records._payload(linked)
        payload.update(verification_ref=foreign["ref"], verification_sha256=foreign["sha256"])
        conn.execute("UPDATE agent_refs SET payload=?, digest=? WHERE ref=?", (db.dump(payload), db.digest(payload),
                                                                              linked["ref"]))
        damaged = experience_view(conn, first)
        assert len(damaged["rows"]) == 1
        assert damaged["rows"][0]["outcome"] is None
        assert "EXPERIENCE_BINDING_MISMATCH" in damaged["rows"][0]["exclusions"]
        assert foreign["ref"] not in db.dump(damaged)
        assert valid["sha256"] != damaged["sha256"] and experience_view(conn, other) == after


def test_p10_01_legacy_no_backfill_or_claim_for_cancelled(tmp_path):
    engine, client = setup(tmp_path, _no_provider)
    key = start(client, "test")
    with engine.repo.transaction() as conn:
        job, _, _ = _manual(conn, key)
        obs, = db.refs(conn, key, "selector_decision")
        payload = selector_records._payload(obs)
        payload.pop("experience_context")
        conn.execute("UPDATE agent_refs SET payload=?, digest=? WHERE ref=?",
                     (db.dump(payload), db.digest(payload), obs["ref"]))
        job.update(status="cancelled")
        db.update_job(conn, job)
        historical = db.dump(db.refs(conn, key))
        row, = experience_view(conn, key)["rows"]
        assert row["outcome"]["status"] == "cancelled"
        assert set(row["exclusions"]) >= {"LEGACY_CONTEXT_MISSING", "DECISION_COST_UNKNOWN", "CANCELLED"}
        assert row["before"]["cutoff"] is None and row["before"]["cost"]["prior_fe"] is None
        assert historical == db.dump(db.refs(conn, key))


def test_p10_02_only_approved_snapshot_and_scalar_allowlist(tmp_path, monkeypatch):
    _, report, _ = _replay(tmp_path, monkeypatch, "observe", selector.observe, positive=True)
    job = report["job_id"]
    markers = ["FAKE_PRIVATE_FORMULA", "/local/private/user/input.csv", "fake-api-key-EXAMPLE"]
    with Repository(tmp_path).transaction() as conn:
        doc = db.get_job(conn, job)
        doc["private_fields"] = dict(zip(("message", "filename", "credential"), markers))
        db.update_job(conn, doc)
        view = experience_view(conn, job)
        assert view == report["facts"]["selector_experience"]
        selected = next(row for row in view["rows"] if row["before"]["stage"] == "dispatch")
        assert selected["exclusions"] == []
        grant = dict(approved=True, purpose=PURPOSE, job_id=job, view_sha256=view["sha256"],
                     fields=list(FIELDS), decision_refs=[selected["decision_ref"]])
        for invalid in [None, {}, dict(grant, approved=1), dict(grant, purpose="train"),
                        dict(grant, job_id=db.new_id()), dict(grant, view_sha256="b"*64),
                        dict(grant, fields=[*FIELDS, "file"]), dict(grant, decision_refs=[db.new_id()])]:
            result = research_projection(conn, job, invalid)
            assert result["rows"] == [] and result["manifest"]["permission"] == "DENIED"
            assert result["manifest"]["training_rows"] == 0
        allowed = research_projection(conn, job, grant)
        single, = allowed["rows"]
        assert set(single) == set(FIELDS)
        assert single["p5_choice_hash"] == single["execution_hash"] != single["recommendation_hash"]
        assert allowed["manifest"]["permission"] == "GRANTED_FOR_EXPORT_ONLY"
        assert allowed["manifest"]["source"] == "synthetic_contract"
        assert allowed["manifest"]["rows_sha256"] == db.digest([single])
        assert all(m not in db.dump(allowed) for m in [*markers, str(tmp_path), job, selected["decision_ref"]])
        assert not allowed["manifest"]["training_allowed"] and allowed["manifest"]["training_rows"] == 0
        # Even nested fields containing secrets must not be forwarded.
        from p_mc_optimizer.agent.selector_export import _project
        altered = deepcopy(selected)
        altered["before"]["eligible"][0]["parameters"] = {"user": markers}
        altered["before"]["cost"]["pathname"] = markers[1]
        altered["outcome"]["checks"][0]["comment"] = markers[0]
        assert _project(altered) == single
        _save("export-control.json", {"data_kind": "synthetic_contract", "default_rows": 0,
              "permitted_fixture_rows": 1, "training_rows": 0, "private_markers_in_output": 0,
              "fields": list(single), "negative_permissions_rejected": 8})


def test_p10_07_off_different_and_damaged_replay(tmp_path, monkeypatch):
    observe = selector.observe
    baseline, off, html = _replay(tmp_path/"off", monkeypatch, "off", observe)
    assert "selector_experience" not in off["facts"]
    assert off["facts"]["selector_status"]["reason_code"] == "SELECTOR_DISABLED"
    assert "SELECTOR_DISABLED" in html
    proof = {}
    for case, flags, reason in (("alternative", {"positive": True}, None),
                                ("corrupt", {"corrupt": True}, "SELECTOR_EVIDENCE_UNAVAILABLE"),
                                ("missing", {}, "NO_AUTHORIZED_TRAINING_DATA")):
        trace, report, html = _replay(tmp_path/case, monkeypatch, "observe", observe, **flags)
        assert trace == baseline
        view = report["facts"]["selector_experience"]
        local = render_selector_decision(report["facts"])
        assert local in html and "خلاصهٔ تصمیم‌های همین کار" in local
        row, = [r for r in view["rows"] if r["before"]["stage"] == "dispatch"]
        before, outcome = row["before"], row["outcome"]
        assert view["job_status"] == "completed" and not view["training_allowed"]
        assert before["reason_code"] == reason and before["applied"] is False
        assert before["cost"]["prior_fe"] == 500 and before["cost"]["remaining_fe"] == 501
        assert outcome["actual"]["config_id"] == baseline["solver"]["config_id"]
        assert outcome["actual"]["effective_config_id"] == baseline["solver"]["config_id"]
        assert outcome["actual"]["runtime_fingerprint"] == before["environment_fingerprint"]
        assert outcome["seed"] == baseline["solver"]["seed"]
        assert outcome["checks"][0]["objective_values"] == baseline["answer"]
        assert outcome["checks"][0]["status"] == "verified_feasible" and "verified_feasible" in local
        if reason:
            assert reason in local and not before["recommendation"]
        else:
            assert before["recommendation"]["config_id"] != outcome["actual"]["config_id"]
            assert before["recommendation"]["config_id"] in local
            assert len(before["profile"]["features"]) == 6 and before["profile"]["sample_fe"] == 500
        proof[case] = {"same_execution": trace == baseline, "reason": reason,
                       "html_matches": True, "exclusions": row["exclusions"],
                       "suggestion": (before["recommendation"] or {}).get("config_id")}
    _save("execution-control.json", dict(data_kind="synthetic_contract", actual_solver_runs=0, new_fe=0,
          live_api_calls=0, offline_worker_trace=baseline, comparisons=proof, off="SELECTOR_DISABLED"))


@pytest.mark.parametrize("status", ["failed", "rejected"])
def test_p10_01_failed_dispatch_preserves_cost_without_a_fictitious_run(tmp_path, status):
    from p_mc_optimizer.agent.selector_observation import record_outcome

    engine, client = setup(tmp_path, _no_provider)
    identity = start(client, "test")
    with engine.repo.transaction() as conn:
        job, route, _ = _manual(conn, identity)
        frozen, = experience_view(conn, identity)["rows"]
        result = {"tool": "run_solver", "status": status, "error": {"code": "TEST_FIXTURE"},
                  "usage": {"compute_seconds": 0.02, "objective_evaluations": 0, "evaluation_accounting": "metered"}}
        record_outcome(conn, identity, route["invocation_id"], result)
        row, = experience_view(conn, identity)["rows"]
        assert row["before_sha256"] == frozen["before_sha256"]
        outcome = row["outcome"]
        assert outcome["status"] == status and outcome["error_code"] == "TEST_FIXTURE"
        assert outcome["usage"] == result["usage"]
        assert outcome["checks"] == [] and "actual" not in outcome
        assert "DISPATCH_UNSUCCESSFUL" in row["exclusions"]
