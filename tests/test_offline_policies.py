"""Replay R3 acceptance fixtures without running a solver or recomputing an objective."""

from __future__ import annotations

import builtins
from collections import Counter
from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path
from random import Random
import socket
import subprocess
import sys
from types import SimpleNamespace

import pytest

import test_eval_policies as r2
import test_validate_performance_matrix as r1


ROOT = Path(__file__).resolve().parents[1]
LOW, HIGH = 10_000, 20_000
FIRST = 1405
ABC, CMA_ES, DE, PSO = r1.SOLVERS
POLICIES = ("random_solver", "rule_based", "ela_knn")
RANDOM, RULE, KNN = POLICIES
FEATURES = (
    "linear_model_r2", "quadratic_model_r2", "interaction_strength",
    "objective_skewness", "objective_excess_kurtosis", "objective_correlation_mean",
)
WINNERS = {5: ABC, 10: CMA_ES, 20: DE}
COORDINATES = {5: 0.1, 10: 0.5, 20: 0.9}
R3_TABLES = ("policy_folds.json", "predictions.csv", "policy_instances.csv", "policy_summary.csv")
EXPECTED = {
    RANDOM: ((78, 87, 96, 99), Fraction(167, 600), Fraction(-17, 120), Fraction(61, 240), 86,
             "24dbf817f90c5e6d49157d4df94f3e95b70b228ecf22bcad9839ee8e30bdb0c0"),
    RULE: ((0, 120, 240, 0), Fraction(7, 20), Fraction(-1, 2), Fraction(0), 0,
           "7cf72844d50e7d7fdbdb8b38a9de3a8834d282fe1d371f51d7d2b8cefd59951e"),
    KNN: ((120, 120, 120, 0), Fraction(1, 20), Fraction(1), Fraction(1), 360,
          "2236ed42375ad183b3beb608850184c76a4e0dc1536ac6df94a0de340bf7bc28"),
}


@pytest.fixture
def matrix():
    data = r1.ValidatePerformanceMatrixTests()
    data.setUp()
    data.mode = "full"
    data.write_metadata(worker_count=8)
    try:
        yield data
    finally:
        data.doCleanups()


def _scenario_e(rows, *, both=False, swap_high=False):
    swapped = {5: DE, 10: CMA_ES, 20: ABC}
    for row in rows:
        dimension = row["dimensions"]
        row["landscape_features"].update(linear_model_r2=COORDINATES[dimension], objective_skewness=0.0)
        if row["budget"] == LOW or both:
            order = swapped if swap_high and row["budget"] == HIGH else WINNERS
            value = 0.05 if row["solver_id"] == order[dimension] else 0.35
        else:
            value = 0.05 if row["solver_id"] == r2.WINNERS[row["family"]] else 0.149999
        r2._regret(row, value)
    return rows


def _args(data, output, *, enabled=True, ela_path="landscape_features"):
    args = r2._args(data, output)
    args[args.index("--ela-path") + 1] = ela_path
    if enabled:
        args.append("--with-policies")
    return args


def _invoke(data, output, *, enabled=True, ela_path="landscape_features", no_site=False):
    python_flags = ["-B", "-S"] if no_site else ["-B"]
    return subprocess.run(
        [sys.executable, *python_flags, str(r2.ANALYZER), *_args(data, output, enabled=enabled, ela_path=ela_path)],
        cwd=ROOT, capture_output=True, text=True, check=False, timeout=30,
        env={**os.environ, "PYTHONPATH": ""},
    )


def _run(data, rows, name, *, exit_code=0, validate=True, ela_path="landscape_features"):
    output = data.root / name
    data.write_rows(rows)
    if validate:
        data.output = data.root / f"{name}-r1"
        data.ela_path = ela_path
        result = data.invoke(no_site=True)
        assert result.returncode == 0, result.stdout + result.stderr
        validation = r2._json(data.output / "validation.json")
        assert validation["status"] == "PASS" and validation["all_sections_validated"]
    result = _invoke(data, output, ela_path=ela_path)
    assert result.returncode == exit_code, result.stdout + result.stderr
    if validate:
        for filename in ("validation.json", "issues.csv"):
            assert (output / filename).read_bytes() == (data.output / filename).read_bytes()
    return output


def _summary(output):
    return r2._json(output / "policy_summary.json")


def _predictions(output, budget=LOW, policy=None, family=None):
    return [
        row for row in r2._filter_budget(output / "predictions.csv", budget)
        if (policy is None or row["policy"] == policy) and (family is None or row["test_family"] == family)
    ]


def _folds(output, budget=LOW):
    return [fold for fold in r2._json(output / "policy_folds.json")["folds"] if fold["budget"] == budget]


def _group(output, policy, budget=LOW, group_type="budget", group="all"):
    return next(
        entry for entry in _summary(output)["groups"]
        if (entry["budget"], entry["policy"], entry["group_type"], str(entry["group"]))
        == (budget, policy, group_type, str(group))
    )


