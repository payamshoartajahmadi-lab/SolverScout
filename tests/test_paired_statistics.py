"""Synthetic R4 acceptance tests with independent exact references."""

from __future__ import annotations

import builtins
from collections import Counter
from copy import deepcopy
from fractions import Fraction
from hashlib import sha256
from itertools import product
import json
import os
from pathlib import Path
from random import Random
import socket
import subprocess
import sys

import pytest

import test_eval_policies as r2_fixtures
import test_offline_policies as r3_fixtures
import test_validate_performance_matrix as r1_fixtures
from test_offline_policies import matrix


ROOT = Path(__file__).resolve().parents[1]
LOW, HIGH = r3_fixtures.LOW, r3_fixtures.HIGH
RANDOM, RULE, KNN = r3_fixtures.POLICIES
POLICIES = (RANDOM, RULE, KNN)
FAMILIES = ("sphere", "rosenbrock", "rastrigin", "ackley")
TABLES = ("statistics.csv", "statistical_pairs.csv", "family_statistics.csv")
BOOT_HASH = "f90e958f66987415b08187b08892b217c60f8b23f86d52e31f80dc7705ce483e"
E_REFERENCE = {
    RANDOM: ((23, 12, 1), (276, 354), "4538205411/8589934592", "-17/600", "-17/120", "61/240",
             (("-23/600", "-11/600"), ("-23/120", "-11/120"), ("17/80", "71/240"))),
    RULE: ((0, 12, 24), (0, 78), "1/2048", "-1/10", "-1/2", "0",
           (("-1/10", "-1/10"), ("-1/2", "-1/2"), ("0", "0"))),
    KNN: ((24, 0, 12), (300, 0), "1/8388608", "1/5", "1", "1",
          (("1/5", "1/5"), ("1", "1"), ("1", "1"))),
}
F_REFERENCE = {
    RANDOM: ((36, 0, 0), "33/400", "11/40", "1/34359738368"),
    RULE: ((9, 0, 27), "3/40", "1/4", "1/256"),
    KNN: ((0, 0, 36), "0", "0", "1"),
}


def _args(data, out, *, policies=True, statistics=True, data_kind="synthetic"):
    args = r3_fixtures._args(data, out, enabled=policies)
    args[args.index("--data-kind") + 1] = data_kind
    if statistics:
        args.append("--with-statistics")
    return args


def _invoke(data, out, *, no_site=False, **options):
    flags = ["-B", "-S"] if no_site else ["-B"]
    return subprocess.run(
        [sys.executable, *flags, str(r2_fixtures.ANALYZER), *_args(data, out, **options)],
        cwd=ROOT, capture_output=True, text=True, check=False, timeout=30,
        env={**os.environ, "PYTHONPATH": ""},
    )


def _run(matrix, rows, name, *, code=0, **options):
    matrix.write_rows(rows)
    out = matrix.root / name
    result = _invoke(matrix, out, **options)
    assert result.returncode == code, result.stdout + result.stderr
    return out


def _scenario_f(rows):
    r3_fixtures._scenario_e(rows, both=True)
    for row in rows:
        winner = r2_fixtures.WINNERS[row["family"]]
        r2_fixtures._regret(row, 0.05 if row["solver_id"] == winner else 0.35)
    return rows


@pytest.fixture(scope="module")
def cases():
    data = r1_fixtures.ValidatePerformanceMatrixTests()
    data.setUp()
    data.mode = "full"
    data.write_metadata(worker_count=8)
    try:
        result = {}
        for name in ("E", "E2", "F"):
            rows = data.fixture_rows()
            if name == "F":
                _scenario_f(rows)
            else:
                r3_fixtures._scenario_e(rows, both=name == "E2")
            result[name] = rows, _run(data, rows, name)
        yield result
    finally:
        data.doCleanups()


def _summary(path):
    return r2_fixtures._json(path / "statistics.json")


def _comparison(summary, budget, policy):
    item, = (row for row in summary["comparisons"] if (row["budget"], row["policy"]) == (budget, policy))
    return item


def _counts(path, budgets):
    for name, expected in zip(TABLES, (3, 108, 12), strict=True):
        observed = Counter(int(row["budget"]) for row in r2_fixtures._csv(path / name))
        assert observed == dict.fromkeys(budgets, expected)


def _fractions(record, expected):
    for field, value in expected.items():
        assert Fraction(record[f"{field}_exact"]) == Fraction(value), field
        assert float(record[field]) == pytest.approx(float(Fraction(value)), abs=1e-12, rel=1e-12), field


