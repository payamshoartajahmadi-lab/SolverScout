"""R2 acceptance against fresh synthetic matrices and the production R1 validator."""

from __future__ import annotations

import builtins
from collections import Counter
import csv
from fractions import Fraction
from hashlib import sha256
import json
import os
from pathlib import Path
from random import Random
import socket
import subprocess
import sys

import pytest

import test_validate_performance_matrix as r1_fixtures


ROOT = Path(__file__).resolve().parents[1]
ANALYZER = ROOT / "scripts/eval_policies.py"
BUDGETS = (10_000, 20_000)
FAMILIES = ("sphere", "rosenbrock", "rastrigin", "ackley")
ABC, CMA_ES, DE, PSO = r1_fixtures.SOLVERS
WINNERS = dict(zip(FAMILIES, (ABC, CMA_ES, DE, PSO), strict=True))
CSV_OUTPUTS = ("folds.csv", "baselines.csv", "summary.csv")
A_10K = {
    "sphere": {ABC: 0, CMA_ES: 0.21, DE: 0.22, PSO: 0.23},
    "rosenbrock": {ABC: 0.20, CMA_ES: 0, DE: 0.22, PSO: 0.23},
    "rastrigin": {ABC: 0.20, CMA_ES: 0.21, DE: 0, PSO: 0.23},
    "ackley": {ABC: 0.20, CMA_ES: 0.21, DE: 0.22, PSO: 0},
}


def _regret(row, value):
    row.update(f_zero=row["f_star"] + 10.0, best_objective_raw=row["f_star"] + 10.0 * value,
               normalized_regret=value, normalization_error=None)
    for checkpoint in row["checkpoints"]:
        checkpoint["best_objective_raw"] = row["best_objective_raw"]


def _scenario_a(rows):
    for row in rows:
        family, solver = row["family"], row["solver_id"]
        value = A_10K[family][solver] if row["budget"] == 10_000 else (0.05 if WINNERS[family] == solver else 0.10)
        _regret(row, value)
    return rows


def _json(path):
    return json.loads(path.read_bytes())