def _same_budget(left, right, budget):
    assert _folds(left, budget) == _folds(right, budget)
    for filename in R3_TABLES[1:]:
        assert r2._filter_budget(left / filename, budget) == r2._filter_budget(right / filename, budget)


def _assert_counts(output, permitted_budgets):
    folds = r2._json(output / "policy_folds.json")["folds"]
    assert len(folds) == 4 * len(permitted_budgets)
    assert [row["budget"] for row in folds] == [budget for budget in permitted_budgets for _ in range(4)]
    for filename, rows_per_budget in zip(R3_TABLES[1:], (1080, 108, 24), strict=True):
        counts = Counter(int(row["budget"]) for row in r2._csv(output / filename))
        assert counts == dict.fromkeys(permitted_budgets, rows_per_budget)


@pytest.fixture
def scenario_e(matrix):
    rows = _scenario_e(matrix.fixture_rows())
    return rows, _run(matrix, rows, "E")


@pytest.fixture
def scenario_e2(matrix):
    rows = _scenario_e(matrix.fixture_rows(), both=True)
    return rows, _run(matrix, rows, "E2")


def _assert_e_numbers(output, budget):
    for policy, (counts, nr, ratio, mean_ratio, successes, digest) in EXPECTED.items():
        decisions = _predictions(output, budget, policy)
        selected = Counter(row["solver_id"] for row in decisions)
        assert len(decisions) == len({row["decision_key"] for row in decisions}) == 360
        assert tuple(selected[solver] for solver in r1.SOLVERS) == counts
        lines = sorted(decisions, key=lambda row: (row["instance_id"], int(row["seed"])))
        payload = "".join(f"{row['instance_id']}|{int(row['seed'])}|{row['solver_id']}\n" for row in lines)
        assert sha256(payload.encode()).hexdigest() == digest

        group = _group(output, policy, budget)
        for field, expected in {
            "mean_policy_nr": nr, "ratio_of_sums": ratio, "mean_defined_ratios": mean_ratio,
        }.items():
            assert Fraction(group[f"{field}_exact"]) == expected
            assert group[field] == pytest.approx(float(expected))
        assert group["complete_pairs"] == group["instances"] == 36
        assert group["expected_decisions"] == group["selected_decisions"] == 360
        assert group["missing_decisions"] == 0
        assert group["defined_ratios"] == 24 and group["zero_gap_count"] == 12
        assert group["target_rates"]["0.10"] == {
            "successes": successes, "total": 360, "rate": successes / 360,
        }
        assert group["target_rates"]["0.01"] == {"successes": 0, "total": 360, "rate": 0}


def test_c01_e_cli_counts_values_and_decision_digests(scenario_e):
    _, output = scenario_e
    validation = r2._json(output / "validation.json")
    assert validation["mode"] == "full" and validation["unique_keys"] == 2880
    baseline = r2._json(output / "summary.json")
    assert baseline["budgets"]["10000"]["mean_gap_exact"] == "1/5"
    assert baseline["budgets"]["10000"]["mean_vbs_nr"] == 0.05
    assert baseline["budgets"]["20000"]["mean_gap_exact"] == "99999/1000000"
    assert _summary(output)["status"] == "COMPLETE"
    assert _summary(output)["budgets"]["20000"]["status"] == "SKIPPED_GATE1"
    assert [row["sbs_solver"] for row in r2._filter_budget(output / "folds.csv", LOW)] == [ABC] * 4
    for row in r2._filter_budget(output / "folds.csv", LOW):
        assert json.loads(row["training_means"]) == {ABC: 0.25, CMA_ES: 0.25, DE: 0.25, PSO: 0.35}
    assert [fold["active_features"] for fold in _folds(output)] == [["linear_model_r2"]] * 4
    _assert_counts(output, (LOW,))
    _assert_e_numbers(output, LOW)
    first = next(row for row in _predictions(output, policy=RANDOM)
                 if (row["instance_id"], int(row["seed"])) == ("sphere_5d_0", FIRST))
    assert first["solver_id"] == CMA_ES
    assert json.loads(first["evidence"])["selection_seed"] == 2929733559


def test_c01_gate_rejection_does_not_train_or_invoke_policies(matrix, monkeypatch):
    from scripts import eval_policies, offline_policies

    calls = Counter()

    def watch(name, function):
        def counted(*args, **kwargs):
            calls[name] += 1
            return function(*args, **kwargs)
        return counted

    for name in ("train_knn", "predict_knn", "random_solver", "rule_based"):
        monkeypatch.setattr(offline_policies, name, watch(name, getattr(offline_policies, name)))
    matrix.write_rows(_scenario_e(matrix.fixture_rows()))
    assert eval_policies.main(_args(matrix, matrix.root / "counted")) == 0
    assert calls == {"train_knn": 4, "predict_knn": 360, "random_solver": 360, "rule_based": 360}