def _e_comparisons(summary, budget, *, both):
    assert summary["budgets"][str(budget)]["gate2_simulated_raw"] == "PASS"
    assert summary["budgets"][str(budget)]["gate2_simulated_holm"] == "PASS"
    p_holm = {RANDOM: "1", RULE: "4/2048" if both else "5/2048", KNN: "6/8388608"}
    for policy, (signs, ranks, p, delta, ratio, mean, intervals) in E_REFERENCE.items():
        row = _comparison(summary, budget, policy)
        assert (row["wins"], row["losses"], row["ties"]) == signs
        assert (row["n_total"], row["n_complete"], row["n_nonzero"], row["n_zero_diff"]) == (
            36, 36, signs[0] + signs[1], signs[2],
        )
        assert row["n_defined_ratios"] == 24 and row["n_zero_gap"] == 12
        _fractions(row, {"w_plus": ranks[0], "w_minus": ranks[1], "t": min(ranks),
                         "p_raw": p, "p_holm": p_holm[policy], "delta_nr": delta,
                         "ratio_of_sums": ratio, "mean_defined_ratios": mean})
        expected = "PASS" if policy == KNN else "FAIL"
        assert (row["gate2_simulated_raw"], row["gate2_simulated_holm"]) == (expected, expected)
        for metric, (lower, upper) in zip(("delta_nr", "ratio_of_sums", "mean_defined_ratios"),
                                          intervals, strict=True):
            interval = row["bootstrap"][metric]
            assert (interval["requested"], interval["valid"], interval["invalid"]) == (10_000, 10_000, 0)
            assert [interval["lower"], interval["upper"]] == pytest.approx(
                [float(Fraction(lower)), float(Fraction(upper))], abs=1e-12, rel=1e-12,
            )


def test_d01_e_cli_matches_reference_and_skips_high_budget(cases):
    _, path = cases["E"]
    summary = _summary(path)
    assert summary["status"] == "COMPLETE"
    assert summary["budgets"][str(HIGH)]["status"] == "SKIPPED_GATE1"
    gate1 = r2_fixtures._json(path / "summary.json")["budgets"]
    assert (gate1[str(LOW)]["mean_gap_exact"], gate1[str(HIGH)]["mean_gap_exact"]) == ("1/5", "99999/1000000")
    assert r2_fixtures._json(path / "validation.json")["unique_keys"] == 2880
    _counts(path, (LOW,))
    _e_comparisons(summary, LOW, both=False)


def test_d02_e2_and_f_cover_opposite_scientific_outcomes(cases):
    for name in ("E2", "F"):
        _, path = cases[name]
        summary = _summary(path)
        assert summary["status"] == "COMPLETE"
        assert summary["gate2"] == summary["research_result"] == "NOT_EVALUATED"
        _counts(path, (LOW, HIGH))
        for budget in (LOW, HIGH):
            assert summary["budgets"][str(budget)]["status"] != "SKIPPED_GATE1"
            if name == "E2":
                _e_comparisons(summary, budget, both=True)
                continue
            prior = r2_fixtures._json(path / "summary.json")["budgets"][str(budget)]
            assert prior["gate1"] == "PASS"
            assert prior["mean_gap_exact"] == "3/10"
            assert prior["mean_sbs_nr"] == 0.35 and prior["mean_vbs_nr"] == 0.05
            for variant in ("raw", "holm"):
                assert summary["budgets"][str(budget)][f"gate2_simulated_{variant}"] == "FAIL"
            for policy, (signs, delta, gain, p) in F_REFERENCE.items():
                row = _comparison(summary, budget, policy)
                assert (row["wins"], row["losses"], row["ties"]) == signs
                _fractions(row, {"delta_nr": delta, "ratio_of_sums": gain, "p_raw": p})
                assert (row["gate2_simulated_raw"], row["gate2_simulated_holm"]) == ("FAIL", "FAIL")
            zero = _comparison(summary, budget, KNN)
            assert zero["wilcoxon_reason"] == "ALL_DIFFERENCES_ZERO"
            assert zero["w_plus"] == zero["w_minus"] == zero["t"] == zero["n_nonzero"] == 0


def _memory_snapshot(matrix):
    from scripts import eval_policies, offline_policies

    matrix.write_rows(r3_fixtures._scenario_e(matrix.fixture_rows()))
    args = eval_policies._parser().parse_args(_args(matrix, matrix.root / "memory-only"))
    args.mode = "full"
    validation, issues = eval_policies.r1._audit(args)
    assert validation["status"] == "PASS"
    summary, folds, baselines, _, rows = eval_policies._evaluate(args, validation, issues)
    policies = offline_policies.analyze(rows, summary["budgets"], folds, baselines, validation["ela_path"])
    return policies, folds, baselines


