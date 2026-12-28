"""P10-03. Public blocked metadata and isolated, non-loadable test contracts."""

from copy import deepcopy
import json
import shutil

import pytest

from p_mc_optimizer.catalog.models import CatalogSnapshot, SolverCardV2, SolverConfiguration, cards_hash
from scripts import p10_intake as intake
from scripts import p4_selection_evaluation as p4, p6_selector_training as p6


P4 = intake.EVIDENCE / "p4_selection_evaluation"
BLOCKED = P4 / "p4-observed-blocked"
CUTOFF = "2026-12-20T09:32:30.151151+00:00"


def test_p10_03_observed_metadata_stays_blocked_without_reading_sources(monkeypatch, capsys):
    def forbidden(*args, **kwargs):
        pytest.fail("No source, runner or training access for a blocked P4 handoff")

    monkeypatch.setattr(p4, "_fingerprints", forbidden)
    monkeypatch.setattr(p6, "authorize_observed", forbidden)
    monkeypatch.setattr(p6, "prepare_observation_candidate", forbidden)
    monkeypatch.setattr(p6, "validate_source", forbidden)
    assert intake.main(["--p4-dir", str(BLOCKED), "--cutoff", CUTOFF,
                        "--input-dir", "unused-private-path"]) == 2
    raw = capsys.readouterr().out
    report = json.loads(raw)
    assert "unused-private-path" not in raw and str(BLOCKED) not in raw
    assert report == intake.preflight(BLOCKED, CUTOFF)
    assert report["status"] == "BLOCKED" and report["reason"] == "P4_TRAINING_BLOCKED"
    assert report["data_permission"] == "BLOCKED"
    assert report["training_allowed"] is report["product_loadable"] is False
    assert report["training_status"] == "NOT_RUN" and report["training_rows"] == 0
    assert report["scientific_result"] == "NOT_EVALUATED" and report["activation"] == "BLOCKED"
    assert report["consumption"] == p4.ZERO_CONSUMPTION
    assert {(row["reason"], row["budget"]) for row in report["exclusions"]} == {
        ("P4_TRAINING_BLOCKED", 10000), ("P4_TRAINING_BLOCKED", 20000),
        ("AUTHORIZATION_REQUIRED", None), ("TRAINING_INDEX_REQUIRED", None)}
    assert set(report["bindings"]["p4_evidence"]) == set(p6.BASE_EVIDENCE)


def test_p10_03_no_private_p4_reason_or_unrecognized_budget_reflected(tmp_path):
    root = tmp_path / "copy"
    shutil.copytree(BLOCKED, root)
    path = root / "handoff/eligibility.json"
    eligibility = p4._load_json(path)
    eligibility["budgets"] = {"private-budget": {"reason": "private-path-and-token"}}
    path.write_text(json.dumps(eligibility))
    hashes = p4._load_json(root / "output_hashes.json")
    hashes["handoff/eligibility.json"] = p4._fingerprint(path)
    (root / "output_hashes.json").write_text(json.dumps(hashes))
    report = intake.preflight(root, CUTOFF)
    assert report["reason"] == "P4_TRAINING_BLOCKED"
    assert "private" not in json.dumps(report)


def test_p10_03_asserted_permission_cannot_replace_the_index(tmp_path):
    root = tmp_path / "copy"
    shutil.copytree(BLOCKED, root)
    path = root / "handoff/eligibility.json"
    hashes = p4._load_json(root / "output_hashes.json")
    eligibility = p4._load_json(path)
    eligibility.update(status="ELIGIBLE_FOR_OFFLINE_TRAINING", training_allowed=True)
    for index, reason in ((None, "TRAINING_INDEX_REQUIRED"), ("training_index.csv", "P4_EVIDENCE_HASH_MISMATCH")):
        path.write_text(json.dumps({**eligibility, "training_index": index}))
        hashes["handoff/eligibility.json"] = p4._fingerprint(path)
        (root / "output_hashes.json").write_text(json.dumps(hashes))
        report = intake.preflight(root, CUTOFF)
        assert report["reason"] == reason and report["training_rows"] == 0


