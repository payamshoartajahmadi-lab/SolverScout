"""Integration probes for P4 using the approved R1--R4 synthetic fixture builders.

Set P4_RESEARCH_DIR to a clean checkout of the exact R4 analyzer. This module
skips when the checkout is not supplied. It never runs the matrix producer,
solver, objective function, or model. The observed-label synthetic probes
exercise authorization and output handling, not scientific acceptance.
"""

from __future__ import annotations

from collections import Counter
import csv
from fractions import Fraction
from hashlib import sha256
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/p4_selection_evaluation.py"
R4_SHA = "edf02e1a298cdcc9b0a9df183772c7fecd1b2b79"
PRODUCER_SHA = "711236d1d737a0eee3869e2b549d65ff1c87cf48"
BUDGETS = (10_000, 20_000)
POLICIES = ("random_solver", "rule_based", "ela_knn")
EXPLORATORY = ("product_catalog", "pilot_racing", "llm_without_ela", "llm_with_ela", "hybrid")
ANALYTIC_FILES = (
    "folds.csv", "baselines.csv", "summary.csv", "policy_folds.json",
    "predictions.csv", "policy_instances.csv", "policy_summary.csv",
    "statistics.csv", "statistical_pairs.csv", "family_statistics.csv",
)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def read_json(path):
    return json.loads(path.read_bytes())


def read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def git_head(path):
    return subprocess.check_output(
        ["git", "-C", str(path), "rev-parse", "HEAD"], text=True
    ).strip()


@pytest.fixture(scope="module")
def research_dir():
    specified = os.environ.get("P4_RESEARCH_DIR")
    if not specified:
        pytest.skip("P4 requires a separately supplied clean, pinned R4 analyzer checkout (P4_RESEARCH_DIR)")
    directory = Path(specified).resolve()
    assert directory.is_dir(), "Explicit P4_RESEARCH_DIR must exist"
    assert git_head(directory) == R4_SHA
    assert not subprocess.check_output(
        ["git", "-C", str(directory), "status", "--porcelain"], text=True
    ).strip()
    return directory


@pytest.fixture(scope="module")
def fixture_modules(research_dir):
    """Import only pinned fixture builders, avoiding product-module name collisions."""
    names = ("test_validate_performance_matrix", "test_eval_policies",
             "test_offline_policies", "test_paired_statistics")
    already_loaded = {name: sys.modules.get(name) for name in names}
    sys.path.insert(0, str(research_dir / "tests"))
    try:
        modules = tuple(importlib.import_module(name) for name in names)
        assert all(Path(module.__file__).resolve().parent == research_dir / "tests" for module in modules)
        yield modules
    finally:
        sys.path.remove(str(research_dir / "tests"))
        for name, old in already_loaded.items():
            if old is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = old


def new_matrix(fixture_modules):
    r1 = fixture_modules[0]
    matrix = r1.ValidatePerformanceMatrixTests()
    matrix.setUp()
    matrix.mode = "full"
    matrix.write_metadata(worker_count=8)
    return matrix


@pytest.fixture
def matrix(fixture_modules):
    data = new_matrix(fixture_modules)
    try:
        yield data
    finally:
        data.doCleanups()


def input_files(data, research_dir):
    return {
        "matrix": data.matrix, "metadata": data.metadata,
        "manifest": data.manifest, "references": data.references,
        "runner": research_dir / "scripts/run_performance_matrix.py",
    }


def file_hashes(files):
    return {role: digest(path) for role, path in files.items()}


def arguments(research_dir, output, data=None, *, kind="synthetic", authorization=None):
    args = [
        "--research-dir", str(research_dir), "--output-dir", str(output),
        "--data-kind", kind,
    ]
    if data is not None:
        for role, path in input_files(data, research_dir).items():
            args.extend(("--" + role, str(path)))
        args.extend(("--expected-commit", PRODUCER_SHA, "--seed-count", "10",
                     "--ela-path", "landscape_features"))
    if authorization is not None:
        args.extend(("--authorization", str(authorization)))
    return args


def invoke(research_dir, output, data=None, *, kind="synthetic", authorization=None):
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *arguments(research_dir, output, data, kind=kind,
                                                      authorization=authorization)],
        cwd=ROOT, capture_output=True, text=True, check=False, timeout=90,
        env={**os.environ, "PYTHONPATH": "", "PYTHONDONTWRITEBYTECODE": "1",
             "OPENBLAS_NUM_THREADS": "1"},
    )