def test_c02_both_gate_rejections_need_no_numpy_or_predictions(matrix):
    rows = matrix.fixture_rows()
    for row in rows:
        first = row["seed"] < 1410
        value = {ABC: 0 if first else 0.4, CMA_ES: 0.4 if first else 0, DE: 0.8, PSO: 0.8}[row["solver_id"]]
        r2._regret(row, value)
    matrix.write_rows(rows)
    output = matrix.root / "both-rejected"
    result = _invoke(matrix, output, no_site=True)
    assert result.returncode == 0, result.stdout + result.stderr
    summary = _summary(output)
    assert summary["status"] == "SKIPPED_GATE1"
    assert summary["numpy_version"] is None
    assert [entry["status"] for entry in summary["budgets"].values()] == ["SKIPPED_GATE1"] * 2
    assert not any((output / filename).exists() for filename in R3_TABLES)


def test_c02_exact_gate_threshold_permits_low_budget(matrix):
    # Keep B's exact NR while supplying E's nonconstant features to exercise all admitted policies.
    rows = _scenario_e(matrix.fixture_rows())
    for row in rows:
        best = row["solver_id"] == r2.WINNERS[row["family"]]
        r2._regret(row, 0.05 if best else (0.15 if row["budget"] == LOW else 0.149999))
    output = _run(matrix, rows, "gate-margin")
    assert r2._json(output / "summary.json")["budgets"]["10000"]["mean_gap_exact"] == "1/10"
    assert _summary(output)["budgets"]["20000"]["status"] == "SKIPPED_GATE1"
    _assert_counts(output, (LOW,))


def test_c02_missing_high_budget_retains_every_low_budget_result(matrix, scenario_e):
    rows, original = scenario_e
    missing = next(row for row in rows if row["budget"] == HIGH)
    r1.mark_failed(missing)
    output = _run(matrix, rows, "missing-high", exit_code=1)
    summary = _summary(output)
    assert summary["status"] == "PARTIAL"
    assert summary["budgets"]["20000"]["status"] == "NOT_EVALUABLE"
    assert summary["budgets"]["20000"]["reason"] == "MISSING_NUMERIC_OUTCOME"
    _assert_counts(output, (LOW,))
    _same_budget(original, output, LOW)


def test_c03_e2_budgets_keep_separate_choices_and_results(matrix, scenario_e2):
    rows, original = scenario_e2
    _assert_counts(original, (LOW, HIGH))
    source = {row["run_key"]: row for row in rows}
    for budget in (LOW, HIGH):
        _assert_e_numbers(original, budget)
        for row in _predictions(original, budget):
            key = f"{row['instance_id']}|{row['solver_id']}|{budget}|{row['seed']}"
            assert row["run_key"] == key
            assert int(row["charged_fe"]) == source[key]["objective_evaluations_charged_total"] == budget - 50
    output = _run(matrix, _scenario_e(rows, both=True, swap_high=True), "swapped-high")
    _same_budget(original, output, LOW)
    expected_high = {5: DE, 10: CMA_ES, 20: ABC}
    for row in _predictions(output, HIGH, KNN):
        assert row["solver_id"] == expected_high[int(row["dimension"])]
    assert any(first["solver_id"] != second["solver_id"] for first, second in
               zip(_predictions(original, HIGH, KNN), _predictions(output, HIGH, KNN), strict=True))


def test_c04_matches_real_product_random_and_dimension_rule(scenario_e2):
    from p_mc_optimizer.selection.policies import derive_seed, propose_baseline
    from scripts import offline_policies

    rows, output = scenario_e2
    hashes = {row["instance_id"]: row["problem_math_hash"] for row in rows}
    low, high = (_predictions(output, budget, RANDOM) for budget in (LOW, HIGH))
    assert len(low) == 360
    for first, second in zip(low, high, strict=True):
        instance, seed = first["instance_id"], int(first["seed"])
        policy = SimpleNamespace(selection_policy=RANDOM, master_seed=seed)
        revision = SimpleNamespace(problem_math_hash=hashes[instance])
        expected = propose_baseline(policy, revision).candidates[0].algorithm_id
        assert (first["instance_id"], first["seed"]) == (second["instance_id"], second["seed"])
        assert first["solver_id"] == second["solver_id"] == expected
        assert json.loads(first["evidence"])["selection_seed"] == derive_seed(seed, hashes[instance], "selection")
    for dimension, expected in ((5, DE), (10, DE), (11, CMA_ES), (20, CMA_ES)):
        policy = SimpleNamespace(selection_policy=RULE)
        revision = SimpleNamespace(spec=SimpleNamespace(variables=[None] * dimension))
        assert propose_baseline(policy, revision).candidates[0].algorithm_id == expected
        assert offline_policies.rule_based(dimension)["solver_id"] == expected
    for budget in (LOW, HIGH):
        assert {int(row["dimension"]): row["solver_id"] for row in _predictions(output, budget, RULE)} == {
            5: DE, 10: DE, 20: CMA_ES,
        }