def test_p10_03_gate_decisions_must_agree_with_saved_analysis():
    root = P4 / "p4-F"
    context = p6.load_p4(root, "synthetic_contract", p6.timestamp(CUTOFF), [])
    intake._verify_handoff(root, context)
    context["result"]["budgets"]["10000"]["gate2_simulated_holm"] = "PASS"
    with pytest.raises(p6.IntakeError) as err:
        intake._verify_handoff(root, context)
    assert err.value.code == "P4_BUDGET_NOT_ELIGIBLE"


def test_p10_03_changed_p4_snapshot_rejected_before_handoff(tmp_path):
    root = tmp_path / "copy"
    shutil.copytree(BLOCKED, root)
    path = root / "plan.json"
    path.write_bytes(path.read_bytes() + b"\n")
    assert intake.preflight(root, CUTOFF)["reason"] == "P4_EVIDENCE_HASH_MISMATCH"


@pytest.mark.parametrize("root, cutoff, reason", [
    (P4 / "p4-E2", CUTOFF, "DATA_KIND_MISMATCH"),
    (P4 / "p4-F", CUTOFF, "DATA_KIND_MISMATCH"),
    (BLOCKED, "2026-12-20T07:22:56.408918+00:00", "AFTER_DATA_CUTOFF"),
    (BLOCKED, "2026-12-20", "INVALID_CUTOFF"),
])
def test_p10_03_synthetic_and_cutoff_rejections(root, cutoff, reason):
    report = intake.preflight(root, cutoff)
    assert report["reason"] == reason and report["status"] == "BLOCKED"
    assert report["training_rows"] == 0


def test_p10_03_license_checked_before_source_reads(tmp_path):
    # A caller cannot turn an analysis-only grant into a training permission.
    auth = tmp_path / "analysis-only.json"
    before = p4._load_json(P4 / "p4-E2/intake.json")["before"]
    plan = p4._load_json(P4 / "p4-E2/plan.json")
    p4._write_json(auth, {"schema_version": p4.AUTH_SCHEMA, "source": "synthetic test",
                         "permission_ref": "fixture only", "authorized_at": CUTOFF, "prior_observation_at": None,
                         "producer_commit": plan["producer_commit"], "ela_path": plan["settings"]["ela_path"],
                         "seed_count": 10, "allow_analysis": True, "allow_training": False,
                         "files": {name: fp["sha256"] for name, fp in before.items()}, "professor_decision": None})
    binding = p4._fingerprint(auth)
    context = {"plan": plan, "eligible": {"authorization_sha256": binding["sha256"]},
               "intake": {"before": before, "authorization_before": binding, "authorization_after": binding}}
    with pytest.raises(p6.IntakeError) as err:
        intake._observed(tmp_path, context, None, auth, None, None, None, p6.timestamp(CUTOFF), [])
    assert err.value.code == "TRAINING_NOT_AUTHORIZED"


def test_p10_03_source_hash_and_ela_are_independent(tmp_path):
    root = P4 / "p4-E2"
    context = {"intake": p4._load_json(root / "intake.json"), "plan": p4._load_json(root / "plan.json")}
    before = deepcopy(context["intake"]["before"])
    before["metadata"]["sha256"] = "0" * 64
    with pytest.raises(p6.IntakeError) as err:
        intake._verify_source(context, {}, before, p6.timestamp(CUTOFF))
    assert err.value.code == "SOURCE_INPUT_HASH_MISMATCH"
    before = context["intake"]["before"]
    path = tmp_path / "metadata.json"
    p4._write_json(path, {"created_at_utc": CUTOFF, "hardware_environment": {"platform": "other"}})
    with pytest.raises(p6.IntakeError) as err:
        intake._verify_source(context, {"metadata": path}, before, p6.timestamp(CUTOFF))
    assert err.value.code == "SYNTHETIC_SOURCE_NOT_OBSERVED"
    context["plan"]["settings"]["ela_path"] = "unreviewed.features"
    with pytest.raises(p6.IntakeError) as err:
        intake._index(root, context, {}, before, {}, [])
    assert err.value.code == "ELA_PROVENANCE_MISMATCH"