@pytest.mark.parametrize(("defect", "witness"), (("duplicate", "duplicate"), ("number", "improvement"), ("fold", "fold")))
def test_d03_pairing_rejects_inconsistent_memory_evidence(matrix, defect, witness):
    from scripts import paired_statistics as stats

    policies, folds, baselines = _memory_snapshot(matrix)
    pair = policies["instances"][0]
    if defect == "duplicate":
        policies["instances"].append(deepcopy(pair))
    elif defect == "number":
        pair["improvement_exact"] = "7/9"
    else:
        pair["fold_id"] = f"{LOW}|rosenbrock"
    with pytest.raises(stats.EvidenceError, match=f"(?i){witness}"):
        stats.build_pairs(policies, folds, baselines, LOW)


def test_d03_matrix_order_does_not_change_analytic_tables(matrix, cases):
    old, original = cases["E2"]
    shuffled = list(old)
    Random(4711).shuffle(shuffled)
    output = _run(matrix, shuffled, "shuffled")
    for table in TABLES:
        assert (output / table).read_bytes() == (original / table).read_bytes()
    old_stats, new_stats = _summary(original), _summary(output)
    assert old_stats["files"]["matrix"]["sha256"] != new_stats["files"]["matrix"]["sha256"]
    for key in ("comparisons", "families", "bootstrap", "budgets"):
        assert old_stats[key] == new_stats[key]


def _brute_force_signed_rank(differences):
    nonzero = [d for d in differences if d]
    ranks = {}
    for position, magnitude in enumerate(sorted(map(abs, nonzero)), start=1):
        ranks.setdefault(magnitude, []).append(position)
    actual = [Fraction(sum(ranks[abs(d)]), len(ranks[abs(d)])) for d in nonzero]
    positive = sum(rank for rank, d in zip(actual, nonzero, strict=True) if d > 0)
    negative = sum(actual) - positive
    assignments = [
        sum(rank for rank, plus in zip(actual, signs, strict=True) if plus)
        for signs in product((False, True), repeat=len(actual))
    ]
    lower = sum(w <= positive for w in assignments)
    upper = sum(w >= positive for w in assignments)
    return positive, negative, min(Fraction(1), Fraction(2 * min(lower, upper), len(assignments)))


@pytest.mark.parametrize("raw", (
    [1, 1, -2, 0, 4, -4, 8],
    [0, -1, -1, 2, 5, -5, -5, 5, 5, 5, 1, -5],
    [-4, -4, 0, 4, 0, 4],
    [0, 0, 0],
))
def test_d04_exact_two_tailed_wilcoxon_matches_independent_signs(raw):
    from scripts import paired_statistics as stats

    d = [Fraction(value, 100) for value in raw]
    result = stats.wilcoxon(d)
    actual = tuple(result[key] for key in ("w_plus", "w_minus", "p_raw"))
    assert actual == _brute_force_signed_rank(d)
    reverse = stats.wilcoxon([-value for value in d])
    assert (reverse["w_plus"], reverse["w_minus"], reverse["p_raw"]) == (actual[1], actual[0], actual[2])
    rescaled = stats.wilcoxon([7 * value for value in reversed(d)])
    assert tuple(rescaled[key] for key in ("w_plus", "w_minus", "p_raw")) == actual
    assert result["t"] == min(actual[:2]) and result["n_zero_diff"] == raw.count(0)
    if raw == [1, 1, -2, 0, 4, -4, 8]:
        assert actual == (Fraction("13.5"), Fraction("7.5"), Fraction(21, 32))
    if not any(raw):
        assert result["reason"] == "ALL_DIFFERENCES_ZERO"


def test_d05_exact_gate_boundaries_direction_and_two_tailed_references():
    from scripts import paired_statistics as stats

    enough = stats.wilcoxon([Fraction("0.06")] * 30)
    assert enough["p_raw"] == Fraction(1, 536_870_912)
    def gate(n=30, gain=Fraction("0.30"), p=enough["p_raw"], delta=Fraction("0.06"),
             w_plus=enough["w_plus"], w_minus=enough["w_minus"], *, eligible=True):
        return stats.gate(n, gain, delta, w_plus, w_minus, p, eligible=eligible)

    passed = gate()
    assert passed["status"] == "PASS" and all(passed["conditions"].values()) and not passed["reasons"]
    for changes in (
        {"n": 29}, {"gain": Fraction("0.299999")}, {"p": Fraction("0.05")},
        {"delta": Fraction(0)}, {"w_plus": 100, "w_minus": 100}, {"eligible": False},
    ):
        rejected = gate(**changes)
        assert rejected["status"] != "PASS" and rejected["reasons"]
    assert gate(p=Fraction("0.049999"))["status"] == "PASS"
    rejected = gate(n=29, gain=Fraction("0.299999"), p=Fraction("0.05"), delta=Fraction(-1))
    assert len(set(rejected["reasons"])) == 4
    for positives, expected_p, ratio, decision in (
        (24, "280226581/4294967296", "0.30", "FAIL"),
        (25, "247533737/8589934592", "0.35", "PASS"),
    ):
        d = [Fraction("0.18")] * positives + [Fraction("-0.18")] * (36 - positives)
        reference = stats.wilcoxon(d)
        delta = sum(d) / len(d)
        assert delta / Fraction("0.20") == Fraction(ratio)
        assert reference["p_raw"] == Fraction(expected_p)
        assert gate(n=36, gain=Fraction(ratio), p=reference["p_raw"], delta=delta,
                    w_plus=reference["w_plus"], w_minus=reference["w_minus"])["status"] == decision