def test_c04_c12_shuffled_matrix_has_deterministic_analytical_artifacts(matrix, scenario_e2):
    rows, original = scenario_e2
    Random(20063).shuffle(rows)
    output = _run(matrix, rows, "shuffled")
    for filename in R3_TABLES:
        assert (original / filename).read_bytes() == (output / filename).read_bytes()
    before, after = _summary(original), _summary(output)
    assert before["budgets"] == after["budgets"] and before["groups"] == after["groups"]
    assert before["files"]["matrix"]["sha256"] != after["files"]["matrix"]["sha256"]


def _sphere_fold(output):
    return next(fold for fold in _folds(output) if fold["test_family"] == "sphere")


def test_c05_held_out_outcomes_change_scoring_without_changing_training(matrix, scenario_e):
    rows, original = scenario_e
    for row in rows:
        if (row["budget"], row["family"]) == (LOW, "sphere"):
            r2._regret(row, float(Fraction(str(row["normalized_regret"])) + Fraction(1, 5)))
    output = _run(matrix, rows, "held-out-outcomes")
    assert _sphere_fold(output) == _sphere_fold(original)
    for budget in (LOW, HIGH):
        baseline = (r2._json(path / "summary.json")["budgets"][str(budget)] for path in (original, output))
        assert [row["gate1"] for row in baseline] == (["PASS"] * 2 if budget == LOW else ["FAIL"] * 2)
    for prior, updated in zip(_predictions(original, family="sphere"), _predictions(output, family="sphere"), strict=True):
        assert {k: v for k, v in prior.items() if k != "normalized_regret"} == {
            k: v for k, v in updated.items() if k != "normalized_regret"
        }
        assert Fraction(updated["normalized_regret"]) - Fraction(prior["normalized_regret"]) == Fraction(1, 5)


def _first_sphere_key(row):
    return (row["instance_id"], int(row["budget"]), int(row["seed"])) == ("sphere_5d_0", LOW, FIRST)


def test_c06_changing_one_test_seed_changes_only_one_knn_decision(matrix, scenario_e):
    rows, original = scenario_e
    for row in rows:
        if _first_sphere_key(row):
            row["landscape_features"]["linear_model_r2"] = 0.9
    output = _run(matrix, rows, "one-profile-changed")
    assert _sphere_fold(output) == _sphere_fold(original)
    changes = [(prior, updated)
               for prior, updated in zip(_predictions(original), _predictions(output), strict=True)
               if prior != updated]
    assert len(changes) == 1
    prior, updated = changes[0]
    assert _first_sphere_key(updated) and updated["policy"] == KNN
    assert (prior["solver_id"], updated["solver_id"]) == (ABC, DE)


def test_c06_changing_all_held_out_profiles_cannot_change_training(matrix, scenario_e):
    rows, original = scenario_e
    for row in rows:
        if (row["budget"], row["family"]) == (LOW, "sphere"):
            row["landscape_features"].update(linear_model_r2=0.9, quadratic_model_r2=0.7,
                                              objective_correlation_mean=0.4)
    output = _run(matrix, rows, "all-held-out-profiles-changed")
    assert _sphere_fold(output) == _sphere_fold(original)
    assert {row["solver_id"] for row in _predictions(output, policy=KNN, family="sphere")} == {DE}