@pytest.fixture
def scope_contract(tmp_path, monkeypatch):
    """One fake cell exercises the real P6 catalog and ledger validators in isolation."""
    method = "mealpy:evolutionary_based.DE:OriginalDE"
    cfg = SolverConfiguration.model_validate_json(json.dumps({
        "implementation_id": method, "library_version": "3.0.3", "adapter_version": "2.0",
        "parameters": [{"name": "pop_size", "value": 30}], "boundary_repair": "fixture"}))
    card = SolverCardV2.model_validate_json(json.dumps({
        "implementation_id": method, "config_id": cfg.config_id, "family_id": "test", "seed_identity": "fixture",
        "library_version": cfg.library_version, "adapter_version": cfg.adapter_version,
        "configuration": cfg.model_dump(mode="json"), "pilot_500_compatible": True,
        "qualified_report": {"config_id": cfg.config_id, "status": "qualified", "pilot_500_compatible": True,
                             "environment": "test", "checks": []}}))
    snap = CatalogSnapshot(catalog_hash=cards_hash((card,)), cards=(card,))
    monkeypatch.setattr(intake, "EVIDENCE", tmp_path)
    (tmp_path / "p8_catalog").mkdir()
    p4._write_json(tmp_path / "p8_catalog/numeric-summary.json", {"p8_14": "PASS", "catalog_hash": snap.catalog_hash})
    scope = {"dimension": 5, "total_fe": 10000, "profile_fe": 500, "remaining_fe": 9500, "total_seconds": 300,
             "remaining_seconds": 270, "environment_fingerprint": "a" * 64, "evaluator_version": "1.0",
             "objective_sense": "minimize"}
    research = {"algorithm_id": "de.original", "config_id": "de.synthetic", "class_path": method.replace(":", "."),
                "library_version": "3.0.3", "adapter_version": "1.0", "configuration_snapshot": cfg.kwargs(),
                "boundary_repair": "fixture", "rng": "fixture", "mode": "single", "minmax": "min"}
    option = {"solver_id": method, "implementation_id": method, "config_id": cfg.config_id,
              "catalog_hash": snap.catalog_hash, "parameters": cfg.kwargs(), "version": cfg.library_version}
    mapping = {"schema_version": "selector_mapping.v1", "reviewed": True, "review_ref": "fixture",
               "catalogs": {snap.catalog_hash: snap.model_dump(mode="json")},
               "rows": [{"research_card": deepcopy(research), "research_card_sha256": p6.canonical_hash(research),
                         "product_option": option, "scope": deepcopy(scope), "review_ref": "test"}]}
    ref = "sphere_5d_0|de.original|10000|1405"
    entry = {"fold_id": "10000|ackley", "instance_id": "sphere_5d_0", "budget": 10000,
             "seed": 1405, "solver_id": "de.original", "run_key": ref, "profile_sha256": "b" * 64}
    indexed = {("sphere_5d_0", 10000, 1405, "de.original"): {"row": {
        "dimensions": 5, "budget": 10000, "job_id": "fixture-only", "problem_math_hash": "d" * 64}}}
    ledger = {"schema_version": p6.LEDGER_SCHEMA, "run_key": ref, "job_id": "fixture-only",
              "problem_math_hash": "d" * 64, "profile_sha256": entry["profile_sha256"], "scope": scope,
              "observed_at_utc": "2026-12-19T13:00:00+00:00", "complete_accounting": True, "preflight_fe": 8,
              "profile_sample_fe": 492, "charged_fe_at_decision": 500, "elapsed_seconds_at_decision": 20,
              "reserved_verification_seconds": 10}
    eligibility = {"domain": {"dimensions": [5], "budgets": [10000], "features": list(p4.FEATURES)},
                   "budgets": {"10000": {"eligible": True}}}

    def verify(*, omit=False, corrupt=False):
        # Re-seal the mock evidence so each semantic check is tested separately.
        ledger_path, scope_path, mapping_path = (tmp_path / name for name in ("ledger.json", "scope.json", "mapping.json"))
        ledger_path.write_text(json.dumps(ledger))
        mapping_path.write_text(json.dumps(mapping))
        bound = {"run_key": ref, "file": ledger_path.name, "sha256": p4._fingerprint(ledger_path)["sha256"]}
        scope_path.write_text(json.dumps({
            "schema_version": p6.SCOPE_SCHEMA, "data_kind": "observed", "matrix_sha256": "f" * 64,
            "mapping_sha256": p4._fingerprint(mapping_path)["sha256"], "permission_ref": "mock", "review_ref": "mock",
            "authorized_at": CUTOFF, "reviewed_at": CUTOFF, "training_fold_id": entry["fold_id"],
            "ledgers": [] if omit else [bound]}))
        if corrupt:
            ledger_path.write_bytes(ledger_path.read_bytes() + b" ")
        return intake._check_scope(eligibility, {"de.original": research}, [entry], indexed, "f" * 64,
                                   mapping_path, scope_path, "a" * 64, p6.timestamp(CUTOFF))
    return mapping, ledger, verify


