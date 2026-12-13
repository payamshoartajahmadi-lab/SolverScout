"""Regression coverage for frozen P2 evidence in terminal diagnostic reports."""

import pytest

from p_mc_optimizer.catalog.store import CatalogStore
from p_mc_optimizer.persistence import Repository
from p_mc_optimizer.workflow import catalog_v2
from p_mc_optimizer.workflow.graph import Workflow
from test_p1_fix_workflow import plan, reserve
from test_p2_catalog_workflow import _automatic, _record_fixtures


def _profiled(tmp_path, monkeypatch, *, enabled=True, analyse=True):
    workflow, cards, service, *_ = _automatic(tmp_path, enabled=enabled)
    calls = _record_fixtures(monkeypatch, "x1*x2")
    assert workflow.preflight() is None
    if enabled and analyse:
        ticks = iter((0.0, 8.0))
        monkeypatch.setattr(catalog_v2, "monotonic", lambda: next(ticks))
        assert workflow.profile_problem() is None
    else:
        assert Workflow.profile_problem(workflow) is None
    return workflow, cards, service, calls


def _block_and_cancel(workflow, service):
    workflow.needs_configuration({"error_code": "PROVIDER_CONFIGURATION_REQUIRED"})
    assert workflow.job["job_status"] == "needs_configuration"
    _, job = service.cancel_job(workflow.job_id, workflow.job["version"])
    assert job["job_status"] == "cancelled"


def test_p2_cancelled_config_block_keeps_adaptive_time_and_evidence(tmp_path, monkeypatch):
    workflow, _, service, calls = _profiled(tmp_path, monkeypatch)
    analysis = workflow.workflow["configuration_analysis"]
    monkeypatch.setattr(CatalogStore, "snapshot_with_defaults", lambda *_: pytest.fail("Live Catalog read"))
    workflow.build_report_data()
    _block_and_cancel(workflow, service)
    repo = Repository(tmp_path)
    report = repo.get_report(workflow.job_id)["report"]
    assert (report["timing"]["known_elapsed_compute_seconds"], report.get("configuration_status")) == (8.5, "completed")
    assert report["timing"]["elapsed_compute_seconds"] == 8.5
    assert report["timing"]["elapsed_configuration_seconds"] == 8.0
    assert report["configuration_profile"] == analysis["profile"]
    assert report["configuration_decision"] == analysis["decision"]
    assert report["budget"]["known_started"] == 500
    assert calls == ["preflight", "profile"]
    for key in ("configuration_status", "configuration_profile", "configuration_decision"):
        assert workflow.report[key] == report[key]
    for key in ("elapsed_compute_seconds", "known_elapsed_compute_seconds", "elapsed_configuration_seconds"):
        assert workflow.report["timing"][key] == report["timing"][key]
    assert Repository(tmp_path).get_report(workflow.job_id)["report"] == report


@pytest.mark.parametrize("corruption,reason,known,total", [
    ("decision", "CONFIGURATION_DECISION_INVALID", 8.5, 8.5),
    ("missing", "CONFIGURATION_DECISION_INVALID", 8.5, 8.5),
    ("artifact", "CONFIGURATION_PROFILE_INVALID", 8.25, None),
    ("invalid_elapsed", "CONFIGURATION_DECISION_INVALID", 0.5, None),
])
def test_p2_diagnostic_never_exports_invalid_adaptive_evidence(tmp_path, monkeypatch, corruption, reason, known, total):
    workflow, _, service, calls = _profiled(tmp_path, monkeypatch)
    analysis = workflow.workflow["configuration_analysis"]
    if corruption == "decision":
        analysis["decision"]["mapping"].clear()
        workflow.keep("configuration_analysis", analysis)
    elif corruption == "missing":
        workflow.keep("configuration_analysis", None)
    elif corruption == "artifact":
        artifact_id = analysis["profile"]["source"]["history_artifact_id"]
        workflow.repo.artifact_path(artifact_id).write_bytes(b"corrupt sample history")
    else:
        with workflow.repo.transaction() as connection:
            connection.execute(
                "UPDATE events SET payload=? WHERE job_id=? AND event_type='configuration_decision_frozen'",
                ('{"elapsed_seconds":true}', workflow.job_id),
            )
    workflow.build_report_data()
    _block_and_cancel(workflow, service)
    report = Repository(tmp_path).get_report(workflow.job_id)["report"]
    for projection in (workflow.report, report):
        assert projection["configuration_status"] == "invalid"
        assert projection["configuration_reason"] == reason
        assert "configuration_profile" not in projection and "configuration_decision" not in projection
        assert projection["timing"]["known_elapsed_compute_seconds"] == known
        assert projection["timing"]["elapsed_compute_seconds"] == total
    assert calls == ["preflight", "profile"]