def test_c07_training_only_medians_population_scale_distances_and_mean_loss():
    from math import sqrt

    from scripts import offline_policies

    training = {
        "d": [{"linear_model_r2": 5, "objective_skewness": 600, "interaction_strength": 1},
              {"linear_model_r2": 7, "objective_skewness": None, "interaction_strength": 1}],
        "c": [{"linear_model_r2": 4, "objective_skewness": None, "interaction_strength": 1}],
        "b": [{"linear_model_r2": 2, "objective_skewness": 200, "interaction_strength": 1}],
        "a": [{"linear_model_r2": 0, "objective_skewness": 0, "interaction_strength": 1}],
    }
    means = {instance: {ABC: Fraction(int(instance in {"a", "d"})), CMA_ES: Fraction(1, 10),
                        DE: Fraction(9, 10), PSO: Fraction(9, 10)} for instance in training}
    model = offline_policies.train_knn(training, means)
    assert list(model.active_features) == ["linear_model_r2", "objective_skewness"]
    query = {"linear_model_r2": 3, "objective_skewness": None}
    prediction = offline_policies.predict_knn(model, query)
    evidence = prediction["evidence"]
    assert prediction["solver_id"] == CMA_ES
    assert evidence["solver_ties"] == [CMA_ES]
    assert [row["instance_id"] for row in evidence["neighbors"]] == ["b", "c", "a"]
    distances = [row["distance_squared"] for row in evidence["neighbors"]]
    assert distances == pytest.approx([0.2, 0.2, 1.8 + 40_000 / 47_500])
    assert evidence["scores"] == pytest.approx({ABC: 1 / 3, CMA_ES: 0.1, DE: 0.9, PSO: 0.9})
    stats = model.feature_statistics
    linear, skew = stats["linear_model_r2"], stats["objective_skewness"]
    assert (linear["mean"], linear["scale"]) == pytest.approx((3, sqrt(5)))
    assert (skew["mean"], skew["scale"], skew["imputation_median"]) == pytest.approx((250, sqrt(47_500), 200))
    assert skew["missing_count"] == 1
    assert evidence["imputed_features"] == {"objective_skewness": 200}
    assert stats["interaction_strength"]["reason"] == "CONSTANT"
    assert stats["quadratic_model_r2"]["reason"] == "ALL_MISSING"
    for scores in means.values():
        scores[ABC] = Fraction(1, 10)
    tie = offline_policies.predict_knn(offline_policies.train_knn(training, means), query)
    assert tie["solver_id"] == ABC and tie["evidence"]["solver_ties"] == [ABC, CMA_ES]


def test_c08_missing_single_profile_decision_preserves_partial_coverage(matrix, scenario_e):
    rows, original = scenario_e
    for row in rows:
        if _first_sphere_key(row):
            row["landscape_features"].update(dict.fromkeys(FEATURES), objective_correlation_max=0.4)
    output = _run(matrix, rows, "one-unusable-profile", exit_code=1)
    _assert_counts(output, (LOW,))
    assert _summary(output)["status"] == "PARTIAL"
    decisions = _predictions(output, policy=KNN)
    missing, = (row for row in decisions if not row["solver_id"])
    assert _first_sphere_key(missing)
    assert missing["status"] == "NOT_EVALUABLE" and missing["reason"] == "NO_OBSERVED_ACTIVE_FEATURE"
    assert not missing["run_key"] and not missing["normalized_regret"]
    assert sum(bool(row["solver_id"]) for row in decisions) == 359
    group = _group(output, KNN)
    assert group["status"] == "NOT_EVALUABLE" and group["complete_pairs"] == 35
    assert group["expected_decisions"] == 360 and group["selected_decisions"] == 359
    assert group["missing_decisions"] == 1
    assert group["missing_decision_reasons"] == {"NO_OBSERVED_ACTIVE_FEATURE": 1}
    assert group["mean_policy_nr"] is None and group["target_rates"] is None
    assert _group(output, KNN, group_type="family", group="ackley")["complete_pairs"] == 9
    sphere, = (row for row in r2._csv(output / "policy_instances.csv")
               if row["instance_id"] == "sphere_5d_0" and row["policy"] == KNN)
    assert int(sphere["valid_seeds"]) == 9 and not sphere["policy_nr"] and not sphere["improvement"]
    assert not sphere["gap_closed"] and sphere["status"] == "NOT_EVALUABLE"
    for policy in (RANDOM, RULE):
        assert _predictions(original, policy=policy) == _predictions(output, policy=policy)
        assert _group(original, policy) == _group(output, policy)


def test_c08_all_constant_training_features_never_fall_back(matrix):
    rows = _scenario_e(matrix.fixture_rows())
    for row in rows:
        row["landscape_features"].update({field: 0.25 for field in FEATURES})
    output = _run(matrix, rows, "all-constant-training", exit_code=1)
    _assert_counts(output, (LOW,))
    decisions = _predictions(output, policy=KNN)
    assert len(decisions) == 360
    assert all(row["status"] == "NOT_EVALUABLE" and not row["solver_id"] and not row["run_key"]
               and row["reason"] == "NO_USABLE_TRAIN_FEATURES" for row in decisions)
    assert all(not fold["active_features"] for fold in _folds(output))
    assert _group(output, KNN)["complete_pairs"] == 0
    assert _group(output, RANDOM)["complete_pairs"] == _group(output, RULE)["complete_pairs"] == 36


