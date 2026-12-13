"""Contract checks for newly issued and historical P1 qualification evidence."""

import json
from datetime import UTC, datetime

import pytest

from p_mc_optimizer.catalog import store as storage
from p_mc_optimizer.catalog.models import QualificationReport, digest
from p_mc_optimizer.catalog.qualification import QUALIFICATION_CASES, QUALIFICATION_FE_PER_CHECK, numeric_check_request
from qualification_fixtures import base_report, passed_check
from test_catalog_v2 import _GWO, _WOA, _store


@pytest.fixture
def inventory(tmp_path, monkeypatch):
    store = _store(tmp_path)
    suggested = store.discover()["suggested_configurations"]
    variants = {row["implementation_id"]: row["config_id"] for row in suggested}
    monkeypatch.setattr(storage, "qualify_configuration", base_report)
    return store, variants[_GWO], variants[_WOA]


def _batch(store, ids, key, scope="base"):
    run, _ = store.reserve_batch(ids, max_seconds=20, idempotency_key=key, scope=scope)
    store.run_batch(run)
    return run, store.batch(run)


def _policy_report(config, *, snapshot, qualification_id, reserve, finish, **kwargs):
    checks = []
    for entry in snapshot["check_matrix"]:
        request = numeric_check_request(config, entry, snapshot, qualification_id, remaining=10.0)
        reserve(entry, request)
        check = passed_check(entry["check_id"], request.evaluation_quota)
        finish(check)
        checks.append(check.model_dump(mode="json"))
    return {
        "schema_version": "1.0", "qualification_id": qualification_id,
        "base_config_id": config.config_id, "implementation_id": config.implementation_id,
        "policy_id": snapshot["policy_id"], "policy_hash": snapshot["policy_hash"],
        "numeric_runtime_fingerprint": snapshot["numeric_runtime_fingerprint"],
        "numeric_runtime_fingerprint_sha256": snapshot["numeric_runtime_fingerprint_sha256"],
        "status": "qualified", "pilot_500_compatible": True, "checks": checks,
        "quota_domain": {"exclusive_minimum": 1 + config.kwargs()["pop_size"], "rule": "Q>1+P"},
        "created_at_utc": datetime.now(UTC).isoformat(),
    }


@pytest.mark.parametrize("damage", ["empty", "missing", "duplicate", "swapped", "quota", "pilot", "fault_count"])
def test_f2_incomplete_or_inconsistent_new_evidence_never_qualifies(inventory, monkeypatch, damage):
    store, config_id, _ = inventory

    def malformed(config, *, reserve, finish, **kwargs):
        names = [name for name, *_ in QUALIFICATION_CASES]
        if damage == "empty":
            names.clear()
        elif damage == "missing":
            names.pop()
        elif damage == "swapped":
            names[0], names[1] = names[1], names[0]
        checks = []
        expected_charged = 0
        for name in names:
            quota = QUALIFICATION_FE_PER_CHECK
            reserve(name, quota + 1 if damage == "quota" and not checks else quota)
            check = passed_check(name, quota)
            if damage == "fault_count" and name == "controlled_failure":
                check = check.model_copy(update={"started_evaluations": 2})
            finish(check)
            checks.append(check)
            expected_charged += check.started_evaluations
        observed.append(expected_charged)
        if damage == "duplicate":
            checks[-1] = checks[0]
        return QualificationReport(config_id=config.config_id, status="qualified", pilot_500_compatible=damage != "pilot",
                                   checks=tuple(checks), environment=storage.environment_id())

    observed = []
    monkeypatch.setattr(storage, "qualify_configuration", malformed)
    _, result = _batch(store, [config_id], "malformed")
    assert result["status"] == "failed"
    assert result["failure_code"] == "CATALOG_QUALIFICATION_RESERVATION_MISMATCH"
    assert result["started_evaluations"] == observed[0] and result["reserved_active"] == 0
    assert result["reports"] == [] and store.snapshot().cards == ()


def test_f2_broken_base_ledger_withholds_only_new_authorization_and_keeps_saved_snapshot(inventory):
    store, first, second = inventory
    _batch(store, [first, second], "valid-base")
    saved = store.snapshot()
    latest, good = _batch(store, [first], "new-base")
    assert good["started_evaluations"] == 2501 and len(store.snapshot().cards) == 2
    with store._connect(write=True) as db:
        db.execute("""DELETE FROM qualification_checks
                    WHERE qualification_id=? AND config_id=? AND check_id='controlled_failure'""", (latest, first))
    assert {card.config_id for card in store.snapshot().cards} == {second}
    assert store.get_snapshot(saved.catalog_hash) == saved


