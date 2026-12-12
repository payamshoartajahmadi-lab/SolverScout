"""Read-only R1 checks against synthetic rows shaped like the frozen runner output."""

from __future__ import annotations

import csv
from collections import Counter
from copy import deepcopy
from hashlib import sha256
from itertools import product
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from uuid import UUID


ROOT = Path(__file__).resolve().parents[1]
RUNNER = ROOT / "scripts/run_performance_matrix.py"
VALIDATOR = ROOT / "scripts/validate_performance_matrix.py"
BUDGETS = (10_000, 20_000)
SOLVERS = ("abc.original", "cma_es.mealpy", "de.original", "pso.original")
BASE_COMMIT = "711236d1d737a0eee3869e2b549d65ff1c87cf48"
HARDWARE = {
    "python": "3.12.16", "platform": "SYNTHETIC", "processor": "SYNTHETIC",
    "cpu_count": 4, "numpy": "1.26.0", "mealpy": "3.0.3",
}
SOLVER_SETTINGS = {
    "abc.original": ("abc.default.v1", "swarm_based.ABC.OriginalABC", {"n_limits": 50}),
    "cma_es.mealpy": ("cma_es.mealpy.default.v1", "evolutionary_based.ES.CMA_ES", {}),
    "de.original": ("de.default.v1", "evolutionary_based.DE.OriginalDE", {"wf": 0.7, "cr": 0.9, "strategy": 0}),
    "pso.original": ("pso.default.v1", "swarm_based.PSO.OriginalPSO", {"c1": 2.05, "c2": 2.05, "w": 0.4}),
}
ELA_FEATURES = (
    "objective_skewness", "objective_excess_kurtosis", "objective_coefficient_of_variation",
    "linear_model_r2", "quadratic_model_r2", "quadratic_r2_gain",
    "objective_correlation_mean", "objective_correlation_max",
    "variable_correlation_mean", "variable_correlation_max", "interaction_strength",
)


def set_evaluations(row, known, unknown=0, active=0):
    charged = known + unknown + active
    row.update(objective_evaluations_known=known, objective_evaluations_unknown_charged=unknown,
               objective_evaluations_reserved_active=active, objective_evaluations_charged_total=charged,
               objective_evaluations_unused=row["objective_evaluations_allocated"] - charged)


def mark_failed(row):
    row.update(run_status="failed", job_status="failed", main_success=False, worker_exception="ValueError",
               best_objective_raw=None, normalized_regret=None, normalization_error="no_objective_value")


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def solver_card(solver):
    config_id, class_path, parameters = SOLVER_SETTINGS[solver]
    boundary = ("MEALPY uniform resampling then FloatVar clipping"
                if solver == "pso.original" else "MEALPY FloatVar clipping")
    return {
        "algorithm_id": solver, "config_id": config_id, "class_path": f"mealpy.{class_path}",
        "library_version": "3.0.3", "adapter_version": "1.0",
        "configuration_snapshot": {"epoch": 100_000, "pop_size": 30, **parameters},
        "boundary_repair": boundary, "rng": "MEALPY default_rng (PCG64) and local random.Random, seeded",
        "mode": "single", "minmax": "min",
    }


def make_row(item, budget, seed, solver, batch, ordinal, f_star):
    key = f"{item['instance_id']}|{solver}|{budget}|{seed}"
    best, zero = f_star + 2.0, f_star + 10.0
    landscape = dict.fromkeys(ELA_FEATURES)
    landscape.update(schema_version="ela.v1", sample_count=492, dimension=item["dimensions"], valid=True,
                     feature_status={"objective_distribution": "available"},
                     objective_skewness=(seed - 1405) / 100, linear_model_r2=0.5)
    return {
        "run_key": key, "batch_mode": batch, "instance_id": item["instance_id"],
        "family": item["instance_id"].split("_", 1)[0],
        **{field: item[field] for field in ("split", "dimensions", "generator_seed", "problem_math_hash")},
        "solver_id": solver, "solver_card": solver_card(solver), "budget": budget, "seed": seed,
        "commit_hash": BASE_COMMIT, "job_id": str(UUID(int=ordinal + 1, version=4)),
        "run_status": "completed", "job_status": "completed", "solution_status": "valid_best_found",
        "termination_reason": "evaluation_budget", "worker_exception": None, "best_objective_raw": best,
        "objective_evaluation_budget": budget, "objective_evaluations_charged_total": budget - 50,
        "budget_accounting_valid": True, "objective_evaluations_known": budget - 50,
        "objective_evaluations_unknown_charged": 0, "objective_evaluations_reserved_active": 0,
        "objective_evaluations_allocated": budget - 20, "objective_evaluations_unallocated": 20,
        "objective_evaluations_unused": 30,
        "elapsed_compute_seconds": 5.0, "elapsed_wall_seconds": 6.0, "worker_elapsed_seconds": 7.0,
        "checkpoints": [
            {"fraction": fraction, "evaluation_limit": int(budget * fraction), "best_objective_raw": best}
            for fraction in (0.01, 0.05, 0.10, 0.25, 0.50, 0.75, 1.00)
        ],
        "execution_history_artifact_ids": [], "artifact_ids": [], "partial": False, "complete": True,
        "main_success": True, "environment": {
            **{key: HARDWARE[key] for key in ("python", "platform", "numpy", "mealpy")},
            "master_seed": seed, "registry_version": "1.0", "prompt_version": "1.0", "rng": "PCG64",
        },
        "f_zero": zero, "f_star": f_star, "normalized_regret": (best - f_star) / (zero - f_star),
        "normalization_error": None, "landscape_features": landscape,
    }


class ValidatePerformanceMatrixTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.matrix = self.root / "performance_matrix.jsonl"
        self.metadata = self.matrix.with_suffix(".meta.json")
        self.manifest = self.root / "benchmark_research.json"
        self.references = self.root / "references.json"
        self.output = self.root / "validation-new"
        shutil.copyfile(ROOT / "examples/benchmark_research.json", self.manifest)
        shutil.copyfile(ROOT / "examples/references.json", self.references)
        self.manifest_data = json.loads(self.manifest.read_bytes())
        self.reference_data = json.loads(self.references.read_bytes())
        self.seeds = self.manifest_data["master_seeds"]
        self.mode = "pilot"
        self.ela_path = None
        self.write_metadata()
        self.input_paths = (self.matrix, self.metadata, self.manifest, self.references, RUNNER)

    def write_metadata(self, **updates):
        empty_hash = sha256(b"").hexdigest()
        metadata = {
            "suite_id": self.manifest_data["suite_id"], "manifest_sha256": digest(self.manifest),
            "generator_version": self.manifest_data["generator_version"], "reference_sha256": digest(self.references),
            "budgets": list(BUDGETS), "solver_ids": list(SOLVERS), "master_seeds": self.seeds,
            "max_compute_seconds": 300, "worker_count": 4, "hardware_environment": HARDWARE,
            "created_at_utc": "2026-12-01T12:00:00+00:00",
            "provenance": {"commit_hash": BASE_COMMIT, "runner_sha256": digest(RUNNER),
                           "working_tree_diff_sha256": empty_hash, "staged_diff_sha256": empty_hash,
                           "working_tree_status": ""},
        }
        metadata.update(updates)
        self.metadata.write_text(json.dumps(metadata), encoding="utf-8")
        return metadata

    def fixture_rows(self):
        instances = self.manifest_data["instances"]
        cases = list(product(instances, BUDGETS))
        pilot_groups = {(cases[index][0]["instance_id"], cases[index][1], self.seeds[0])
                        for index in (0, 18, 36, 53, 71)}
        rows = []
        for index, ((item, budget), seed, solver) in enumerate(product(cases, self.seeds[:10], SOLVERS)):
            identity = (item["instance_id"], budget, seed)
            pilot = identity in pilot_groups
            if pilot or self.mode == "full":
                f_star = self.reference_data[item["instance_id"]]["f_star"]
                rows.append(make_row(item, budget, seed, solver, "pilot" if pilot else "full", index, f_star))
        return rows

    def write_rows(self, rows):
        self.matrix.write_bytes("".join(json.dumps(row, allow_nan=False) + "\n" for row in rows).encode())

    def invoke(self, *extra, no_site=False):
        executable = [sys.executable, "-B"]
        if no_site:
            executable.append("-S")
        selector = ["--ela-path", self.ela_path] if self.ela_path is not None else []
        return subprocess.run(
            [*executable, str(VALIDATOR), "--matrix", str(self.matrix), "--manifest", str(self.manifest),
             "--mode", self.mode, "--seed-count", "10", "--out-dir", str(self.output),
             "--expected-commit", BASE_COMMIT, *selector, *extra],
            cwd=self.root, capture_output=True, text=True, check=False, timeout=15,
            env={**os.environ, "PYTHONPATH": ""} if no_site else None,
        )

    def validation(self, rows=None, code=0, *, extra=(), no_site=False):
        if rows is not None:
            self.write_rows(rows)
        completed = self.invoke(*extra, no_site=no_site)
        self.assertEqual(completed.returncode, code, completed.stdout + completed.stderr)
        report = json.loads((self.output / "validation.json").read_bytes())
        with (self.output / "issues.csv").open(encoding="utf-8", newline="") as stream:
            issues = list(csv.DictReader(stream))
        return report, issues

    def assertRejected(self, section, *, rows=None, code=None):
        report, issues = self.validation(rows, code=1)
        self.assertEqual(report["status"], "FAIL")
        self.assertEqual(report["sections"][section]["status"], "FAIL", issues)
        matching = [row for row in issues if row["section"] == section]
        self.assertTrue(matching, issues)
        if code is not None:
            self.assertIn(code, {row["code"] for row in matching})
        return report, matching

    def test_pilot_coverage_is_twenty_keys_and_five_groups(self):
        rows = self.fixture_rows()
        report, issues = self.validation(rows)
        coverage = report["sections"]["coverage"]
        self.assertEqual((coverage["expected_keys"], coverage["seen_keys"]), (20, 20))
        self.assertEqual((coverage["expected_groups"], coverage["seen_groups"]), (5, 5))
        self.assertEqual(coverage["status"], "PASS")
        self.assertEqual(report["status"], "PASS")
        self.assertEqual(issues, [])

    def test_full_coverage_keeps_the_same_pilot_keys(self):
        pilot = {row["run_key"] for row in self.fixture_rows()}
        self.mode = "full"
        rows = self.fixture_rows()
        report, issues = self.validation(rows)
        coverage = report["sections"]["coverage"]
        self.assertEqual((coverage["expected_keys"], coverage["seen_keys"]), (2880, 2880))
        self.assertEqual((coverage["expected_groups"], coverage["seen_groups"]), (720, 720))
        self.assertEqual(pilot, {row["run_key"] for row in rows if row["batch_mode"] == "pilot"})
        self.assertEqual(report["sections"]["ela"]["groups_checked"], 720)
        self.assertEqual(issues, [])

    def test_duplicate_cannot_hide_a_missing_key(self):
        rows = self.fixture_rows()
        del rows[0]
        rows.append(deepcopy(rows[-1]))
        report, issues = self.assertRejected("coverage", rows=rows)
        coverage = report["sections"]["coverage"]
        self.assertEqual(coverage["seen_keys"], 19)
        self.assertEqual(coverage["missing_keys"], 1)
        self.assertEqual(coverage["duplicate_keys"], 1)
        self.assertTrue(any(row["run_key"] == rows[-1]["run_key"] and int(row["line"]) == 20 for row in issues))

    def test_extra_valid_matrix_key_is_rejected_in_pilot(self):
        rows = self.fixture_rows()
        new = deepcopy(rows[0])
        new["seed"] = self.seeds[1]
        new["environment"]["master_seed"] = self.seeds[1]
        new["run_key"] = "|".join((new["instance_id"], new["solver_id"], str(new["budget"]), str(new["seed"])))
        new["batch_mode"] = "full"
        report, _ = self.assertRejected("coverage", rows=[*rows, new])
        self.assertEqual(report["sections"]["coverage"]["extra_keys"], 1)

    def test_key_and_fields_cannot_disagree(self):
        rows = self.fixture_rows()
        rows[0]["seed"] = self.seeds[1]
        _, issues = self.assertRejected("structure", rows=rows)
        self.assertTrue(any(row["line"] == "1" for row in issues))

    def test_instance_provenance_is_bound_to_manifest(self):
        rows = self.fixture_rows()
        rows[0]["problem_math_hash"] = "0" * 64
        self.assertRejected("structure", rows=rows, code="row_field_mismatch")

    def test_changed_solver_configuration_is_reported(self):
        rows = self.fixture_rows()
        rows[0]["solver_card"]["configuration_snapshot"]["pop_size"] = 60
        self.assertRejected("structure", rows=rows)

    def test_row_commit_must_match_metadata(self):
        rows = self.fixture_rows()
        rows[0]["commit_hash"] = "1" * 40
        self.assertRejected("structure", rows=rows, code="row_commit_mismatch")

    def test_metadata_binds_to_the_frozen_seed_order(self):
        self.write_metadata(master_seeds=list(reversed(self.seeds)))
        self.assertRejected("provenance", rows=self.fixture_rows())

    def test_reference_bytes_are_compared_to_metadata_hash(self):
        self.references.write_bytes(self.references.read_bytes() + b"\n")
        self.assertRejected("provenance", rows=self.fixture_rows())

    def test_runner_hash_is_compared_to_metadata(self):
        metadata = self.write_metadata()
        metadata["provenance"]["runner_sha256"] = "0" * 64
        self.metadata.write_text(json.dumps(metadata), encoding="utf-8")
        self.assertRejected("provenance", rows=self.fixture_rows())

    def test_unterminated_malformed_final_line_is_never_repaired(self):
        rows = self.fixture_rows()
        self.write_rows(rows)
        with self.matrix.open("ab") as stream:
            stream.write(b'{"run_key":')
        initial = {path: digest(path) for path in self.input_paths}
        report, issues = self.validation(code=1)
        self.assertEqual(report["sections"]["coverage"]["seen_keys"], 20)
        self.assertTrue(any(row["line"] == "21" for row in issues))
        self.assertEqual(initial, {path: digest(path) for path in self.input_paths})

    def test_duplicate_json_member_is_invalid_despite_valid_remaining_lines(self):
        rows = self.fixture_rows()
        self.write_rows(rows)
        data = self.matrix.read_bytes().replace(b'{"run_key":', b'{"run_key": "ambiguous", "run_key":', 1)
        self.matrix.write_bytes(data)
        report, issues = self.validation(code=1)
        self.assertEqual(report["sections"]["coverage"]["seen_keys"], 19)
        self.assertTrue(any(row["line"] == "1" for row in issues))
        self.assertEqual(self.matrix.read_bytes(), data)

    def test_invalid_utf8_and_nonfinite_json_do_not_stop_reading(self):
        rows = self.fixture_rows()
        self.write_rows(rows)
        text = b'{"run_key":"\xff"}\n{"f_zero":1e309}\n' + self.matrix.read_bytes()
        text = json.dumps({"run_key": chr(0xD800)}).encode() + b"\n" + text
        self.matrix.write_bytes(text)
        report, issues = self.validation(code=1)
        self.assertEqual(report["sections"]["coverage"]["seen_keys"], 20)
        invalid = {row["line"] for row in issues if row["code"] == "INVALID_JSONL_ROW"}
        self.assertEqual(invalid, {"1", "2", "3"})
        self.assertEqual(self.matrix.read_bytes(), text)

    def test_wrong_type_run_status_still_produces_evidence(self):
        rows = self.fixture_rows()
        rows[0]["run_status"] = {"status": "completed"}
        report, issues = self.assertRejected("structure", rows=rows, code="run_status_invalid")
        self.assertEqual(report["sections"]["coverage"]["seen_keys"], 20)
        self.assertTrue(any(row["line"] == "1" and row["run_key"] == rows[0]["run_key"] for row in issues))

    def test_fe_total_is_recomputed_from_charged_components(self):
        rows = self.fixture_rows()
        row = rows[0]
        mark_failed(row)
        set_evaluations(row, row["budget"] - 80, unknown=1, active=2)
        row["objective_evaluations_charged_total"] -= 1
        row["objective_evaluations_unused"] += 1
        report, issues = self.assertRejected("accounting", rows=rows, code="fe_total_mismatch")
        self.assertEqual(report["section_status"]["budget"], "FAIL")
        self.assertEqual(report["section_status"]["timing"], "PASS")
        self.assertNotIn("fe_allocation_mismatch", {issue["code"] for issue in issues})

    def test_fe_components_reject_booleans(self):
        rows = self.fixture_rows()
        rows[0]["objective_evaluations_unknown_charged"] = True
        self.assertRejected("accounting", rows=rows, code="fe_components_invalid")

    def test_evaluation_count_above_budget_is_flagged(self):
        rows = self.fixture_rows()
        row = rows[0]
        set_evaluations(row, row["budget"] + 3)
        row["objective_evaluations_allocated"] = row["budget"] + 3
        row["objective_evaluations_unallocated"] = 0
        row["objective_evaluations_unused"] = 0
        row["budget_accounting_valid"] = False
        self.assertRejected("accounting", rows=rows, code="fe_budget_exceeded")

    def test_reservation_allocation_must_balance(self):
        rows = self.fixture_rows()
        rows[0]["objective_evaluations_unallocated"] += 1
        self.assertRejected("accounting", rows=rows)

    def test_worker_wall_time_above_300_seconds_is_flagged(self):
        rows = self.fixture_rows()
        rows[0]["worker_elapsed_seconds"] = 300.0001
        self.assertRejected("accounting", rows=rows, code="run_time_exceeded")

    def test_timeout_and_failed_rows_remain_in_valid_key_coverage(self):
        rows = self.fixture_rows()
        rows[0].update(run_status="timed_out", termination_reason="time_budget", main_success=False,
                       worker_elapsed_seconds=300.0, elapsed_wall_seconds=300.0)
        row = rows[1]
        mark_failed(row)
        row.pop("elapsed_wall_seconds")
        row.pop("elapsed_compute_seconds")
        row.pop("solution_status")
        report, issues = self.validation(rows)
        self.assertEqual(report["sections"]["coverage"]["seen_keys"], 20)
        counts = report["sections"]["structure"]["run_status_counts"]
        self.assertEqual({key: counts[key] for key in ("completed", "failed", "timed_out")},
                         {"completed": 18, "failed": 1, "timed_out": 1})
        self.assertEqual([row for row in issues if row["severity"] == "error"], [])
        warnings = {issue["code"] for issue in issues if issue["severity"] == "warning"}
        self.assertTrue({"run_failed", "run_timed_out"}.issubset(warnings))

    def test_regret_is_recomputed_instead_of_trusting_stored_value(self):
        rows = self.fixture_rows()
        rows[0]["normalized_regret"] = 0.8
        self.assertRejected("regret", rows=rows, code="regret_mismatch")

    def test_recorded_optimum_must_match_reference(self):
        rows = self.fixture_rows()
        rows[0]["f_star"] -= 1.0
        self.assertRejected("regret", rows=rows)

    def test_regret_above_one_is_valid_and_reported(self):
        rows = self.fixture_rows()
        row = rows[0]
        row["best_objective_raw"] = row["f_star"] + 15
        row["normalized_regret"] = (row["best_objective_raw"] - row["f_star"]) / (row["f_zero"] - row["f_star"])
        report, _ = self.validation(rows)
        self.assertEqual(report["sections"]["regret"]["values_above_one"], 1)

    def test_nonpositive_regret_denominator_is_flagged(self):
        rows = self.fixture_rows()
        for row in rows:
            if row["instance_id"] == rows[0]["instance_id"]:
                row.update(f_zero=row["f_star"], normalized_regret=None,
                           normalization_error="nonpositive_or_invalid_reference_gap")
        _, issues = self.assertRejected("regret", rows=rows, code="reference_gap_invalid")
        self.assertTrue(all(row["line"] for row in issues))

    def test_overflowing_regret_denominator_is_flagged(self):
        rows = self.fixture_rows()
        instance = rows[0]["instance_id"]
        self.reference_data[instance]["f_star"] = -1e308
        self.references.write_text(json.dumps(self.reference_data), encoding="utf-8")
        self.write_metadata()
        for row in rows:
            if row["instance_id"] == instance:
                row.update(f_star=-1e308, f_zero=1e308, normalized_regret=None,
                           normalization_error="nonpositive_or_invalid_reference_gap")
        self.assertRejected("regret", rows=rows, code="reference_gap_invalid")

    def test_ela_requires_exactly_492_samples(self):
        rows = self.fixture_rows()
        rows[0]["landscape_features"]["sample_count"] = 491
        self.assertRejected("ela", rows=rows, code="ela_sample_count")

    def test_ela_cross_method_change_within_group_is_detected(self):
        rows = self.fixture_rows()
        rows[0]["landscape_features"]["linear_model_r2"] = 0.7
        self.assertRejected("ela", rows=rows, code="ela_group_mismatch")

    def test_missing_ela_does_not_erase_key_coverage(self):
        rows = self.fixture_rows()
        for row in rows:
            del row["landscape_features"]
        report, issues = self.validation(rows, code=1)
        self.assertEqual(report["sections"]["coverage"]["status"], "PASS")
        self.assertEqual(report["sections"]["ela"]["rows_missing_features"], 20)
        self.assertNotEqual(report["sections"]["ela"]["status"], "PASS")
        self.assertIn("ela_missing", {row["code"] for row in issues})

    def test_explicit_missing_ela_path_has_no_fallback(self):
        rows = self.fixture_rows()
        self.ela_path = "profile.landscape_features"
        report, issues = self.validation(rows, code=1)
        self.assertEqual(report["sections"]["coverage"]["status"], "PASS")
        self.assertEqual(report["sections"]["ela"]["status"], "FAIL")
        self.assertEqual(report["ela_path"], self.ela_path)
        self.assertFalse(report["all_sections_validated"])
        self.assertIn("ela_missing", {row["code"] for row in issues})

    def test_explicit_nested_ela_selector_finds_stored_features(self):
        rows = self.fixture_rows()
        self.ela_path = "profile.landscape_features"
        for row in rows:
            row["profile"] = {"landscape_features": row.pop("landscape_features")}
        report, _ = self.validation(rows)
        self.assertEqual(report["sections"]["ela"]["groups_checked"], 5)
        self.assertEqual(report["ela_path"], self.ela_path)

    def test_uniformly_wrong_abc_config_id_and_class_are_rejected(self):
        rows = self.fixture_rows()
        pso = solver_card("pso.original")
        wrong = {field: pso[field] for field in ("config_id", "class_path")}
        for row in rows:
            if row["solver_id"] == "abc.original":
                row["solver_card"].update(wrong)
        _, issues = self.assertRejected("structure", rows=rows, code="solver_card_contract_mismatch")
        self.assertNotIn("solver_config_changed", {issue["code"] for issue in issues})

    def test_uniformly_wrong_abc_population_is_rejected(self):
        rows = self.fixture_rows()
        for row in rows:
            if row["solver_id"] == "abc.original":
                row["solver_card"]["configuration_snapshot"]["pop_size"] = 100
        _, issues = self.assertRejected("structure", rows=rows, code="solver_card_contract_mismatch")
        self.assertNotIn("solver_config_changed", {issue["code"] for issue in issues})

    def test_solver_card_versions_and_boolean_numeric_values_are_checked(self):
        rows = self.fixture_rows()
        rows[0]["solver_card"]["library_version"] = "3.0.2"
        rows[1]["solver_card"]["adapter_version"] = "invalid"
        rows[2]["solver_card"]["configuration_snapshot"]["strategy"] = False
        _, issues = self.assertRejected("structure", rows=rows, code="solver_card_contract_mismatch")
        self.assertEqual({issue["line"] for issue in issues if issue["code"] == "solver_card_contract_mismatch"},
                         {"1", "2", "3"})

    def test_job_id_conflict_reports_both_rows(self):
        rows = self.fixture_rows()
        rows[1]["job_id"] = rows[0]["job_id"]
        report, issues = self.assertRejected("structure", rows=rows, code="job_id_conflict")
        conflict = next(issue for issue in issues if issue["code"] == "job_id_conflict")
        self.assertEqual(conflict["line"], "2")
        self.assertEqual(conflict["run_key"], rows[1]["run_key"])
        self.assertRegex(conflict["message"], r"\b1\b")
        self.assertEqual(report["unique_keys"], 20)

    def test_job_id_must_be_a_nonempty_string(self):
        rows = self.fixture_rows()
        for row, invalid in zip(rows, ("", " ", 42)):
            row["job_id"] = invalid
        _, issues = self.assertRejected("structure", rows=rows, code="job_id_invalid")
        self.assertEqual({issue["line"] for issue in issues if issue["code"] == "job_id_invalid"},
                         {"1", "2", "3"})

    def test_completed_zero_known_evaluations_fails_even_when_ledger_balances(self):
        rows = self.fixture_rows()
        set_evaluations(rows[0], 0)
        report, issues = self.assertRejected("accounting", rows=rows, code="fe_stage_minimum")
        self.assertEqual({issue["code"] for issue in issues}, {"fe_stage_minimum"})
        self.assertEqual(report["section_status"]["budget"], "FAIL")
        self.assertEqual(report["section_status"]["timing"], "PASS")

    def test_completed_evaluation_ledger_cannot_have_unsettled_consumption(self):
        rows = self.fixture_rows()
        for row, unknown, active in ((rows[0], 1, 0), (rows[1], 0, 2)):
            set_evaluations(row, row["objective_evaluations_known"], unknown=unknown, active=active)
        _, issues = self.assertRejected("accounting", rows=rows, code="fe_completed_unsettled")
        self.assertEqual({issue["line"] for issue in issues if issue["code"] == "fe_completed_unsettled"},
                         {"1", "2"})

    def test_completed_run_must_have_compute_and_wall_timing(self):
        rows = self.fixture_rows()
        rows[0].pop("elapsed_compute_seconds")
        rows[1].pop("elapsed_wall_seconds")
        report, issues = self.assertRejected("accounting", rows=rows, code="run_time_missing")
        self.assertEqual(report["section_status"]["budget"], "PASS")
        self.assertEqual(report["section_status"]["timing"], "FAIL")
        self.assertEqual({issue["line"] for issue in issues if issue["code"] == "run_time_missing"}, {"1", "2"})

    def test_elapsed_time_at_exactly_the_cap_is_valid(self):
        rows = self.fixture_rows()
        rows[0].update(elapsed_compute_seconds=300, elapsed_wall_seconds=300, worker_elapsed_seconds=300)
        report, _ = self.validation(rows)
        self.assertEqual(report["section_status"]["timing"], "PASS")

    def test_completed_run_cannot_report_time_budget_termination(self):
        rows = self.fixture_rows()
        rows[0]["termination_reason"] = "time_budget"
        self.assertRejected("structure", rows=rows, code="run_status_mismatch")

    def test_verified_completed_job_cannot_be_reported_as_failed(self):
        rows = self.fixture_rows()
        rows[0]["run_status"] = "failed"
        report, _ = self.assertRejected("structure", rows=rows, code="run_status_mismatch")
        self.assertEqual(report["section_status"]["budget"], "PASS")

    def test_trial_can_time_out_without_time_budget_termination_reason(self):
        rows = self.fixture_rows()
        rows[0]["run_status"] = "timed_out"
        rows[0]["main_success"] = False
        report, issues = self.validation(rows)
        self.assertEqual(report["run_status_counts"]["timed_out"], 1)
        self.assertTrue(any(issue["code"] == "run_timed_out" and issue["severity"] == "warning" for issue in issues))

    def test_profile_and_completed_evaluation_minimums_are_separate(self):
        rows = self.fixture_rows()
        mark_failed(rows[0])
        set_evaluations(rows[0], 499)
        set_evaluations(rows[1], 501)
        # These rows reach the two lower bounds without requiring extra ELA samples.
        mark_failed(rows[2])
        set_evaluations(rows[2], 500)
        set_evaluations(rows[3], 502)
        _, issues = self.assertRejected("accounting", rows=rows, code="fe_stage_minimum")
        self.assertEqual({issue["line"] for issue in issues if issue["code"] == "fe_stage_minimum"},
                         {"1", "2"})

    def test_failed_run_keeps_a_balanced_ledger_with_all_charge_components(self):
        rows = self.fixture_rows()
        row = rows[0]
        mark_failed(row)
        set_evaluations(row, 500, unknown=7, active=3)
        report, issues = self.validation(rows)
        self.assertEqual(report["section_status"]["budget"], "PASS")
        self.assertTrue(any(issue["code"] == "run_failed" and issue["severity"] == "warning" for issue in issues))

    def test_early_failure_does_not_require_an_unreached_stage(self):
        rows = self.fixture_rows()
        row = rows[0]
        mark_failed(row)
        set_evaluations(row, 8)
        for field in ("elapsed_wall_seconds", "elapsed_compute_seconds", "solution_status", "environment",
                      "termination_reason", "landscape_features", "best_objective_raw"):
            row.pop(field)
        report, issues = self.assertRejected("ela", rows=rows, code="ela_missing")
        self.assertEqual(report["section_status"]["budget"], "PASS")
        self.assertEqual(report["section_status"]["timing"], "PASS")
        self.assertEqual(report["sections"]["accounting"]["status"], "PASS")
        self.assertEqual(report["sections"]["coverage"]["status"], "PASS")
        self.assertEqual(report["run_status_counts"]["failed"], 1)
        self.assertEqual(report["valid_regret_rows"], 19)

    def test_objective_better_than_known_optimum_does_not_count_as_valid_regret(self):
        rows = self.fixture_rows()
        row = rows[0]
        row.update(best_objective_raw=row["f_star"] - 1, normalized_regret=-0.1)
        report, _ = self.assertRejected("regret", rows=rows, code="BETTER_THAN_KNOWN_OPTIMUM")
        self.assertEqual(report["valid_regret_rows"], 19)
        self.assertEqual(report["sections"]["coverage"]["seen_keys"], 20)

    def test_rounding_near_known_optimum_remains_valid(self):
        rows = self.fixture_rows()
        row = rows[0]
        row["best_objective_raw"] = row["f_star"] - 1e-13
        row["normalized_regret"] = (row["best_objective_raw"] - row["f_star"]) / (row["f_zero"] - row["f_star"])
        report, _ = self.validation(rows)
        self.assertEqual(report["valid_regret_rows"], 20)

    def test_ela_profile_needs_at_least_one_defined_feature(self):
        rows = self.fixture_rows()
        for row in rows[:4]:
            row["landscape_features"].update(dict.fromkeys(ELA_FEATURES))
        _, issues = self.assertRejected("ela", rows=rows, code="ela_features_empty")
        self.assertNotIn("ela_group_mismatch", {issue["code"] for issue in issues})

    def test_ela_zero_is_a_defined_feature(self):
        rows = self.fixture_rows()
        for row in rows[:4]:
            row["landscape_features"].update(dict.fromkeys(ELA_FEATURES))
            row["landscape_features"]["objective_skewness"] = 0
        report, _ = self.validation(rows)
        self.assertEqual(report["ela_status"], "PASS")
        self.assertEqual(report["ela_path"], "landscape_features")

    def test_ela_r_squared_is_bounded_for_both_models(self):
        rows = self.fixture_rows()
        for row in rows[:4]:
            row["landscape_features"]["linear_model_r2"] = 10
            row["landscape_features"]["quadratic_model_r2"] = -0.25
        report, issues = self.assertRejected("ela", rows=rows, code="ela_r2_out_of_range")
        self.assertEqual(report["sections"]["coverage"]["seen_keys"], 20)
        self.assertNotIn("ela_group_mismatch", {issue["code"] for issue in issues})

    def test_empty_matrix_does_not_report_unchecked_sections_as_validated(self):
        report, _ = self.validation([], code=1)
        self.assertEqual((report["expected_keys"], report["unique_keys"], report["missing_keys"]), (20, 0, 20))
        self.assertEqual(report["sections"]["coverage"]["status"], "FAIL")
        for section in ("accounting", "regret", "ela"):
            self.assertEqual(report["sections"][section]["status"], "NOT_RUN")
        for section in ("budget", "timing", "regret", "ela"):
            self.assertEqual(report["section_status"][section], "NOT_RUN")
        self.assertFalse(report["all_sections_validated"])

    def test_unreadable_matrix_retains_its_read_error(self):
        report, issues = self.validation(code=1)
        self.assertIn("MATRIX_READ_ERROR", {row["code"] for row in issues})
        self.assertEqual(report["sections"]["structure"]["status"], "FAIL")
        self.assertEqual(report["sections"]["accounting"]["status"], "NOT_RUN")

    def test_all_invalid_json_rows_retain_parse_errors(self):
        self.matrix.write_bytes(b'{"run_key":')
        report, issues = self.validation(code=1)
        self.assertIn("INVALID_JSONL_ROW", {row["code"] for row in issues})
        self.assertEqual(report["sections"]["structure"]["status"], "FAIL")
        self.assertEqual(report["sections"]["accounting"]["status"], "NOT_RUN")
        self.assertEqual(report["sections"]["regret"]["status"], "NOT_RUN")
        self.assertEqual(report["sections"]["ela"]["status"], "NOT_RUN")

    def test_all_objectives_missing_with_reason_leaves_regret_not_run(self):
        rows = self.fixture_rows()
        for row in rows:
            mark_failed(row)
        report, issues = self.validation(rows)
        self.assertEqual(report["valid_regret_rows"], 0)
        self.assertEqual(report["section_status"]["regret"], "NOT_RUN")
        self.assertEqual(report["sections"]["regret"]["status"], "NOT_RUN")
        self.assertEqual(report["section_status"]["budget"], "PASS")
        self.assertFalse(report["all_sections_validated"])
        self.assertTrue(any(issue["code"] == "run_failed" and issue["severity"] == "warning" for issue in issues))

    def test_summary_compatibility_fields_use_the_same_counts(self):
        rows = self.fixture_rows()
        repeated = rows[0]
        extra = deepcopy(rows[1])
        extra["seed"] += 10
        extra["run_key"] = "|".join((extra["instance_id"], extra["solver_id"], str(extra["budget"]), str(extra["seed"])))
        mark_failed(rows[-1])
        report, issues = self.validation([*rows, repeated, repeated, extra], code=1)
        coverage = report["sections"]["coverage"]
        self.assertEqual(coverage["duplicate_keys"], 1)
        self.assertEqual(report["duplicate_rows"], 2)
        self.assertEqual((report["expected_keys"], report["unique_keys"]), (20, 21))
        self.assertEqual((report["missing_keys"], report["unexpected_keys"]), (0, 1))
        self.assertEqual(report["valid_regret_rows"], report["sections"]["regret"]["valid_values"])
        self.assertEqual(report["ela_status"], report["section_status"]["ela"])
        self.assertEqual(report["issue_counts"], Counter(row["code"] for row in issues))
        self.assertEqual(report["errors"], sum(row["severity"] == "error" for row in issues))
        self.assertEqual(report["warnings"], sum(row["severity"] == "warning" for row in issues))
        self.assertGreater(report["warnings"], 0)

    def test_existing_output_refusal_preserves_input_and_output_bytes(self):
        rows = self.fixture_rows()
        self.validation(rows)
        paths = (*self.input_paths, self.output / "validation.json", self.output / "issues.csv")
        initial = {path: digest(path) for path in paths}
        completed = self.invoke()
        self.assertEqual(completed.returncode, 2, completed.stdout + completed.stderr)
        self.assertEqual(initial, {path: digest(path) for path in paths})

    def test_output_hashes_and_research_status_are_reported_with_no_dependencies(self):
        rows = self.fixture_rows()
        self.write_rows(rows)
        initial = {path: digest(path) for path in self.input_paths}
        report, _ = self.validation(no_site=True)
        self.assertEqual(report["files"]["matrix"]["sha256"], initial[self.matrix])
        self.assertEqual(report["research_result"], "NOT_EVALUATED")
        self.assertEqual(initial, {path: digest(path) for path in self.input_paths})


if __name__ == "__main__":
    unittest.main()