def test_c09_selected_timeout_preserves_nr_and_uses_only_recorded_time_and_fe(matrix, scenario_e):
    rows, original = scenario_e
    timeout = next(row for row in rows if _first_sphere_key(row) and row["solver_id"] == ABC)
    timeout.update(run_status="timed_out", job_status="failed", termination_reason="time_budget",
                   main_success=False, elapsed_wall_seconds=None, worker_elapsed_seconds=200.0)
    r1.set_evaluations(timeout, 9850, unknown=50)
    output = _run(matrix, rows, "timeout-with-nr")
    group = _group(output, KNN)
    assert group["mean_policy_nr"] == _group(original, KNN)["mean_policy_nr"] == 0.05
    replay = next(row for row in _predictions(output, policy=KNN) if _first_sphere_key(row))
    assert replay["run_key"] == timeout["run_key"] and replay["run_status"] == "timed_out"
    assert int(replay["charged_fe"]) == 9900
    assert not replay["elapsed_wall_seconds"] and replay["wall_time_reason"] == "WALL_TIME_NOT_RECORDED"
    assert group["status_counts"] == {"completed": 359, "timed_out": 1}
    assert group["wall_time_count"] == 359 and group["mean_wall_seconds"] == 6
    assert group["mean_charged_fe"] == pytest.approx((359 * 9950 + 9900) / 360)
    assert group["target_rates"]["0.10"] == {"successes": 359, "total": 360, "rate": 359 / 360}
    assert group["first_evaluation_to_target"] == group["first_wall_seconds_to_target"] == "N/A"


def test_c09_numeric_failure_and_nr_greater_than_one_are_not_discarded(matrix):
    rows = _scenario_e(matrix.fixture_rows())
    failure = next(row for row in rows if _first_sphere_key(row) and row["solver_id"] == ABC)
    failure.update(run_status="failed", job_status="failed", main_success=False, worker_exception="ValueError")
    r2._regret(failure, 1.5)
    output = _run(matrix, rows, "failed-with-nr")
    replay = next(row for row in _predictions(output, policy=KNN) if _first_sphere_key(row))
    assert replay["run_key"] == failure["run_key"] and replay["run_status"] == "failed"
    assert float(replay["normalized_regret"]) == 1.5
    sphere = _group(output, KNN, group_type="family", group="sphere")
    assert sphere["complete_pairs"] == 9 and sphere["status_counts"]["failed"] == 1
    assert sphere["target_rates"]["0.10"]["successes"] == 89
    assert sphere["target_rates"]["0.10"]["total"] == 90
    assert Fraction(sphere["mean_policy_nr_exact"]) == Fraction(119, 1800)


def test_c10_exact_gap_ratios_preserve_negative_zero_and_above_one(scenario_e):
    from scripts import offline_policies

    benchmark = (Fraction(".35"), Fraction(".20"))
    assert offline_policies.comparison(*benchmark, Fraction(".05"))["gap_closed"] == 2
    assert offline_policies.comparison(*benchmark, Fraction(".50"))["gap_closed"] == -1
    zero = offline_policies.comparison(Fraction(".05"), Fraction(".05"), Fraction(".35"))
    assert zero["zero_gap"] is True and zero["gap_closed"] is None
    assert zero["improvement"] == Fraction("-.30") and zero["reason"] == "ZERO_SBS_VBS_GAP"
    _, output = scenario_e
    for policy in POLICIES:
        dimension = _group(output, policy, group_type="dimension", group=5)
        assert dimension["complete_pairs"] == dimension["zero_gap_count"] == 12
        assert dimension["defined_ratios"] == 0
        assert dimension["ratio_of_sums"] is dimension["mean_defined_ratios"] is None
    rule = _group(output, RULE)
    assert Fraction(rule["sum_improvement_exact"]) == Fraction("-3.6")
    assert Fraction(rule["sum_gap_exact"]) == Fraction("7.2")
    assert rule["ratio_of_sums"] == -0.5 and rule["mean_defined_ratios"] == 0


@pytest.mark.parametrize(("invalid", "issue_code"), (
    ("pilot", "MISSING_KEY"), ("hash", "RUNNER_HASH_MISMATCH"), ("ela", "ela_group_mismatch"),
))
def test_c11_invalid_matrix_is_rejected_by_real_r1(matrix, invalid, issue_code):
    if invalid == "pilot":
        matrix.mode = "pilot"
    rows = _scenario_e(matrix.fixture_rows())
    if invalid == "hash":
        metadata = r2._json(matrix.metadata)
        metadata["provenance"]["runner_sha256"] = "0" * 64
        matrix.metadata.write_text(json.dumps(metadata), encoding="utf-8")
    elif invalid == "ela":
        rows[0]["landscape_features"]["linear_model_r2"] = 0.6
    output = _run(matrix, rows, f"invalid-{invalid}", exit_code=1, validate=False)
    validation = r2._json(output / "validation.json")
    assert validation["status"] == "FAIL" and not validation["all_sections_validated"]
    assert issue_code in {row["code"] for row in r2._csv(output / "issues.csv")}
    summary = _summary(output)
    assert summary["reason"] == "R1_VALIDATION_FAILED"
    assert all(record["status"] == "NOT_EVALUATED" for record in summary["budgets"].values())
    assert not any((output / filename).exists() for filename in R3_TABLES)