def run_case(research_dir, data, rows, name, *, code=0, kind="synthetic", authorization=None):
    data.write_rows(rows)
    previous = file_hashes(input_files(data, research_dir))
    output = data.root / name
    result = invoke(research_dir, output, data, kind=kind, authorization=authorization)
    assert result.returncode == code, result.stdout + result.stderr
    assert file_hashes(input_files(data, research_dir)) == previous
    return output


@pytest.fixture(scope="module")
def e2(research_dir, fixture_modules):
    data = new_matrix(fixture_modules)
    try:
        rows = fixture_modules[2]._scenario_e(data.fixture_rows(), both=True)
        output = run_case(research_dir, data, rows, "p4-e2")
        yield data, rows, output
    finally:
        data.doCleanups()


def assert_zero_consumption(output):
    record = read_json(output / "run_status.json")
    assert record["consumption"] == {
        "solver_runs": 0, "objective_evaluations": 0, "llm_calls": 0, "matrix_runs": 0,
    }


def test_p4_01_exact_product_analyzer_and_producer_provenance(research_dir, e2):
    data, _, output = e2
    plan = read_json(output / "plan.json")
    assert plan["producer_commit"] == PRODUCER_SHA
    assert plan["analyzer_commit"] == R4_SHA
    assert plan["product_commit"] == git_head(ROOT)
    assert len({plan[key] for key in ("producer_commit", "analyzer_commit", "product_commit")}) == 3
    assert plan["data_kind"] == "synthetic"
    intake = read_json(output / "intake.json")
    assert intake["unchanged"] is True and intake["analyzer_hashes_match"] is True
    for role, source in input_files(data, research_dir).items():
        for phase in ("before", "after"):
            assert intake[phase][role]["sha256"] == digest(source)
            assert intake[phase][role]["bytes"] == source.stat().st_size
    status = read_json(output / "run_status.json")
    assert status["status"] == "COMPLETE" and status["real_acceptance"] == "NOT_RUN"
    validation = read_json(output / "analysis/validation.json")
    assert validation["status"] == "PASS" and validation["all_sections_validated"] is True
    assert validation["unique_keys"] == validation["expected_keys"] == validation["parsed_rows"] == 2880
    assert validation["sections"]["coverage"]["seen_groups"] == 720
    assert validation["sections"]["coverage"]["seen_pilot_keys"] == 20
    assert read_json(output / "analysis/statistics.json")["analyzer_commit"] == R4_SHA
    assert_zero_consumption(output)


@pytest.mark.parametrize("defect,issue_code", [
    ("duplicate", "DUPLICATE_KEY"),
    ("card", "solver_card_contract_mismatch"),
    ("ela", "ela_group_mismatch"),
])
def test_p4_02_invalid_data_rejected_before_policy_evaluation(research_dir, matrix, defect, issue_code):
    rows = matrix.fixture_rows()
    if defect == "duplicate":
        rows[-1] = rows[0].copy()
    elif defect == "card":
        rows[0]["solver_card"]["configuration_snapshot"]["pop_size"] = 60
    else:
        rows[0]["landscape_features"]["linear_model_r2"] = 0.6
    out = run_case(research_dir, matrix, rows, "p4-rejected-" + defect, code=1)
    validation = read_json(out / "analysis/validation.json")
    assert validation["status"] == "FAIL" and not validation["all_sections_validated"]
    assert issue_code in {row["code"] for row in read_csv(out / "analysis/issues.csv")}
    assert read_json(out / "run_status.json")["status"] == "REJECTED"
    assert not any((out / "analysis" / name).exists() for name in ANALYTIC_FILES)
    assert not (out / "handoff/training_index.csv").exists()
    assert_zero_consumption(out)