def test_p10_03_scope_hash_and_missing_ledger_fail_independently(scope_contract):
    _, _, verify = scope_contract
    assert verify()["checked_ledgers"] == 1
    with pytest.raises(p6.IntakeError) as err:
        verify(corrupt=True)
    assert err.value.code == "SCOPE_LEDGER_HASH_MISMATCH"
    with pytest.raises(p6.IntakeError) as err:
        verify(omit=True)
    assert err.value.code == "PREDECISION_SCOPE_MISSING"


@pytest.mark.parametrize("mutation, reason", [
    ("changed_config", "EFFECTIVE_CONFIGURATION_MISMATCH"),
    ("changed_version", "MODEL_MAPPING_NOT_REVIEWED"),
    ("unreviewed", "MODEL_MAPPING_NOT_REVIEWED"),
    ("missing_snapshot", "CATALOG_SNAPSHOT_MISMATCH"),
    ("changed_snapshot", "CATALOG_SNAPSHOT_INVALID"),
    ("wrong_implementation", "RESEARCH_CARD_MISMATCH"),
    ("after_cutoff", "SCOPE_LEDGER_BINDING_MISMATCH"),
    ("wrong_ela", "SCOPE_LEDGER_BINDING_MISMATCH"),
    ("missing_fe", "SCOPE_COST_UNVERIFIED"),
    ("missing_time", "SCOPE_TIME_UNVERIFIED"),
    ("wrong_environment", "ENVIRONMENT_NOT_COMPARABLE"),
    ("wrong_evaluator", "PREDECISION_SCOPE_MISMATCH"),
])
def test_p10_03_singly_invalid_resealed_evidence(scope_contract, mutation, reason):
    mapping, ledger, verify = scope_contract
    row = mapping["rows"][0]
    if mutation == "changed_config":
        row["product_option"]["parameters"]["pop_size"] = 40
    elif mutation == "changed_version":
        mapping["schema_version"] = "selector_mapping.v0"
    elif mutation == "unreviewed":
        mapping["reviewed"] = False
    elif mutation == "missing_snapshot":
        mapping["catalogs"].clear()
    elif mutation == "changed_snapshot":
        next(iter(mapping["catalogs"].values()))["cards"][0]["seed_identity"] = "tampered"
    elif mutation == "wrong_implementation":
        row["research_card"]["adapter_version"] = "other"
    elif mutation == "after_cutoff":
        ledger["observed_at_utc"] = "2026-12-20T09:32:30.151152+00:00"
    elif mutation == "wrong_ela":
        ledger["profile_sha256"] = "c" * 64
    elif mutation == "missing_fe":
        del ledger["charged_fe_at_decision"]
    elif mutation == "missing_time":
        del ledger["elapsed_seconds_at_decision"]
    elif mutation == "wrong_environment":
        ledger["scope"]["environment_fingerprint"] = "d" * 64
    elif mutation == "wrong_evaluator":
        ledger["scope"]["evaluator_version"] = "other"
    with pytest.raises(p6.IntakeError) as err:
        verify()
    assert err.value.code == reason