def test_c11_changed_validated_bytes_stop_policies(matrix, monkeypatch):
    from scripts import eval_policies, offline_policies

    matrix.write_rows(_scenario_e(matrix.fixture_rows()))
    original = matrix.matrix.read_bytes()
    actual_audit = eval_policies.r1._audit

    def audit_then_change(args):
        validated, issues = actual_audit(args)
        assert validated["status"] == "PASS"
        matrix.matrix.write_bytes(original + b"\n")
        return validated, issues

    def unexpected(*args, **kwargs):
        pytest.fail("A policy received input changed after the R1 audit")

    monkeypatch.setattr(eval_policies.r1, "_audit", audit_then_change)
    for name in ("train_knn", "predict_knn", "random_solver", "rule_based"):
        monkeypatch.setattr(offline_policies, name, unexpected)
    output = matrix.root / "input-changed"
    assert eval_policies.main(_args(matrix, output)) == 1
    assert r2._json(output / "validation.json")["files"]["matrix"]["sha256"] == sha256(original).hexdigest()
    assert _summary(output)["reason"] == "INPUT_CHANGED"
    assert _summary(output)["groups"] == []
    assert all(record["status"] == "NOT_EVALUATED" for record in _summary(output)["budgets"].values())
    assert not any((output / filename).exists() for filename in R3_TABLES)
    assert matrix.matrix.read_bytes() == original + b"\n"


def test_c11_nested_validated_ela_path_preserves_exact_outputs(matrix, scenario_e):
    rows, original = scenario_e
    for row in rows:
        row["provenance_fixture"] = {"profiles": {"ela": row.pop("landscape_features")}}
    path = "provenance_fixture.profiles.ela"
    output = _run(matrix, rows, "nested-ela", ela_path=path)
    assert r2._json(output / "validation.json")["ela_path"] == _summary(output)["ela_path"] == path
    _assert_e_numbers(output, LOW)
    _same_budget(original, output, LOW)


def test_c11_cli_is_read_only_and_refuses_existing_destination(matrix):
    matrix.write_rows(_scenario_e(matrix.fixture_rows()))
    inputs_before = {path: sha256(path.read_bytes()).hexdigest() for path in matrix.input_paths}
    output = matrix.root / "immutable-output"
    result = _invoke(matrix, output)
    assert result.returncode == 0, result.stdout + result.stderr
    outputs_before = {path.name: path.read_bytes() for path in output.iterdir()}
    alias = matrix.root / "output-alias"
    alias.symlink_to(output, target_is_directory=True)
    for path in (output, alias):
        result = _invoke(matrix, path)
        assert result.returncode == 2, result.stdout + result.stderr
    assert alias.is_symlink()
    assert {path.name: path.read_bytes() for path in output.iterdir()} == outputs_before
    assert {path: sha256(path.read_bytes()).hexdigest() for path in matrix.input_paths} == inputs_before


def test_c11_cli_executes_without_network_model_solver_objective_or_worker(matrix, monkeypatch):
    import numpy

    matrix.write_rows(_scenario_e(matrix.fixture_rows()))
    actual_import = builtins.__import__
    actual_popen = subprocess.Popen

    def guard_import(name, globals=None, locals=None, fromlist=(), level=0):
        namespace = name.split(".")[0]
        assert namespace not in {"p_mc_optimizer", "httpx", "requests", "openai", "mealpy", "multiprocessing"}, name
        assert "run_performance_matrix" not in name
        assert "run_performance_matrix" not in (fromlist or ())
        return actual_import(name, globals, locals, fromlist, level)

    def guard_subprocess(command, *args, **kwargs):
        assert command == ["git", "rev-parse", "HEAD"], command
        return actual_popen(command, *args, **kwargs)

    def guard_connection(*args, **kwargs):
        pytest.fail("R3 attempted to open a network connection")

    with monkeypatch.context() as guard:
        guard.setattr(builtins, "__import__", guard_import)
        guard.setattr(subprocess, "Popen", guard_subprocess)
        guard.setattr(socket.socket, "connect", guard_connection)
        guard.setattr(socket, "create_connection", guard_connection)
        from scripts import eval_policies

        output = matrix.root / "guarded"
        assert eval_policies.main(_args(matrix, output)) == 0
    assert _summary(output)["numpy_version"] == numpy.__version__


def test_c11_r3_reports_missing_numpy_as_environment_error(matrix):
    matrix.write_rows(_scenario_e(matrix.fixture_rows()))
    output = matrix.root / "missing-numpy"
    result = _invoke(matrix, output, no_site=True)
    assert result.returncode == 2 and "numpy" in result.stderr.lower()
    assert r2._json(output / "summary.json")["status"] == "COMPLETE"
    assert not (output / "policy_summary.json").exists()
    assert not any((output / filename).exists() for filename in R3_TABLES)