def test_p4_03_lofo_all_eight_folds_exclude_whole_test_families(e2):
    _, source, output = e2
    family_by_instance = {row["instance_id"]: row["family"] for row in source}
    folds = read_csv(output / "analysis/folds.csv")
    baselines = read_csv(output / "analysis/baselines.csv")
    assert len(folds) == 8 and len(baselines) == 72
    for budget in BUDGETS:
        held_out = []
        for fold in (row for row in folds if int(row["budget"]) == budget):
            train = json.loads(fold["train_ids"])
            test = json.loads(fold["test_ids"])
            assert len(train) == 27 and len(test) == 9
            assert set(train).isdisjoint(test)
            assert set(train) | set(test) == set(family_by_instance)
            assert set(test) == {key for key, family in family_by_instance.items() if family == fold["test_family"]}
            held_out.extend(test)
        assert Counter(held_out) == Counter(family_by_instance.keys())
        assert Counter(row["instance_id"] for row in baselines if int(row["budget"]) == budget) == Counter(held_out)


def test_p4_04_exact_gate_boundary_and_independent_budget(research_dir, fixture_modules, matrix):
    _, r2, r3, _ = fixture_modules
    rows = r3._scenario_e(matrix.fixture_rows(), both=True)
    for row in rows:
        other = 0.15 if row["budget"] == 10_000 else 0.149999
        r2._regret(row, 0.05 if row["solver_id"] == r2.WINNERS[row["family"]] else other)
    out = run_case(research_dir, matrix, rows, "p4-gate-boundary")
    budgets = read_json(out / "analysis/summary.json")["budgets"]
    assert (budgets["10000"]["mean_gap_exact"], budgets["10000"]["gate1"]) == ("1/10", "PASS")
    assert (budgets["20000"]["mean_gap_exact"], budgets["20000"]["gate1"]) == ("99999/1000000", "FAIL")
    assert Counter(int(row["budget"]) for row in read_csv(out / "analysis/predictions.csv")) == {10_000: 1080}
    assert read_json(out / "analysis/statistics.json")["budgets"]["20000"]["status"] == "SKIPPED_GATE1"


def test_p4_05_decisions_reference_matching_stored_runs(e2):
    _, source, out = e2
    rows = read_csv(out / "analysis/predictions.csv")
    assert Counter(int(row["budget"]) for row in rows) == dict.fromkeys(BUDGETS, 1080)
    assert len({row["decision_key"] for row in rows}) == len(rows) == 2160
    indexed = {row["run_key"]: row for row in source}
    for row in rows:
        key = "|".join(row[item] for item in ("instance_id", "solver_id", "budget", "seed"))
        origin = indexed[key]
        assert row["run_key"] == key
        assert float(row["normalized_regret"]) == origin["normalized_regret"]
        assert int(row["charged_fe"]) == origin["objective_evaluations_charged_total"]
        assert float(row["elapsed_wall_seconds"]) == origin["elapsed_wall_seconds"]
        assert row["run_status"] == origin["run_status"]


def test_p4_05_held_out_scores_do_not_leak_into_same_fold(research_dir, fixture_modules, matrix, e2):
    _, r2, r3, _ = fixture_modules
    rows = r3._scenario_e(matrix.fixture_rows(), both=True)
    for row in rows:
        if row["budget"] == 10_000 and row["family"] == "sphere":
            r2._regret(row, float(Fraction(str(row["normalized_regret"])) + Fraction(1, 5)))
    revised = run_case(research_dir, matrix, rows, "p4-held-out-mutation")
    original = e2[2]
    for out in (revised, original):
        assert read_json(out / "analysis/summary.json")["budgets"]["10000"]["gate1"] == "PASS"
    def sphere_fold(output):
        return next(fold for fold in read_json(output / "analysis/policy_folds.json")["folds"]
                    if fold["budget"] == 10_000 and fold["test_family"] == "sphere")
    assert sphere_fold(revised) == sphere_fold(original)
    def choices(output):
        return {row["decision_key"]: row for row in read_csv(output / "analysis/predictions.csv")
                if int(row["budget"]) == 10_000 and row["test_family"] == "sphere"}
    prior, changed = choices(original), choices(revised)
    assert prior.keys() == changed.keys()
    for key in prior:
        assert {k: v for k, v in prior[key].items() if k != "normalized_regret"} == {
            k: v for k, v in changed[key].items() if k != "normalized_regret"}
        assert float(changed[key]["normalized_regret"]) == pytest.approx(float(prior[key]["normalized_regret"]) + .2)