def _csv(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


@pytest.fixture
def matrix():
    data = r1_fixtures.ValidatePerformanceMatrixTests()
    data.setUp()
    data.mode = "full"
    data.write_metadata(worker_count=8)
    try:
        yield data
    finally:
        data.doCleanups()


def _args(data, output, *options):
    return [
        "--matrix", str(data.matrix), "--metadata", str(data.metadata),
        "--manifest", str(data.manifest), "--references", str(data.references),
        "--runner", str(r1_fixtures.RUNNER), "--seed-count", "10",
        "--ela-path", "landscape_features", "--data-kind", "synthetic",
        "--expected-commit", r1_fixtures.BASE_COMMIT, "--output-dir", str(output), *options,
    ]


def _invoke(data, output, *options):
    return subprocess.run(
        [sys.executable, "-B", "-S", str(ANALYZER), *_args(data, output, *options)],
        cwd=ROOT, capture_output=True, text=True, check=False, timeout=25,
        env={**os.environ, "PYTHONPATH": ""},
    )


def _run(data, rows, name, *, exit_code=0, prevalidate=True):
    data.write_rows(rows)
    output = data.root / name
    if prevalidate:
        data.output = data.root / f"{name}-r1"
        validated = data.invoke(no_site=True)
        assert validated.returncode == 0, validated.stdout + validated.stderr
        evidence = _json(data.output / "validation.json")
        assert evidence["status"] == "PASS" and evidence["all_sections_validated"]
    result = _invoke(data, output)
    assert result.returncode == exit_code, result.stdout + result.stderr
    if prevalidate:
        for filename in ("validation.json", "issues.csv"):
            assert (output / filename).read_bytes() == (data.output / filename).read_bytes()
    return output


def _filter_budget(path, budget):
    return [row for row in _csv(path) if int(row["budget"]) == budget]


@pytest.fixture
def scenario_a(matrix):
    rows = _scenario_a(matrix.fixture_rows())
    return rows, _run(matrix, rows, "scenario-a")


def test_b01_scenario_a_exact_baselines_gate_and_complete_outputs(scenario_a):
    _, output = scenario_a
    validation = _json(output / "validation.json")
    coverage = validation["sections"]["coverage"]
    assert validation["mode"] == "full"
    assert validation["parsed_rows"] == validation["expected_keys"] == validation["unique_keys"] == 2880
    assert validation["missing_keys"] == validation["unexpected_keys"] == validation["duplicate_rows"] == 0
    assert coverage["seen_groups"] == coverage["expected_groups"] == 720
    assert coverage["seen_pilot_keys"] == coverage["expected_pilot_keys"] == 20

    summary = _json(output / "summary.json")
    assert summary["status"] == "COMPLETE"
    folds = _csv(output / "folds.csv")
    baselines = _csv(output / "baselines.csv")
    groups = _csv(output / "summary.csv")
    assert (len(folds), len(baselines), len(groups)) == (8, 72, 16)
    assert [int(row["budget"]) for row in folds] == [10_000] * 4 + [20_000] * 4
    assert [row["test_family"] for row in folds] == list(FAMILIES) * 2
    assert [row["sbs_solver"] for row in folds] == [CMA_ES, ABC, ABC, ABC] * 2
    sphere_10k = json.loads(folds[0]["training_means"])
    assert sphere_10k == pytest.approx({ABC: 0.20, CMA_ES: 0.14, DE: 0.44 / 3, PSO: 0.46 / 3})
    assert all(row["vbs_solver"] == WINNERS[row["family"]] for row in baselines)
    sphere_rows = [row for row in baselines if row["family"] == "sphere" and int(row["budget"]) == 10_000]
    assert len(sphere_rows) == 9
    assert all(float(row["sbs_nr"]) == 0.21 and float(row["vbs_nr"]) == 0 for row in sphere_rows)

    expected = {10_000: (0.2025, 0, 0.2025, "PASS"), 20_000: (0.10, 0.05, 0.05, "FAIL")}
    for budget, values in expected.items():
        info = summary["budgets"][str(budget)]
        assert (info["mean_sbs_nr"], info["mean_vbs_nr"], info["mean_gap"], info["gate1"]) == values
        assert info["input_runs"]["count"] == 1440
        assert info["valid_nr_count"] == 1440
        actual_groups = [row for row in groups if int(row["budget"]) == budget]
        assert Counter(row["group_type"] for row in actual_groups) == {"budget": 1, "family": 4, "dimension": 3}
        assert [int(row["instances"]) for row in actual_groups] == [36, 9, 9, 9, 9, 12, 12, 12]
        assert actual_groups[0]["gate1"] == values[-1]
        assert all(not row["gate1"] for row in actual_groups[1:])
        for baseline in ("SBS", "VBS"):
            run_stats = info["selected_runs"][baseline]
            assert run_stats["count"] == run_stats["wall_time_count"] == 360
            assert run_stats["status_counts"]["completed"] == 360
            assert run_stats["mean_charged_fe"] == budget - 50
            assert run_stats["mean_wall_seconds"] == 6

    for baseline in ("SBS", "VBS"):
        rates = summary["budgets"]["20000"]["selected_runs"][baseline]["target_rates"]
        assert rates["0.10"] == {"successes": 360, "total": 360, "rate": 1}
        assert rates["0.01"] == {"successes": 0, "total": 360, "rate": 0}


def test_b02_lofo_never_uses_splits_and_scores_each_instance_once(scenario_a):
    source, output = scenario_a
    membership = {}
    split_labels = {}
    for row in source:
        membership[row["instance_id"]] = row["family"]
        split_labels[row["instance_id"]] = row["split"]
    assert len(membership) == 36

    folds = _csv(output / "folds.csv")
    baselines = _csv(output / "baselines.csv")
    for budget in BUDGETS:
        tested = []
        for fold in (row for row in folds if int(row["budget"]) == budget):
            train = json.loads(fold["train_ids"])
            test = json.loads(fold["test_ids"])
            assert len(train) == int(fold["train_count"]) == 27
            assert len(test) == int(fold["test_count"]) == 9
            assert set(train).isdisjoint(test)
            assert set(train).union(test) == membership.keys()
            assert set(test) == {key for key, family in membership.items() if family == fold["test_family"]}
            assert {split_labels[key] for key in test} == {"train", "development", "test"}
            tested.extend(test)
        assert Counter(tested) == Counter(membership.keys())
        assert Counter(row["instance_id"] for row in baselines if int(row["budget"]) == budget) == Counter(tested)


def test_b03_held_out_scores_cannot_change_training_means_or_sbs(matrix, scenario_a):
    rows, original = scenario_a
    changed = {ABC: 0.45, CMA_ES: 0.07, DE: 0.37, PSO: 0.39}
    for row in rows:
        if row["budget"] == 10_000 and row["family"] == "sphere":
            _regret(row, changed[row["solver_id"]])
    revised = _run(matrix, rows, "held-out-changed")

    original_fold = _filter_budget(original / "folds.csv", 10_000)[0]
    revised_fold = _filter_budget(revised / "folds.csv", 10_000)[0]
    assert revised_fold["test_family"] == original_fold["test_family"] == "sphere"
    assert revised_fold == original_fold
    observed = [row for row in _filter_budget(revised / "baselines.csv", 10_000) if row["family"] == "sphere"]
    assert len(observed) == 9
    assert all(row["sbs_solver"] == row["vbs_solver"] == CMA_ES for row in observed)
    assert all(float(row["sbs_nr"]) == float(row["vbs_nr"]) == 0.07 for row in observed)


def test_b04_one_budget_cannot_change_other_budget(matrix, scenario_a):
    rows, original = scenario_a
    changed = {ABC: 0.50, CMA_ES: 0.60, DE: 0.65, PSO: 0.02}
    for row in rows:
        if row["budget"] == 10_000:
            _regret(row, changed[row["solver_id"]])
    revised = _run(matrix, rows, "budget-changed")
    revised_low_folds = _filter_budget(revised / "folds.csv", 10_000)
    assert [row["sbs_solver"] for row in revised_low_folds] == [PSO] * 4
    assert revised_low_folds != _filter_budget(original / "folds.csv", 10_000)
    for filename in CSV_OUTPUTS:
        assert _filter_budget(original / filename, 20_000) == _filter_budget(revised / filename, 20_000)
    assert (_json(original / "summary.json")["budgets"]["20000"]
            == _json(revised / "summary.json")["budgets"]["20000"])


def test_b05_scenario_b_gate_threshold_is_exact(matrix):
    rows = matrix.fixture_rows()
    for row in rows:
        if row["solver_id"] == WINNERS[row["family"]]:
            value = 0.05
        else:
            value = 0.15 if row["budget"] == 10_000 else 0.149999
        _regret(row, value)
    output = _run(matrix, rows, "scenario-b")
    budgets = _json(output / "summary.json")["budgets"]
    assert budgets["10000"]["mean_gap"] == 0.10
    assert budgets["10000"]["gate1"] == "PASS"
    assert budgets["20000"]["mean_gap"] == 0.099999
    assert budgets["20000"]["gate1"] == "FAIL"


def test_b05_scenario_c_vbs_is_chosen_after_seed_aggregation(matrix):
    rows = matrix.fixture_rows()
    for row in rows:
        first = row["seed"] < 1410
        values = {ABC: 0 if first else 0.4, CMA_ES: 0.4 if first else 0, DE: 0.8, PSO: 0.8}
        _regret(row, values[row["solver_id"]])
    output = _run(matrix, rows, "scenario-c")
    for row in _csv(output / "folds.csv"):
        assert row["sbs_solver"] == ABC
        assert json.loads(row["sbs_ties"]) == [ABC, CMA_ES]
    for row in _csv(output / "baselines.csv"):
        assert row["sbs_solver"] == row["vbs_solver"] == ABC
        assert json.loads(row["vbs_ties"]) == [ABC, CMA_ES]
        assert float(row["sbs_nr"]) == float(row["vbs_nr"]) == 0.2
        assert float(row["gap"]) == 0
        assert row["zero_gap"].lower() == "true"
    for budget in _json(output / "summary.json")["budgets"].values():
        assert (budget["mean_sbs_nr"], budget["mean_vbs_nr"], budget["mean_gap"], budget["gate1"]) == (0.2, 0.2, 0, "FAIL")
    for row in _csv(output / "summary.csv"):
        if row["group_type"] == "budget":
            assert int(row["zero_gap_count"]) == int(row["instances"]) == 36


def test_b05_valid_nr_outside_unit_interval_is_not_clipped(matrix):
    rows = _scenario_a(matrix.fixture_rows())
    for row in rows:
        if row["budget"] == 10_000 and row["family"] == "sphere":
            _regret(row, 1.5)
        if row["budget"] == 10_000 and row["family"] == "rosenbrock" and row["solver_id"] == CMA_ES:
            _regret(row, -1e-14)
    output = _run(matrix, rows, "nr-outside-unit-interval")
    baselines = _filter_budget(output / "baselines.csv", 10_000)
    sphere = [row for row in baselines if row["family"] == "sphere"]
    rosenbrock = [row for row in baselines if row["family"] == "rosenbrock"]
    assert len(sphere) == len(rosenbrock) == 9
    assert all(float(row["sbs_nr"]) == float(row["vbs_nr"]) == 1.5 for row in sphere)
    assert all(row["vbs_solver"] == CMA_ES and float(row["vbs_nr"]) == -1e-14 for row in rosenbrock)


def test_b06_scenario_d_missing_outcome_only_prevents_affected_budget(matrix):
    rows = _scenario_a(matrix.fixture_rows())
    missing = next(row for row in rows if (row["budget"], row["family"], row["solver_id"]) == (10_000, "sphere", ABC))
    r1_fixtures.mark_failed(missing)
    output = _run(matrix, rows, "scenario-d", exit_code=1)
    validation = _json(output / "validation.json")
    assert validation["status"] == "PASS" and validation["all_sections_validated"]
    assert validation["unique_keys"] == 2880 and validation["valid_regret_rows"] == 2879
    assert validation["run_status_counts"]["failed"] == validation["warnings"] == 1
    summary = _json(output / "summary.json")
    assert summary["status"] == "PARTIAL"
    affected, unaffected = (summary["budgets"][str(budget)] for budget in BUDGETS)
    assert affected["status"] == "NOT_EVALUABLE"
    assert affected["reason"] == "MISSING_NUMERIC_OUTCOME"
    assert affected["valid_nr_count"] == 1439 and affected["input_runs"]["count"] == 1440
    assert affected["missing_outcomes"] == [
        {key: missing[key] for key in ("run_key", "run_status", "normalization_error", "instance_id",
                                        "solver_id", "budget", "seed")},
    ]
    assert affected["mean_gap"] is None
    assert unaffected["mean_gap"] == 0.05 and unaffected["gate1"] == "FAIL"
    for filename, count in zip(CSV_OUTPUTS, (4, 36, 8), strict=True):
        artifact = _csv(output / filename)
        assert len(artifact) == count and {int(row["budget"]) for row in artifact} == {20_000}
    report = (output / "summary.md").read_text(encoding="utf-8")
    assert "NOT_EVALUABLE" in report and "MISSING_NUMERIC_OUTCOME" in report


def test_b06_timeout_retains_regret_but_cannot_reach_goal_or_supply_missing_wall_time(matrix):
    rows = _scenario_a(matrix.fixture_rows())
    timeout = next(row for row in rows if (row["budget"], row["family"], row["solver_id"]) == (20_000, "sphere", CMA_ES))
    timeout.update(run_status="timed_out", job_status="failed", termination_reason="time_budget",
                   main_success=False, elapsed_wall_seconds=None, worker_elapsed_seconds=200.0)
    output = _run(matrix, rows, "timeout-with-nr")
    info = _json(output / "summary.json")["budgets"]["20000"]
    sbs, vbs = info["selected_runs"]["SBS"], info["selected_runs"]["VBS"]
    assert info["valid_nr_count"] == 1440
    assert info["mean_gap"] == 0.05
    assert info["input_runs"]["status_counts"]["timed_out"] == 1
    assert sbs["status_counts"]["timed_out"] == 1 and sbs["status_counts"]["completed"] == 359
    assert sbs["target_rates"]["0.10"] == {"successes": 359, "total": 360, "rate": 359 / 360}
    assert vbs["target_rates"]["0.10"] == {"successes": 360, "total": 360, "rate": 1}
    assert sbs["wall_time_count"] == 359 and sbs["mean_wall_seconds"] == 6


@pytest.mark.parametrize(
    ("defect", "r1_codes"),
    [
        ("pilot", {"MISSING_KEY"}),
        ("duplicate", {"DUPLICATE_KEY", "MISSING_KEY"}),
        ("ela", {"ela_group_mismatch"}),
        ("hash", {"RUNNER_HASH_MISMATCH"}),
        ("budget", {"fe_budget_exceeded"}),
    ],
)
def test_b07_real_r1_rejects_invalid_matrix_without_producing_analytic_rows(matrix, defect, r1_codes):
    if defect == "pilot":
        matrix.mode = "pilot"
    rows = _scenario_a(matrix.fixture_rows())
    if defect == "duplicate":
        rows[-1] = rows[0].copy()
    elif defect == "ela":
        rows[0]["landscape_features"]["linear_model_r2"] = 0.6
    elif defect == "hash":
        metadata = _json(matrix.metadata)
        metadata["provenance"]["runner_sha256"] = "0" * 64
        matrix.metadata.write_text(json.dumps(metadata), encoding="utf-8")
    elif defect == "budget":
        row = rows[0]
        charged = row["budget"] + 1
        row.update(objective_evaluations_allocated=charged, objective_evaluations_unallocated=0,
                   budget_accounting_valid=False, run_status="budget_violation")
        r1_fixtures.set_evaluations(row, charged)

    output = _run(matrix, rows, f"invalid-{defect}", exit_code=1, prevalidate=False)
    validation = _json(output / "validation.json")
    assert validation["status"] == "FAIL" and not validation["all_sections_validated"]
    assert r1_codes.issubset(issue["code"] for issue in _csv(output / "issues.csv"))
    summary = _json(output / "summary.json")
    assert summary["status"] == "REJECTED"
    assert [summary["budgets"][str(budget)]["gate1"] for budget in BUDGETS] == ["NOT_EVALUATED", "NOT_EVALUATED"]
    assert all(not (output / filename).exists() for filename in CSV_OUTPUTS)
    assert "NOT_EVALUATED" in (output / "summary.md").read_text(encoding="utf-8")


def test_b08_analytic_csv_is_deterministic_for_same_and_shuffled_rows(matrix, scenario_a):
    rows, original = scenario_a
    repeated = _run(matrix, rows, "same-input-again")
    Random(223019).shuffle(rows)
    shuffled = _run(matrix, rows, "shuffled-rows")
    for filename in CSV_OUTPUTS:
        assert (original / filename).read_bytes() == (repeated / filename).read_bytes() == (shuffled / filename).read_bytes()
    original_summary, repeated_summary, shuffled_summary = [
        _json(output / "summary.json") for output in (original, repeated, shuffled)
    ]
    original_sha = original_summary["files"]["matrix"]["sha256"]
    assert original_sha == repeated_summary["files"]["matrix"]["sha256"]
    assert original_sha != shuffled_summary["files"]["matrix"]["sha256"]
    assert original_summary["budgets"] == repeated_summary["budgets"] == shuffled_summary["budgets"]


def test_b09_input_hashes_and_output_bytes_are_preserved(matrix):
    rows = _scenario_a(matrix.fixture_rows())
    matrix.write_rows(rows)
    input_hashes = {path: sha256(path.read_bytes()).hexdigest() for path in matrix.input_paths}
    output = matrix.root / "new-output"
    first = _invoke(matrix, output)
    assert first.returncode == 0, first.stdout + first.stderr
    before = {path.name: path.read_bytes() for path in output.iterdir()}
    link = matrix.root / "symlink-output"
    link.symlink_to(output, target_is_directory=True)
    missing = matrix.root / "missing-target"
    dangling = matrix.root / "dangling-output"
    dangling.symlink_to(missing, target_is_directory=True)
    for current in (output, link, dangling):
        refused = _invoke(matrix, current)
        assert refused.returncode == 2, refused.stdout + refused.stderr
    assert link.is_symlink() and dangling.is_symlink() and not missing.exists()
    assert {path.name: path.read_bytes() for path in output.iterdir()} == before
    assert {path: sha256(path.read_bytes()).hexdigest() for path in matrix.input_paths} == input_hashes


def test_b09_input_change_after_actual_r1_pass_is_rejected(matrix, monkeypatch):
    from scripts import eval_policies

    matrix.write_rows(_scenario_a(matrix.fixture_rows()))
    original = matrix.matrix.read_bytes()
    actual_audit = eval_policies.r1._audit

    def audit_then_change(args):
        validation, issues = actual_audit(args)
        assert validation["status"] == "PASS"
        matrix.matrix.write_bytes(original + b"\n")
        return validation, issues

    monkeypatch.setattr(eval_policies.r1, "_audit", audit_then_change)
    output = matrix.root / "input-changed"
    assert eval_policies.main(_args(matrix, output)) == 1
    validation = _json(output / "validation.json")
    assert validation["status"] == "PASS"
    assert validation["files"]["matrix"]["sha256"] == sha256(original).hexdigest()
    summary = _json(output / "summary.json")
    assert summary["reason"] == "INPUT_CHANGED"
    assert [summary["budgets"][str(budget)]["gate1"] for budget in BUDGETS] == ["NOT_EVALUATED", "NOT_EVALUATED"]
    assert all(not (output / filename).exists() for filename in CSV_OUTPUTS)
    assert matrix.matrix.read_bytes() == original + b"\n"


def test_b09_analysis_uses_only_recorded_values_without_solver_worker_or_network(matrix, monkeypatch):
    matrix.write_rows(_scenario_a(matrix.fixture_rows()))
    actual_import = builtins.__import__
    actual_popen = subprocess.Popen

    def forbid_calculation_import(name, globals=None, locals=None, fromlist=(), level=0):
        package = name.split(".")[0]
        assert package not in {"p_mc_optimizer", "mealpy", "numpy", "multiprocessing", "httpx"}, name
        assert "run_performance_matrix" not in name, name
        assert "run_performance_matrix" not in (fromlist or ()), name
        return actual_import(name, globals, locals, fromlist, level)

    def git_provenance_only(command, *args, **kwargs):
        assert isinstance(command, (list, tuple)) and Path(command[0]).name == "git", command
        assert list(command[1:]) == ["rev-parse", "HEAD"], command
        return actual_popen(command, *args, **kwargs)

    def forbid_network(*args, **kwargs):
        pytest.fail("R2 attempted a network connection during synthetic analysis")

    with monkeypatch.context() as guard:
        guard.setattr(builtins, "__import__", forbid_calculation_import)
        guard.setattr(subprocess, "Popen", git_provenance_only)
        guard.setattr(socket.socket, "connect", forbid_network)
        guard.setattr(socket, "create_connection", forbid_network)
        from scripts import eval_policies

        assert eval_policies.main(_args(matrix, matrix.root / "offline-guard")) == 0


def test_b10_outputs_carry_provenance_and_reconstruct_sbs_and_vbs_from_source_keys(scenario_a):
    source, output = scenario_a
    by_key = {row["run_key"]: row for row in source}
    summary = _json(output / "summary.json")
    source_commit = r1_fixtures.BASE_COMMIT
    head_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    assert summary["producer_commit"] == source_commit
    assert summary["analyzer_commit"] == head_commit != source_commit
    assert summary["research_result"] == _json(output / "validation.json")["research_result"] == "NOT_EVALUATED"
    assert summary["data_kind"] == "synthetic"
    for filename in CSV_OUTPUTS:
        assert {row["data_kind"] for row in _csv(output / filename)} == {"synthetic"}
    row = next(row for row in _filter_budget(output / "baselines.csv", 10_000) if row["family"] == "sphere")
    seeds = json.loads(row["seeds"])
    assert seeds == list(range(1405, 1415))
    for baseline in ("sbs", "vbs"):
        solver_id = row[f"{baseline}_solver"]
        keys = {f'{row["instance_id"]}|{solver_id}|{row["budget"]}|{seed}' for seed in seeds}
        assert len(keys) == 10 and keys.issubset(by_key)
        scores = [Fraction(str(by_key[key]["normalized_regret"])) for key in keys]
        assert Fraction(row[f"{baseline}_nr"]) == sum(scores) / 10

    report = (output / "summary.md").read_text(encoding="utf-8")
    assert "مصنوعی" in report and "NOT_EVALUATED" in report
    assert "0.2025" in report and "0.05" in report and "PASS" in report and "FAIL" in report
    for csv_name in CSV_OUTPUTS:
        assert csv_name in report
    for row in _csv(output / "summary.csv"):
        if row["group_type"] == "budget":
            budget = summary["budgets"][row["budget"]]
            assert float(row["mean_gap"]) == budget["mean_gap"]
            assert row["gate1"] == budget["gate1"]


def test_b10_expected_commit_binds_to_data_producer_not_analysis_commit(matrix):
    matrix.write_rows(_scenario_a(matrix.fixture_rows()))
    wrong_commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    assert wrong_commit != r1_fixtures.BASE_COMMIT
    output = matrix.root / "wrong-producer"
    result = _invoke(matrix, output, "--expected-commit", wrong_commit)
    assert result.returncode == 1, result.stdout + result.stderr
    assert "COMMIT_HASH_MISMATCH" in {row["code"] for row in _csv(output / "issues.csv")}
    assert all(not (output / filename).exists() for filename in CSV_OUTPUTS)