@pytest.mark.parametrize("damage", [
    "scope", "config_ids", "binding_hash", "request_hash", "report_environment", "ledger", "unrelated_run",
    "missing_binding", "missing_binding_and_marker",
])
def test_f2_corrupt_latest_numeric_certificate_cannot_restore_previous_permission(inventory, monkeypatch, damage):
    store, first, second = inventory
    _batch(store, [first, second], "valid-base")
    catalog = store.snapshot()
    monkeypatch.setattr(storage, "qualify_numeric_policy", _policy_report)
    _, earlier = _batch(store, [first, second], "valid-policy", "budget_horizon.v1")
    latest, recent = _batch(store, [first], "repeat-policy", "budget_horizon.v1")
    assert earlier["started_evaluations"] == 62994 and recent["started_evaluations"] == 31497
    assert set(store.numeric_execution_snapshot(catalog)["certificates"]) == {first, second}
    if damage == "unrelated_run":
        unrelated, result = _batch(store, [second], "unrelated", "budget_horizon.v1")
        assert result["status"] == "completed"

    with store._connect(write=True) as db:
        if damage == "ledger":
            db.execute("""UPDATE qualification_checks SET reserved_evaluations=501
                          WHERE qualification_id=? AND check_id='sphere_2d'""", (latest,))
        elif damage == "report_environment":
            db.execute("UPDATE numeric_policy_qualification_reports SET environment=? WHERE qualification_id=?",
                       ("0" * 64, latest))
        elif damage == "unrelated_run":
            db.execute("UPDATE numeric_policy_qualification_reports SET qualification_id=? WHERE qualification_id=?",
                       (unrelated, latest))
        elif damage == "missing_binding":
            db.execute("UPDATE qualification_runs SET binding_hash=NULL WHERE qualification_id=?", (latest,))
        elif damage == "missing_binding_and_marker":
            old_shape = _snapshot_without_binding_marker(db, latest)
            db.execute("""UPDATE qualification_runs SET binding_hash=NULL,numeric_policy_snapshot=?
                          WHERE qualification_id=?""", (json.dumps(old_shape), latest))
        else:
            changes = {"scope": "base", "config_ids": json.dumps([second]),
                       "binding_hash": "0" * 64, "request_hash": "0" * 64}
            db.execute(f"UPDATE qualification_runs SET {damage}=? WHERE qualification_id=?", (changes[damage], latest))

    current = store.numeric_execution_snapshot(catalog)
    assert set(current["certificates"]) == {second}
    assert current["exclusions"] == [{"base_config_id": first, "implementation_id": _GWO,
                                       "error_code": "NUMERIC_POLICY_QUALIFICATION_REQUIRED"}]


def _snapshot_without_binding_marker(db, run):
    row = db.execute("SELECT numeric_policy_snapshot FROM qualification_runs WHERE qualification_id=?", (run,)).fetchone()
    snapshot = json.loads(row["numeric_policy_snapshot"])
    del snapshot["reservation_binding_version"]
    return snapshot


def test_f2_valid_migrated_numeric_run_without_new_binding_still_authorizes(inventory, monkeypatch):
    store, first, _ = inventory
    _batch(store, [first], "valid-base")
    monkeypatch.setattr(storage, "qualify_numeric_policy", _policy_report)
    run, result = _batch(store, [first], "valid-policy", "budget_horizon.v1")
    assert result["status"] == "completed"
    with store._connect(write=True) as db:
        old_shape = _snapshot_without_binding_marker(db, run)
        old_request = digest({
            "scope": "budget_horizon.v1", "config_ids": [first], "max_seconds": 20,
            "policy_hash": old_shape["policy_hash"],
            "numeric_runtime_fingerprint_sha256": old_shape["numeric_runtime_fingerprint_sha256"],
        })
        db.execute("""UPDATE qualification_runs SET binding_hash=NULL,numeric_policy_snapshot=?,request_hash=?
                      WHERE qualification_id=?""", (json.dumps(old_shape), old_request, run))
    numeric = store.numeric_execution_snapshot(store.snapshot())
    assert numeric["certificates"][first]["certificate"]["qualification_id"] == run