def test_p4_06_two_instance_fraction_and_zero_gap_on_frozen_analyzer(research_dir):
    # Check the literal two-instance worked example and a zero-denominator
    # case using the actual approved R3/R4 arithmetic, without numerical solves.
    code = """
from fractions import Fraction as F
from scripts.offline_policies import comparison, _group_metrics
from scripts.paired_statistics import _effects
rows = []
pairs = []
for s,v,p in ((F('0.40'), F('0.10'), F('0.22')), (F('0.20'), F('0.20'), F('0.23'))):
    cmp = comparison(s,v,p)
    rows.append({'sbs_nr':s, 'vbs_nr':v, 'policy_nr':p, **cmp})
    d, g = cmp['improvement'], cmp['gap']
    pairs.append({'d':d, 'g':g, 'gap_closed':cmp['gap_closed'], 'sign':'WIN' if d>0 else 'LOSS'})
r3 = _group_metrics(rows,[r['gap_closed'] for r in rows if r['gap_closed'] is not None])
r4 = _effects(pairs)
assert r3['mean_gap'] == F('0.15')
assert r3['ratio_of_sums'] == r4['ratio_of_sums'] == F('0.5')
assert r3['mean_defined_ratios'] == r4['mean_defined_ratios'] == F('0.6')
assert pairs[1]['gap_closed'] is None
zero = comparison(F('0.2'),F('0.2'),F('0.3'))
all_zero = _effects([{'d':zero['improvement'], 'g':0, 'gap_closed':None, 'sign':'LOSS'}])
assert all_zero['ratio_of_sums'] is all_zero['mean_defined_ratios'] is None
assert all_zero['delta_nr'] == F('-0.1')
"""
    result = subprocess.run([sys.executable, "-B", "-c", code], cwd=research_dir,
                            env={**os.environ, "PYTHONPATH": "", "PYTHONDONTWRITEBYTECODE": "1"},
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr


def test_p4_06_numeric_timeout_and_missing_retained_independently(research_dir, fixture_modules, matrix):
    r1, _, r3, _ = fixture_modules
    rows = r3._scenario_e(matrix.fixture_rows(), both=True)
    timeout = next(row for row in rows if r3._first_sphere_key(row) and row["solver_id"] == r3.ABC)
    timeout.update(run_status="timed_out", job_status="failed", termination_reason="time_budget",
                   main_success=False, elapsed_wall_seconds=None, worker_elapsed_seconds=200.0)
    r1.set_evaluations(timeout, 9850, unknown=50)
    r1.mark_failed(next(row for row in rows if row["budget"] == 20_000))
    out = run_case(research_dir, matrix, rows, "p4-partial", code=1)
    assert read_json(out / "run_status.json")["status"] == "PARTIAL"
    assert read_json(out / "analysis/validation.json")["status"] == "PASS"
    stats = read_json(out / "analysis/statistics.json")
    assert stats["budgets"]["20000"]["status"] == "NOT_EVALUABLE"
    assert stats["budgets"]["20000"]["reason"] == "MISSING_NUMERIC_OUTCOME"
    assert stats["budgets"]["10000"]["status"] == "EVALUATED"
    row, = [item for item in read_csv(out / "analysis/predictions.csv")
            if item["policy"] == "ela_knn" and item["run_key"] == timeout["run_key"]]
    assert row["run_status"] == "timed_out" and float(row["normalized_regret"]) == 0.05
    assert int(row["charged_fe"]) == 9900
    assert row["elapsed_wall_seconds"] == ""
    groups = read_json(out / "analysis/policy_summary.json")["groups"]
    sphere = next(group for group in groups if (group["budget"], group["policy"], group["group_type"], group["group"])
                  == (10_000, "ela_knn", "family", "sphere"))
    assert sphere["target_rates"]["0.10"]["successes"] == 89
    assert sphere["target_rates"]["0.10"]["total"] == 90


def test_p4_07_e2_paired_statistics_match_literal_reference(e2):
    _, _, out = e2
    stats = read_json(out / "analysis/statistics.json")
    assert stats["research_result"] == stats["gate2"] == "NOT_EVALUATED"
    assert stats["status"] == "COMPLETE"
    assert len(stats["comparisons"]) == 6 and len(read_csv(out / "analysis/statistical_pairs.csv")) == 216
    assert stats["holm"]["planned"] == stats["holm"]["observed"] == 6
    reference = {
        "random_solver": ("4538205411/8589934592", "-17/120", "FAIL"),
        "rule_based": ("1/2048", "-1/2", "FAIL"),
        "ela_knn": ("1/8388608", "1", "PASS"),
    }
    for comparison in stats["comparisons"]:
        p_expected, ratio_expected, gate_expected = reference[comparison["policy"]]
        assert (comparison["p_raw_exact"], comparison["ratio_of_sums_exact"],
                comparison["gate2_simulated_raw"], comparison["gate2_simulated_holm"]) == (
                    p_expected, ratio_expected, gate_expected, gate_expected)
    assert read_json(out / "handoff/eligibility.json")["training_allowed"] is False
    assert not (out / "handoff/training_index.csv").exists()


def test_p4_08_only_cost_comparable_recorded_replays(e2):
    _, _, out = e2
    coverage = read_csv(out / "coverage.csv")
    by_key = {(int(row["budget"]), row["policy"]): row for row in coverage}
    assert len(by_key) == len(coverage)
    for budget in BUDGETS:
        for policy in ("sbs", "vbs", *POLICIES):
            row = by_key[(budget, policy)]
            assert row["status"] == "EVALUATED"
            assert row["estimated_selection_overhead_fe"] == ""
            assert row["estimated_selection_overhead_wall_seconds"] == ""
            assert float(row["known_mean_charged_fe"]) == budget - 50
            assert float(row["known_mean_wall_seconds"]) == 6
        assert by_key[(budget, "vbs")]["cost_comparison"] == "ORACLE_REFERENCE_ONLY"
        for policy in EXPLORATORY:
            row = by_key[(budget, policy)]
            assert row["status"] == "NOT_RUN" and row["reason"]
            assert row["estimated_selection_overhead_fe"] == ""
        for row in (r for r in coverage if int(r["budget"]) == budget):
            assert row["eligible_for_deployment"].lower() == "false"
            assert row["time_to_target"] == "N/A"


def test_p4_09_absent_or_unauthorized_observed_matrix_is_blocked(research_dir, e2):
    data, _, _ = e2
    for name, provided in (("absent", None), ("without-permission", data)):
        out = data.root / ("p4-" + name)
        result = invoke(research_dir, out, provided, kind="observed")
        assert result.returncode == 2, result.stdout + result.stderr
        status = read_json(out / "run_status.json")
        assert status["status"] == "BLOCKED" and status["real_acceptance"] == "BLOCKED"
        assert status["analysis_status"] == "NOT_RUN" and status["reasons"]
        assert not (out / "analysis").exists()
        assert read_json(out / "handoff/eligibility.json")["training_allowed"] is False
        decision = read_json(out / "scientific_decision.json")
        assert decision["official_result"] == "NOT_EVALUATED" and decision["reasons"]
        assert all(info["gate1"] == info["gate2"] == "NOT_EVALUATED"
                   for info in decision["budgets"].values())
        assert not (out / "handoff/training_index.csv").exists()
        assert_zero_consumption(out)


def authorization_record(data, research_dir, *, allow_training=False):
    """Test-only authorization covering synthetic input bytes and an observed label."""
    return {
        "schema_version": "solverscout.p4.authorization/1",
        "source": "synthetic-test-fixture-only", "permission_ref": "test-permission-only",
        "authorized_at": "2026-01-01T00:00:00+00:00", "prior_observation_at": None,
        "producer_commit": PRODUCER_SHA, "ela_path": "landscape_features", "seed_count": 10,
        "allow_analysis": True, "allow_training": allow_training,
        "files": file_hashes(input_files(data, research_dir)), "professor_decision": None,
    }


def test_p4_07_observed_label_never_authorizes_gate2_or_deployment(research_dir, e2):
    # Synthetic test-only data with label "observed" to ensure output handling.
    data, _, _ = e2
    auth = data.root / "p4-test-authorization.json"
    auth.write_text(json.dumps(authorization_record(data, research_dir)), encoding="utf-8")
    out = data.root / "p4-observed-label-test"
    run = invoke(research_dir, out, data, kind="observed", authorization=auth)
    assert run.returncode == 0, run.stdout + run.stderr
    stats = read_json(out / "analysis/statistics.json")
    assert stats["research_result"] == stats["gate2"] == "NOT_EVALUATED"
    assert len(stats["comparisons"]) == 6
    assert all(c["gate2_simulated_raw"] == c["gate2_simulated_holm"] == "NOT_EVALUATED"
               for c in stats["comparisons"])
    handoff = read_json(out / "handoff/eligibility.json")
    assert handoff["official_gate2"] == "NOT_EVALUATED"
    assert handoff["training_allowed"] is False and not (out / "handoff/training_index.csv").exists()
    decision = read_json(out / "scientific_decision.json")
    assert decision["official_result"] == "NOT_EVALUATED"
    assert decision["research_result"] == "NOT_EVALUATED"
    assert decision["review_status"] == "PENDING_PROFESSOR_REVIEW"
    assert all(info["gate2"] == "NOT_EVALUATED" for info in decision["budgets"].values())
    assert all(row["eligible_for_deployment"].lower() == "false" for row in read_csv(out / "coverage.csv"))


def test_p4_09_authorized_training_handoff_excludes_held_out_family(research_dir, e2):
    # Synthetic test-only contract probe. No actual professor observations are used.
    data, rows, _ = e2
    auth = data.root / "p4-test-training-authorization.json"
    auth.write_text(json.dumps(authorization_record(data, research_dir, allow_training=True)), encoding="utf-8")
    out = data.root / "p4-training-index-test"
    result = invoke(research_dir, out, data, kind="observed", authorization=auth)
    assert result.returncode == 0, result.stdout + result.stderr
    handoff = read_json(out / "handoff/eligibility.json")
    assert handoff["status"] == "ELIGIBLE_FOR_OFFLINE_TRAINING"
    assert handoff["training_allowed"] is True
    assert handoff["official_gate2"] == "NOT_EVALUATED"
    assert handoff["producer_commit"] == PRODUCER_SHA
    assert handoff["analyzer_commit"] == R4_SHA
    assert handoff["product_commit"] == git_head(ROOT)
    for key in map(str, BUDGETS):
        assert handoff["budgets"][key]["eligible"] is True
        assert handoff["budgets"][key]["deployment_eligible"] is False
    index = read_csv(out / "handoff/training_index.csv")
    assert len(index) == 8640
    assert len({(row["fold_id"], row["run_key"]) for row in index}) == len(index)
    run_by_key = {row["run_key"]: row for row in rows}
    matrix_sha = digest(data.matrix)
    for entry in index:
        origin = run_by_key[entry["run_key"]]
        assert entry["instance_id"] == origin["instance_id"]
        assert entry["test_family"] != origin["family"]
        assert entry["solver_id"] == origin["solver_id"]
        assert int(entry["budget"]) == origin["budget"] and int(entry["seed"]) == origin["seed"]
        assert entry["algorithm_id"] == origin["solver_card"]["algorithm_id"]
        assert entry["config_id"] == origin["solver_card"]["config_id"]
        assert entry["matrix_sha256"] == matrix_sha
        assert rows[int(entry["source_line"]) - 1] == origin
        serialized = json.dumps(origin["landscape_features"], sort_keys=True, separators=(",", ":"),
                                ensure_ascii=False, allow_nan=False).encode("utf-8")
        assert entry["profile_sha256"] == sha256(serialized).hexdigest()
    grouped = Counter((int(row["budget"]), row["test_family"]) for row in index)
    assert len(grouped) == 8 and set(grouped.values()) == {1080}
    assert not any(row["eligible_for_deployment"].lower() == "true" for row in read_csv(out / "coverage.csv"))


def test_p4_09_authorization_bound_to_input_bytes(research_dir, e2):
    data, _, _ = e2
    permission = authorization_record(data, research_dir, allow_training=True)
    permission["files"]["metadata"] = "0" * 64
    auth = data.root / "p4-test-wrong-digest-authorization.json"
    auth.write_text(json.dumps(permission), encoding="utf-8")
    out = data.root / "p4-digest-mismatch"
    result = invoke(research_dir, out, data, kind="observed", authorization=auth)
    assert result.returncode == 2, result.stdout + result.stderr
    assert read_json(out / "run_status.json")["status"] == "BLOCKED"
    assert read_json(out / "run_status.json")["analysis_status"] == "NOT_RUN"
    assert not (out / "analysis").exists()
    assert not (out / "handoff/training_index.csv").exists()
    assert_zero_consumption(out)


def test_p4_09_gate2_negative_result_remains_visible(research_dir, fixture_modules, matrix):
    r4 = fixture_modules[3]
    rows = r4._scenario_f(matrix.fixture_rows())
    out = run_case(research_dir, matrix, rows, "p4-negative-F")
    status = read_json(out / "run_status.json")
    assert status["status"] == "COMPLETE"
    stats = read_json(out / "analysis/statistics.json")
    assert stats["status"] == "COMPLETE" and stats["gate2"] == "NOT_EVALUATED"
    assert all(stats["budgets"][str(budget)]["gate2_simulated_raw"] ==
               stats["budgets"][str(budget)]["gate2_simulated_holm"] == "FAIL" for budget in BUDGETS)
    assert len(stats["comparisons"]) == 6
    assert all(comparison["gate2_simulated_raw"] == comparison["gate2_simulated_holm"] == "FAIL"
               for comparison in stats["comparisons"])
    official = read_json(out / "scientific_decision.json")
    assert official["official_result"] == "NOT_EVALUATED"
    assert all(record["gate1"] == "PASS" and record["gate2"] == "NOT_EVALUATED"
               and record["gate2_simulated_raw"] == record["gate2_simulated_holm"] == "FAIL"
               for record in official["budgets"].values())


def test_p4_10_repeat_outputs_and_refuse_overwrite(research_dir, e2):
    data, _, original = e2
    before = file_hashes(input_files(data, research_dir))
    old_outputs = {path.relative_to(original): digest(path) for path in original.rglob("*") if path.is_file()}
    manifest = read_json(original / "output_hashes.json")
    assert set(manifest) == {str(path) for path in old_outputs if path.name != "output_hashes.json"}
    for name, metadata in manifest.items():
        assert metadata["sha256"] == old_outputs[Path(name)]
        assert metadata["bytes"] == (original / name).stat().st_size
    repeat = data.root / "p4-e2-repeat"
    result = invoke(research_dir, repeat, data)
    assert result.returncode == 0, result.stdout + result.stderr
    for filename in ANALYTIC_FILES:
        assert (original / "analysis" / filename).read_bytes() == (repeat / "analysis" / filename).read_bytes()
    for name in ("summary.json", "policy_summary.json", "statistics.json", "validation.json"):
        assert read_json(original / "analysis" / name) == read_json(repeat / "analysis" / name)
    rerun = invoke(research_dir, original, data)
    assert rerun.returncode == 2
    link = data.root / "p4-replay-link"
    link.symlink_to(original, target_is_directory=True)
    assert invoke(research_dir, link, data).returncode == 2
    assert {path.relative_to(original): digest(path) for path in original.rglob("*") if path.is_file()} == old_outputs
    assert file_hashes(input_files(data, research_dir)) == before


def test_p4_10_detects_changed_metadata_after_genuine_analyzer_run(research_dir, fixture_modules, matrix, monkeypatch):
    # Exercise the wrapper's before/after checks beyond the analyzer's internal
    # matrix binding. The injected change is limited to disposable metadata.
    rows = fixture_modules[2]._scenario_e(matrix.fixture_rows(), both=True)
    matrix.write_rows(rows)
    auth = matrix.root / "p4-test-changing-input-authorization.json"
    auth.write_text(json.dumps(authorization_record(matrix, research_dir, allow_training=True)), encoding="utf-8")
    output = matrix.root / "p4-input-drift"
    spec = importlib.util.spec_from_file_location("p4_test_runtime", SCRIPT)
    wrapper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(wrapper)
    original_analyzer = wrapper._run_analyzer

    def mutate_after_analysis(*args):
        code = original_analyzer(*args)
        assert code == 0
        with matrix.metadata.open("ab") as stream:
            stream.write(b"\n")
        return code

    monkeypatch.setattr(wrapper, "_run_analyzer", mutate_after_analysis)
    code = wrapper.main(arguments(research_dir, output, matrix, kind="observed", authorization=auth))
    assert code == 1
    assert read_json(output / "analysis/validation.json")["status"] == "PASS"
    intake = read_json(output / "intake.json")
    assert intake["unchanged"] is False and intake["analyzer_hashes_match"] is True
    assert intake["before"]["metadata"]["sha256"] != intake["after"]["metadata"]["sha256"]
    status = read_json(output / "run_status.json")
    assert status["status"] == "REJECTED" and "INPUT_CHANGED" in status["reasons"]
    assert status["input_binding_verified"] is False
    assert read_json(output / "handoff/eligibility.json")["training_allowed"] is False
    assert not (output / "handoff/training_index.csv").exists()
    assert_zero_consumption(output)