def test_c12_provenance_decisions_and_knn_evidence_reconstruct_from_input(scenario_e):
    source, output = scenario_e
    summary = _summary(output)
    assert summary["research_result"] == summary["gate2"] == "NOT_EVALUATED"
    assert summary["data_kind"] == r2._json(output / "policy_folds.json")["data_kind"] == "synthetic"
    assert summary["files"] == r2._json(output / "validation.json")["files"]
    assert summary["producer_commit"] == r1.BASE_COMMIT
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    assert summary["analyzer_commit"] == head != summary["producer_commit"]
    r2_folds = {row["test_family"]: row for row in r2._filter_budget(output / "folds.csv", LOW)}
    for fold in _folds(output):
        base = r2_folds[fold["test_family"]]
        assert fold["train_ids"] == json.loads(base["train_ids"])
        assert fold["test_ids"] == json.loads(base["test_ids"])
        assert fold["r2_fold"] and fold["sbs_solver"] == base["sbs_solver"]
        assert len(fold["training"]) == 27 and fold["train_profile_count"] == 270
        assert set(fold["training"]) == set(fold["train_ids"])
    indexed = {row["run_key"]: row for row in source}
    predictions = _predictions(output)
    by_decision = {row["decision_key"]: row for row in predictions}
    for row in predictions:
        key = f"{row['instance_id']}|{row['solver_id']}|{row['budget']}|{row['seed']}"
        origin = indexed[key]
        assert row["run_key"] == origin["run_key"] == key
        assert float(row["normalized_regret"]) == origin["normalized_regret"]
        assert int(row["charged_fe"]) == origin["objective_evaluations_charged_total"]
        assert float(row["elapsed_wall_seconds"]) == origin["elapsed_wall_seconds"]
        assert (row["run_status"], row["solution_status"]) == (origin["run_status"], origin["solution_status"])

    first = next(row for row in predictions if row["policy"] == KNN and _first_sphere_key(row))
    knn = json.loads(first["evidence"])
    assert knn["profile_key"] == ["sphere_5d_0", LOW, FIRST]
    sphere_fold = _sphere_fold(output)
    dimensions = {row["instance_id"]: row["dimensions"] for row in source}
    expected_neighbors = sorted(instance for instance in sphere_fold["train_ids"] if dimensions[instance] == 5)[:3]
    assert knn["neighbors"] == [{"instance_id": identifier, "distance_squared": 0.0}
                                for identifier in expected_neighbors]
    for solver in r1.SOLVERS:
        neighbor_regrets = [Fraction(str(indexed[f"{identifier}|{solver}|{LOW}|{seed}"]["normalized_regret"]))
                            for identifier in expected_neighbors for seed in range(FIRST, FIRST + 10)]
        assert Fraction(knn["scores_exact"][solver]) == sum(neighbor_regrets) / 30

    for row in r2._csv(output / "policy_instances.csv"):
        decisions = [by_decision[key] for key in json.loads(row["decision_keys"])]
        assert len(decisions) == int(row["valid_seeds"]) == 10
        assert [int(item["seed"]) for item in decisions] == list(range(FIRST, FIRST + 10))
        value = sum(Fraction(str(indexed[item["run_key"]]["normalized_regret"])) for item in decisions) / 10
        assert Fraction(row["policy_nr_exact"]) == value
        for field in ("sbs", "vbs"):
            endpoint = row[f"{field}_solver"]
            values = [Fraction(str(indexed[f"{row['instance_id']}|{endpoint}|{LOW}|{seed}"]["normalized_regret"]))
                      for seed in range(FIRST, FIRST + 10)]
            assert Fraction(row[f"{field}_nr_exact"]) == sum(values) / 10
    summary_csv = {(row["policy"], row["group_type"], row["group"]): row
                   for row in r2._csv(output / "policy_summary.csv")}
    for policy in POLICIES:
        group = _group(output, policy)
        serialized = summary_csv[policy, "budget", "all"]
        for field in ("mean_policy_nr_exact", "ratio_of_sums_exact", "mean_defined_ratios_exact"):
            assert serialized[field] == group[field]
        assert json.loads(serialized["target_rates"]) == group["target_rates"]
    report = (output / "policy_summary.md").read_text(encoding="utf-8")
    for witness in ("مصنوعی", "SKIPPED_GATE1", "NOT_EVALUATED", "--with-policies", "ratio_of_sums",
                    "mean_defined_ratios"):
        assert witness in report


def test_c12_without_flag_preserves_r2_bytes_and_produces_no_r3_files(matrix, scenario_e):
    _, active = scenario_e
    plain = matrix.root / "r2-compatibility"
    result = _invoke(matrix, plain, enabled=False, no_site=True)
    assert result.returncode == 0, result.stdout + result.stderr
    expected = {"validation.json", "issues.csv", "summary.json", "summary.md", *r2.CSV_OUTPUTS}
    assert {path.name for path in plain.iterdir()} == expected
    for filename in expected:
        assert (plain / filename).read_bytes() == (active / filename).read_bytes()