def test_p2_recovery_keeps_unknown_pilot_timing_separate_from_known_analysis(tmp_path, monkeypatch):
    workflow, (_, de, pso, abc), _, calls = _profiled(tmp_path, monkeypatch)
    plan(workflow, (de, pso, abc))
    pilot = reserve(workflow, de, "pilot")
    assert workflow.repo.record_started(pilot["execution_id"], worker_id=workflow.worker_id)
    repo = Repository(tmp_path)
    assert repo.recover_expired_jobs(force=True) == [workflow.job_id]
    report = repo.get_report(workflow.job_id)["report"]
    assert report["job_status"] == "failed"
    assert report["budget"]["known_started"] == 501
    assert report["budget"]["charged_unknown"] == 499
    assert report["budget"]["reserved_active"] == 0
    assert report["timing"]["elapsed_compute_seconds"] is None
    assert report["timing"]["known_elapsed_compute_seconds"] == 8.5
    assert report["timing"]["elapsed_configuration_seconds"] == 8.0
    assert report["configuration_status"] == "completed"
    assert report["configuration_decision"] == workflow.workflow["configuration_analysis"]["decision"]
    assert calls == ["preflight", "profile"]


@pytest.mark.parametrize("status,reason,elapsed,total", [
    ("not_computed", None, 0.0, 0.5),
    ("interrupted", "interrupted", None, None),
    ("failed", "time_budget", 8.0, 8.5),
])
def test_p2_diagnostic_reports_partial_analysis_states(tmp_path, monkeypatch, status, reason, elapsed, total):
    workflow, _, service, calls = _profiled(tmp_path, monkeypatch, analyse=False)
    if status != "not_computed":
        workflow.repo.store_configuration_analysis(workflow.job_id, {"status": "running"}, worker_id=workflow.worker_id)
    if status == "failed":
        workflow.repo.store_configuration_analysis(
            workflow.job_id, {"status": "failed", "reason": reason, "elapsed_seconds": elapsed},
            worker_id=workflow.worker_id,
        )
    _block_and_cancel(workflow, service)
    report = Repository(tmp_path).get_report(workflow.job_id)["report"]
    assert report["configuration_status"] == status
    assert report.get("configuration_reason") == reason
    assert "configuration_profile" not in report and "configuration_decision" not in report
    assert report["timing"]["elapsed_configuration_seconds"] == elapsed
    assert report["timing"]["elapsed_compute_seconds"] == total
    assert report["timing"]["known_elapsed_compute_seconds"] == (total or 0.5)
    assert calls == ["preflight", "profile"]


def test_p2_reopening_legacy_diagnostic_keeps_old_report_shape(tmp_path, monkeypatch):
    workflow, _, service, calls = _profiled(tmp_path, monkeypatch, enabled=False)
    _block_and_cancel(workflow, service)
    first = workflow.repo.get_report(workflow.job_id)
    assert Repository(tmp_path).get_report(workflow.job_id) == first
    report = first["report"]
    assert not any(key.startswith("configuration_") for key in report)
    assert "elapsed_configuration_seconds" not in report["timing"]
    assert report["timing"]["elapsed_compute_seconds"] == report["timing"]["known_elapsed_compute_seconds"] == 0.5
    assert calls == ["preflight", "profile"]