def test_d06_canonical_bootstrap_is_deterministic_and_stratified(cases):
    import numpy as np
    from scripts import paired_statistics as stats

    indices, metadata = stats.shared_indices()
    repeated, repeat_metadata = stats.shared_indices()
    assert metadata == repeat_metadata
    assert np.array_equal(indices, repeated) and indices.shape == (10_000, 36)
    assert metadata["indices_sha256"] == sha256(indices.astype("<i8").tobytes(order="C")).hexdigest() == BOOT_HASH
    expected_cells = np.tile(np.repeat(np.arange(12), 3), (10_000, 1))
    assert np.array_equal(indices // 3, expected_cells)
    for case in ("E", "E2"):
        _, path = cases[case]
        assert _summary(path)["bootstrap"]["indices_sha256"] == BOOT_HASH


def test_d01_d06_gate_and_bootstrap_reuse_one_draw_without_retraining(matrix, monkeypatch):
    from scripts import eval_policies, offline_policies, paired_statistics as stats

    calls = Counter()
    observed_indices = []

    def track(owner, name):
        original = getattr(owner, name)

        def watched(*args, **kwargs):
            calls[name] += 1
            if name == "bootstrap_intervals":
                observed_indices.append(args[2])
            return original(*args, **kwargs)

        monkeypatch.setattr(owner, name, watched)

    for owner, name in ((offline_policies, "train_knn"), (stats, "wilcoxon"), (stats, "gate"),
                        (stats, "shared_indices"), (stats, "bootstrap_intervals")):
        track(owner, name)
    for both, expected in ((False, 3), (True, 6)):
        matrix.write_rows(r3_fixtures._scenario_e(matrix.fixture_rows(), both=both))
        calls.clear()
        observed_indices.clear()
        output = matrix.root / f"instrumented-{both}"
        assert eval_policies.main(_args(matrix, output)) == 0
        assert calls["train_knn"] == (8 if both else 4)
        assert calls["shared_indices"] == 1
        assert calls["wilcoxon"] == calls["bootstrap_intervals"] == expected
        assert calls["gate"] == 2 * expected
        assert len(observed_indices) == expected and all(draw is observed_indices[0] for draw in observed_indices)


def test_d07_bootstrap_keeps_mean_with_undefined_denominators_and_constant_bounds():
    import numpy as np
    from scripts import paired_statistics as stats

    d = [Fraction("0.5"), Fraction("0.25")]
    g = [Fraction(0), Fraction("0.5")]
    indices = np.array([[0, 0], [1, 1], [0, 1]], dtype=np.int64)
    intervals = stats.bootstrap_intervals(d, g, indices)
    mean = intervals["delta_nr"]
    assert (mean["requested"], mean["valid"], mean["invalid"]) == (3, 3, 0)
    assert [mean["lower"], mean["upper"]] == pytest.approx([0.25625, 0.49375])
    for name in ("ratio_of_sums", "mean_defined_ratios"):
        ratio = intervals[name]
        assert (ratio["requested"], ratio["valid"], ratio["invalid"]) == (3, 2, 1)
        assert ratio["status"] == "CONDITIONAL_ON_DEFINED"
        assert ratio["invalid_reasons"] == {"ZERO_SBS_VBS_GAP": 1}
    ratio = intervals["ratio_of_sums"]
    assert [ratio["lower"], ratio["upper"]] == pytest.approx([0.525, 1.475])
    zero = stats.bootstrap_intervals(d, [Fraction(0)] * 2, indices)
    assert zero["delta_nr"] == mean
    for name in ("ratio_of_sums", "mean_defined_ratios"):
        assert zero[name]["lower"] is zero[name]["upper"] is None
        assert zero[name]["valid"] == 0 and zero[name]["invalid"] == 3
        assert zero[name]["reason"]
    constant = stats.bootstrap_intervals([Fraction("0.5")] * 2, [Fraction("0.5")] * 2, indices)
    assert constant["ratio_of_sums"]["lower"] == constant["ratio_of_sums"]["upper"] == 1
    assert constant["ratio_of_sums"]["status"] == "DEGENERATE"


def test_d08_holm_keeps_fixed_family_and_missing_comparisons(cases):
    from scripts import paired_statistics as stats

    keys = tuple(product((LOW, HIGH), POLICIES))
    raw = dict(zip(keys, [Fraction(".001"), Fraction(".009"), None, Fraction(".011"), None,
                          Fraction(".3")], strict=True))
    corrected = stats.holm(raw)
    assert [corrected[key] for key in keys] == [
        Fraction(".006"), Fraction(".045"), None, Fraction(".045"), None, Fraction(".9"),
    ]
    equal = stats.holm({keys[3]: Fraction(".02"), keys[0]: Fraction(".02")})
    assert equal[keys[3]] == equal[keys[0]] == Fraction(".12")
    e = _summary(cases["E"][1])
    e2 = _summary(cases["E2"][1])
    for policy in POLICIES:
        assert _comparison(e, LOW, policy)["p_raw_exact"] == _comparison(e2, LOW, policy)["p_raw_exact"]
    assert Fraction(_comparison(e, LOW, RULE)["p_holm_exact"]) == Fraction(5, 2048)
    assert Fraction(_comparison(e2, LOW, RULE)["p_holm_exact"]) == Fraction(4, 2048)


def test_d09_missing_knn_decision_remains_an_incomplete_policy(matrix):
    rows = r3_fixtures._scenario_e(matrix.fixture_rows())
    for row in rows:
        if r3_fixtures._first_sphere_key(row):
            row["landscape_features"].update(dict.fromkeys(r3_fixtures.FEATURES), objective_correlation_max=0.4)
    path = _run(matrix, rows, "missing-knn", code=1)
    _counts(path, (LOW,))
    summary = _summary(path)
    assert summary["status"] == summary["budgets"][str(LOW)]["status"] == "PARTIAL"
    item = _comparison(summary, LOW, KNN)
    assert item["n_total"] == 36 and item["n_complete"] == 35
    assert item["status"] == item["gate2_simulated_raw"] == item["gate2_simulated_holm"] == "NOT_EVALUABLE"
    assert item["p_raw"] is item["p_holm"] is item["bootstrap"] is item["ratio_of_sums"] is None
    assert summary["budgets"][str(LOW)]["gate2_simulated_raw"] == "NOT_EVALUABLE"
    assert summary["budgets"][str(LOW)]["gate2_simulated_holm"] == "NOT_EVALUABLE"
    incomplete, = [row for row in r2_fixtures._csv(path / "statistical_pairs.csv")
                   if row["policy"] == KNN and row["status"] == "NOT_EVALUABLE"]
    assert incomplete["instance_id"] == "sphere_5d_0" and incomplete["valid_seeds"] == "9"
    assert not incomplete["rank2"] and incomplete["rank_exclusion_reason"]
    for policy in (RANDOM, RULE):
        expected = E_REFERENCE[policy]
        _fractions(_comparison(summary, LOW, policy), {"p_raw": expected[2], "delta_nr": expected[3]})


def test_d09_numeric_timeout_keeps_selected_pair(matrix, cases):
    rows = r3_fixtures._scenario_e(matrix.fixture_rows())
    timeout = next(row for row in rows if r3_fixtures._first_sphere_key(row) and row["solver_id"] == r3_fixtures.ABC)
    timeout.update(run_status="timed_out", job_status="failed", termination_reason="time_budget",
                   main_success=False, elapsed_wall_seconds=None, worker_elapsed_seconds=200.0)
    r1_fixtures.set_evaluations(timeout, 9850, unknown=50)
    path = _run(matrix, rows, "timed-out")
    assert _summary(path)["comparisons"] == _summary(cases["E"][1])["comparisons"]
    actual, = [row for row in r2_fixtures._csv(path / "predictions.csv")
               if row["policy"] == KNN and row["run_key"] == timeout["run_key"]]
    assert actual["run_status"] == "timed_out" and actual["normalized_regret"] == "0.05"
    assert int(actual["charged_fe"]) == 9900


def test_d09_missing_nr_persists_and_keeps_independent_low_budget(matrix, cases):
    rows = r3_fixtures._scenario_e(matrix.fixture_rows(), both=True)
    r1_fixtures.mark_failed(next(row for row in rows if row["budget"] == HIGH))
    path = _run(matrix, rows, "missing-high-nr", code=1)
    summary = _summary(path)
    assert summary["status"] == "PARTIAL"
    assert summary["budgets"][str(HIGH)]["status"] == "NOT_EVALUABLE"
    assert summary["budgets"][str(HIGH)]["reason"] == "MISSING_NUMERIC_OUTCOME"
    assert len(summary["comparisons"]) == 3
    assert summary["comparisons"] == _summary(cases["E"][1])["comparisons"]
    _counts(path, (LOW,))


def test_d09_r3_float_overflow_reason_is_retained_without_clipping(matrix, cases):
    rows = r3_fixtures._scenario_e(matrix.fixture_rows(), both=True)
    tiny_gap = dict(zip(r1_fixtures.SOLVERS, (1e-316, 0, 0.35, 0.35), strict=True))
    for row in rows:
        if (row["instance_id"], row["budget"]) == ("sphere_5d_0", LOW):
            r2_fixtures._regret(row, tiny_gap[row["solver_id"]])
    path = _run(matrix, rows, "unrepresentable-r3", code=1)
    summary = _summary(path)
    assert r2_fixtures._json(path / "validation.json")["status"] == "PASS"
    assert summary["status"] == "PARTIAL"
    low = summary["budgets"][str(LOW)]
    assert low["status"] == "NOT_EVALUABLE" and low["reason"] == "ANALYSIS_ARITHMETIC_ERROR"
    assert low["r3_reason"] == low["reason"] and low["detail"]
    assert summary["budgets"][str(HIGH)]["gate2_simulated_raw"] == "PASS"
    assert [row["p_raw_exact"] for row in summary["comparisons"]] == [
        _comparison(_summary(cases["E2"][1]), HIGH, policy)["p_raw_exact"] for policy in POLICIES
    ]
    _counts(path, (HIGH,))


def test_d09_rejected_gate1s_require_no_statistics_or_numpy(matrix):
    rows = matrix.fixture_rows()
    for row in rows:
        r2_fixtures._regret(row, 0.1)
    path = _run(matrix, rows, "both-skipped", no_site=True)
    summary = _summary(path)
    assert summary["status"] == "SKIPPED_GATE1"
    assert summary["bootstrap"] is None and summary["numpy_version"] is None
    assert not summary["comparisons"] and not summary["families"]
    assert all(budget["status"] == "SKIPPED_GATE1" for budget in summary["budgets"].values())
    assert not any((path / name).exists() for name in TABLES)


@pytest.mark.parametrize(("defect", "witness"), (("hash", "RUNNER_HASH_MISMATCH"), ("ela", "ela_group_mismatch")))
def test_d10_real_r1_rejections_stop_statistics(matrix, defect, witness):
    rows = r3_fixtures._scenario_e(matrix.fixture_rows())
    if defect == "hash":
        metadata = r2_fixtures._json(matrix.metadata)
        metadata["provenance"]["runner_sha256"] = "0" * 64
        matrix.metadata.write_text(json.dumps(metadata), encoding="utf-8")
    else:
        rows[0]["landscape_features"]["linear_model_r2"] = 0.6
    path = _run(matrix, rows, f"bad-{defect}", code=1, no_site=True)
    assert witness in {row["code"] for row in r2_fixtures._csv(path / "issues.csv")}
    summary = _summary(path)
    assert summary["status"] == "NOT_EVALUATED" and summary["reason"] == "R1_VALIDATION_FAILED"
    assert all(entry["status"] == "NOT_EVALUATED" for entry in summary["budgets"].values())
    assert summary["bootstrap"] is None and not any((path / name).exists() for name in TABLES)


def test_d10_changed_validated_bytes_are_rejected_without_bootstrap(matrix, monkeypatch):
    from scripts import eval_policies, paired_statistics as stats

    matrix.write_rows(r3_fixtures._scenario_e(matrix.fixture_rows()))
    raw = matrix.matrix.read_bytes()
    audit = eval_policies.r1._audit

    def audit_then_change(args):
        validation, issues = audit(args)
        assert validation["status"] == "PASS"
        matrix.matrix.write_bytes(raw + b"\n")
        return validation, issues

    def unexpected():
        pytest.fail("Changed input reached the bootstrap.")

    monkeypatch.setattr(eval_policies.r1, "_audit", audit_then_change)
    monkeypatch.setattr(stats, "shared_indices", unexpected)
    path = matrix.root / "changed"
    assert eval_policies.main(_args(matrix, path)) == 1
    summary = _summary(path)
    assert summary["reason"] == "INPUT_CHANGED" and not summary["comparisons"]
    assert summary["files"]["matrix"]["sha256"] == sha256(raw).hexdigest()
    assert matrix.matrix.read_bytes() == raw + b"\n"


def test_d10_cli_retains_old_outputs_and_handles_misuse_and_missing_numpy(matrix):
    rows = r3_fixtures._scenario_e(matrix.fixture_rows())
    matrix.write_rows(rows)
    input_hashes = {path: sha256(path.read_bytes()).hexdigest() for path in matrix.input_paths}
    bad_flags = matrix.root / "bad-flags"
    result = _invoke(matrix, bad_flags, policies=False, no_site=True)
    assert result.returncode == 2 and "--with-policies" in result.stderr
    assert not bad_flags.exists()

    no_numpy = matrix.root / "no-numpy"
    result = _invoke(matrix, no_numpy, no_site=True)
    assert result.returncode == 2 and "numpy" in result.stderr.lower()
    assert r2_fixtures._json(no_numpy / "summary.json")["status"] == "COMPLETE"
    assert not any((no_numpy / name).exists() for name in TABLES)

    r2_only = matrix.root / "r2-only"
    result = _invoke(matrix, r2_only, policies=False, statistics=False, no_site=True)
    assert result.returncode == 0
    assert not (r2_only / "statistics.json").exists()
    old_output = matrix.root / "preserve"
    old_output.mkdir()
    sentinel = old_output / "statistics.json"
    sentinel.write_bytes(b"existing evidence\n")
    assert _invoke(matrix, old_output).returncode == 2
    assert tuple(old_output.iterdir()) == (sentinel,) and sentinel.read_bytes() == b"existing evidence\n"
    assert {path: sha256(path.read_bytes()).hexdigest() for path in matrix.input_paths} == input_hashes


def test_d11_earlier_artifacts_are_byte_identical_on_same_input_and_destination(matrix, cases):
    rows = cases["E"][0]
    out = _run(matrix, rows, "parity", statistics=False)
    prior = {file.name: file.read_bytes() for file in out.iterdir()}
    assert "statistics.json" not in prior and "policy_summary.json" in prior and "summary.json" in prior
    out.rename(matrix.root / "old-output-kept")
    replay = _run(matrix, rows, "parity")
    assert {name: (replay / name).read_bytes() for name in prior} == prior
    assert set(prior) | {"statistics.json", "statistics.md", *TABLES} == {file.name for file in replay.iterdir()}
    assert r2_fixtures._json(replay / "policy_summary.json")["gate2"] == "NOT_EVALUATED"
    raw = (replay / "statistics.json").read_text(encoding="utf-8")

    def forbidden(token):
        pytest.fail(f"Non-finite JSON token: {token}")

    summary = json.loads(raw, parse_constant=forbidden)
    assert summary["gate2"] == summary["research_result"] == "NOT_EVALUATED"
    assert summary["budgets"][str(LOW)]["gate2_simulated_raw"] == "PASS"
    report = (replay / "statistics.md").read_text(encoding="utf-8")
    assert "**آزمون نرم‌افزار با دادهٔ مصنوعی**" in report
    assert "چهار خانواده" in report and "NOT_EVALUATED" in report
    assert "--with-statistics" in report and "--with-policies" in report


def test_d11_observed_label_does_not_authorize_simulated_or_formal_claims(matrix):
    rows = r3_fixtures._scenario_e(matrix.fixture_rows(), both=True)
    path = _run(matrix, rows, "observed-label-control", data_kind="observed")
    summary = _summary(path)
    assert summary["status"] == "COMPLETE" and summary["data_kind"] == "observed"
    assert summary["gate2"] == summary["research_result"] == "NOT_EVALUATED"
    for record in list(summary["budgets"].values()) + summary["comparisons"]:
        assert record["gate2_simulated_raw"] == record["gate2_simulated_holm"] == "NOT_EVALUATED"
    _fractions(_comparison(summary, LOW, KNN), {"p_raw": "1/8388608", "ratio_of_sums": "1"})
    report = (path / "statistics.md").read_text(encoding="utf-8")
    assert "مشاهده" in report and "**آزمون نرم‌افزار با دادهٔ مصنوعی**" not in report


def test_d12_paired_results_reconstruct_from_saved_decisions_and_matrix_keys(cases):
    rows, path = cases["E2"]
    matrix_index = {item["run_key"]: item for item in rows}
    decisions = {item["decision_key"]: item for item in r2_fixtures._csv(path / "predictions.csv")}
    pairs = r2_fixtures._csv(path / "statistical_pairs.csv")
    pair_keys = {(pair["budget"], pair["policy"], pair["instance_id"]) for pair in pairs}
    assert len(pair_keys) == len(pairs) == 216
    by_comparison = {}
    for pair in pairs:
        budget, policy, instance = pair["budget"], pair["policy"], pair["instance_id"]
        assert pair["fold_id"] == f"{budget}|{pair['family']}"
        assert pair["valid_seeds"] == "10"
        selected_keys = json.loads(pair["decision_keys"])
        assert selected_keys == [f"{instance}|{budget}|{seed}|{policy}" for seed in range(1405, 1415)]
        selected = [matrix_index[decisions[key]["run_key"]] for key in selected_keys]
        assert all(item["instance_id"] == instance and str(item["budget"]) == budget for item in selected)
        p = sum(Fraction(str(item["normalized_regret"])) for item in selected) / 10
        s, v = (
            sum(Fraction(str(matrix_index[f"{instance}|{pair[column]}|{budget}|{seed}"]["normalized_regret"]))
                for seed in range(1405, 1415)) / 10
            for column in ("sbs_solver", "vbs_solver")
        )
        d, g = s - p, s - v
        for field, value in (("sbs_nr", s), ("vbs_nr", v), ("policy_nr", p), ("d", d), ("g", g)):
            assert Fraction(pair[f"{field}_exact"]) == value
        if not g:
            assert not pair["gap_closed_exact"] and pair["reason"] == "ZERO_SBS_VBS_GAP"
        else:
            assert Fraction(pair["gap_closed_exact"]) == d / g
        if not d:
            assert not pair["rank2"] and pair["rank_exclusion_reason"] == "ZERO_DIFFERENCE"
        by_comparison.setdefault((int(budget), policy), []).append((d, g, pair))

    summary = _summary(path)
    summaries = {(int(row["budget"]), row["policy"]): row for row in r2_fixtures._csv(path / "statistics.csv")}
    family_csv = {(int(row["budget"]), row["policy"], row["family"]): row
                  for row in r2_fixtures._csv(path / "family_statistics.csv")}
    for (budget, policy), records in by_comparison.items():
        observed = _comparison(summary, budget, policy)
        assert len(records) == observed["n_complete"] == 36
        expected = {"delta_nr": sum(d for d, _, _ in records) / 36,
                    "ratio_of_sums": sum(d for d, _, _ in records) / sum(g for _, g, _ in records)}
        ratios = [d / g for d, g, _ in records if g]
        expected["mean_defined_ratios"] = sum(ratios) / len(ratios)
        expected["w_plus"] = sum(Fraction(int(pair["rank2"]), 2) for d, _, pair in records if d > 0)
        expected["w_minus"] = sum(Fraction(int(pair["rank2"]), 2) for d, _, pair in records if d < 0)
        _fractions(observed, expected)
        _fractions(summaries[budget, policy], {**expected, "p_raw": observed["p_raw_exact"],
                                              "p_holm": observed["p_holm_exact"]})
        for family in FAMILIES:
            family_records = [(d, g) for d, g, pair in records if pair["family"] == family]
            row = family_csv[budget, policy, family]
            assert len(family_records) == int(row["n_complete"]) == 9
            assert int(row["wins"]) + int(row["losses"]) + int(row["ties"]) == 9
            assert not {"p_raw", "p_holm"}.intersection(row)
            _fractions(row, {"delta_nr": sum(d for d, _ in family_records) / 9})

    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    assert summary["analyzer_commit"] == head
    assert summary["producer_commit"] == r1_fixtures.BASE_COMMIT != head
    assert summary["files"] == r2_fixtures._json(path / "validation.json")["files"]


def test_d12_cli_reads_validated_snapshot_once_without_solver_network_or_worker(matrix, monkeypatch):
    import numpy
    from scripts import eval_policies

    matrix.write_rows(r3_fixtures._scenario_e(matrix.fixture_rows()))
    actual_import = builtins.__import__
    actual_popen = subprocess.Popen
    read = eval_policies._validated_rows
    snapshot_reads = []

    def checked_import(name, globals=None, locals=None, fromlist=(), level=0):
        package = name.split(".")[0]
        assert package not in {"p_mc_optimizer", "httpx", "requests", "openai", "mealpy", "multiprocessing"}, name
        assert "run_performance_matrix" not in name and "run_performance_matrix" not in (fromlist or ())
        return actual_import(name, globals, locals, fromlist, level)

    def checked_popen(command, *args, **kwargs):
        assert command == ["git", "rev-parse", "HEAD"], command
        return actual_popen(command, *args, **kwargs)

    def read_once(path, digest):
        snapshot_reads.append((path, digest))
        return read(path, digest)

    def no_network(*args, **kwargs):
        pytest.fail("R4 attempted to open a network connection")

    with monkeypatch.context() as guard:
        guard.setattr(builtins, "__import__", checked_import)
        guard.setattr(subprocess, "Popen", checked_popen)
        guard.setattr(socket.socket, "connect", no_network)
        guard.setattr(socket, "create_connection", no_network)
        guard.setattr(eval_policies, "_validated_rows", read_once)
        out = matrix.root / "offline-r4"
        assert eval_policies.main(_args(matrix, out)) == 0
    assert snapshot_reads == [(matrix.matrix, sha256(matrix.matrix.read_bytes()).hexdigest())]
    assert _summary(out)["numpy_version"] == numpy.__version__
