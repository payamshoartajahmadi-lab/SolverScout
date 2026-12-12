"""Checks on recorded SolverScout matrix rows. This module never evaluates a problem."""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict

DEFAULT_ELA_PATH = "landscape_features"

# Frozen registry.py and domain/models.py at 711236d1d737a0eee3869e2b549d65ff1c87cf48.
_SOLVER_DEFAULTS = {"epoch": 100_000, "pop_size": 30}
_SOLVER_CARD_CONTRACT = {
    "abc.original": ("abc.default.v1", "mealpy.swarm_based.ABC.OriginalABC", {"n_limits": 50}),
    "cma_es.mealpy": ("cma_es.mealpy.default.v1", "mealpy.evolutionary_based.ES.CMA_ES", {}),
    "de.original": ("de.default.v1", "mealpy.evolutionary_based.DE.OriginalDE", {"wf": 0.7, "cr": 0.9, "strategy": 0}),
    "pso.original": ("pso.default.v1", "mealpy.swarm_based.PSO.OriginalPSO", {"c1": 2.05, "c2": 2.05, "w": 0.4}),
}
_PREFLIGHT_EVALUATIONS = 8
_PROFILE_EVALUATIONS = 492
_VERIFICATION_EVALUATIONS = 2
_FE_FIELDS = (
    "objective_evaluations_known",
    "objective_evaluations_unknown_charged",
    "objective_evaluations_reserved_active",
    "objective_evaluations_charged_total",
    "objective_evaluations_allocated",
    "objective_evaluations_unallocated",
    "objective_evaluations_unused",
)
_RUN_STATUSES = ("completed", "failed", "timed_out", "budget_violation")
_TIMING_FIELDS = ("elapsed_wall_seconds", "worker_elapsed_seconds", "elapsed_compute_seconds")
_FEATURES = (
    "objective_skewness", "objective_excess_kurtosis", "objective_coefficient_of_variation",
    "linear_model_r2", "quadratic_model_r2", "quadratic_r2_gain",
    "objective_correlation_mean", "objective_correlation_max", "variable_correlation_mean",
    "variable_correlation_max", "interaction_strength",
)
_REFERENCE_REL_TOL = 1e-10
_REFERENCE_ABS_TOL = 1e-12


def _number(value):
    if type(value) not in (int, float):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _card_signature(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"))


def _solver_card(row, solver_cards, report):
    solver = row["solver_id"]
    card = row.get("solver_card")
    if not isinstance(card, dict):
        report("structure", "solver_card_invalid", "solver_card must be a JSON object.")
        return

    config_id, class_path, parameters = _SOLVER_CARD_CONTRACT[solver]
    expected = {
        "algorithm_id": solver,
        "config_id": config_id,
        "class_path": class_path,
        "library_version": "3.0.3",
        "adapter_version": "1.0",
        "configuration_snapshot": _SOLVER_DEFAULTS | parameters,
    }
    # JSON distinguishes booleans from numeric values and preserves numeric representation.
    differs = [field for field, value in expected.items()
               if _card_signature(card.get(field)) != _card_signature(value)]
    if differs:
        report("structure", "solver_card_contract_mismatch",
               f"Solver card does not match the frozen registry fields: {', '.join(differs)}.")

    encoded = _card_signature(card)
    if encoded != solver_cards.setdefault(solver, encoded):
        report("structure", "solver_config_changed", "Solver card differs from its first recorded snapshot.")


def _job_identity(row, line, job_ids, report):
    job_id = row.get("job_id")
    if not isinstance(job_id, str) or not job_id.strip():
        report("structure", "job_id_invalid", "job_id must be a nonempty string.")
        return
    first_key, first_line = job_ids.setdefault(job_id, (row["run_key"], line))
    if row["run_key"] != first_key:
        report("structure", "job_id_conflict",
               f"The same job_id identifies run {first_key} at line {first_line} and another run at line {line}.")


def _structure(row, instance, metadata, report):
    wanted = {name: instance.get(name) for name in ("dimensions", "split", "generator_seed", "problem_math_hash")}
    wanted["family"] = row["instance_id"].split("_", 1)[0]
    for field, value in wanted.items():
        actual = row.get(field)
        if field not in row or type(actual) is not type(value) or actual != value:
            report("structure", "row_field_mismatch", f"{field} does not match the manifest.")
    commit = row.get("commit_hash")
    provenance = metadata.get("provenance")
    expected_commit = provenance.get("commit_hash") if isinstance(provenance, dict) else None
    if not isinstance(commit, str) or len(commit) != 40 or any(c not in "0123456789abcdef" for c in commit):
        report("structure", "row_commit_invalid", "commit_hash must be a lowercase 40-character Git SHA.")
    elif expected_commit is not None and commit != expected_commit:
        report("structure", "row_commit_mismatch", "commit_hash does not match matrix metadata.")

    environment = row.get("environment")
    if environment is None and row.get("run_status") in ("failed", "budget_violation"):
        # The runner's fallback after a failed report export has no environment object.
        return
    if not isinstance(environment, dict):
        report("structure", "row_environment_invalid", "The recorded job environment is missing or invalid.")
        return
    hardware = metadata.get("hardware_environment")
    hardware = hardware if isinstance(hardware, dict) else {}
    # Only keys shared by the worker report and matrix-level environment are comparable.
    for field in ("python", "platform", "numpy", "mealpy"):
        actual = environment.get(field)
        if not isinstance(actual, str) or not actual:
            report("structure", "row_environment_invalid", f"environment.{field} is missing or invalid.")
        elif field in hardware and actual != hardware[field]:
            report("structure", "row_environment_mismatch", f"environment.{field} does not match metadata.")
    if type(environment.get("master_seed")) is not int or environment["master_seed"] != row["seed"]:
        report("structure", "row_environment_mismatch", "environment.master_seed does not match the run seed.")


def _budget(row, valid_profile, report):
    limit = row.get("objective_evaluation_budget")
    if type(limit) is not int or limit != row["budget"]:
        report("budget", "fe_budget_mismatch", "objective_evaluation_budget does not equal the run budget.")

    values = [row.get(field) for field in _FE_FIELDS]
    invalid = [field for field, value in zip(_FE_FIELDS, values) if type(value) is not int or value < 0]
    if invalid:
        report("budget", "fe_components_invalid", f"Nonnegative integer FE fields required: {', '.join(invalid)}.")
        return None

    known, unknown, reserved, charged, allocated, unallocated, unused = values
    if charged != known + unknown + reserved:
        report("budget", "fe_total_mismatch", "Charged FE differs from known + unknown charged + active reservations.")
    if allocated != charged + unused or allocated + unallocated != row["budget"]:
        report("budget", "fe_allocation_mismatch", "Allocated, unallocated and unused FE do not reconcile.")
    if charged > row["budget"] or known + unknown + reserved > row["budget"]:
        report("budget", "fe_budget_exceeded", "Charged FE exceeds the declared evaluation budget.")
    accounting_valid = type(limit) is int and known + unknown + reserved <= limit
    if row.get("budget_accounting_valid") is not accounting_valid:
        report("budget", "fe_flag_mismatch", "budget_accounting_valid disagrees with the runner's FE formula.")

    completed = row.get("run_status") == "completed"
    if completed and (unknown != 0 or reserved != 0):
        report("budget", "fe_completed_unsettled", "Completed runs must have zero unknown charged and active reserved FE.")
    profiled_minimum = _PREFLIGHT_EVALUATIONS + _PROFILE_EVALUATIONS
    if completed and row.get("solution_status") == "valid_best_found":
        minimum = profiled_minimum + _VERIFICATION_EVALUATIONS
    else:
        minimum = profiled_minimum if valid_profile else 0
    if known < minimum:
        report("budget", "fe_stage_minimum",
               f"Known started FE is {known}; the recorded stages require at least {minimum}.")
    return accounting_valid


def _timing(row, time_cap, report):
    has_wall_time = False
    for field in _TIMING_FIELDS:
        value = row.get(field)
        if value is None:
            continue
        if not _number(value) or value < 0:
            report("timing", "run_time_invalid", f"{field} must be a finite nonnegative duration.")
            continue
        has_wall_time |= field != "elapsed_compute_seconds"
        if value > time_cap:
            report("timing", "run_time_exceeded", f"{field} exceeds the {time_cap}-second cap.")
    if row.get("run_status") == "completed":
        for field in ("elapsed_compute_seconds", "elapsed_wall_seconds"):
            if row.get(field) is None:
                report("timing", "run_time_missing", f"{field} is required for a completed run.")
    elif not has_wall_time:
        report("timing", "run_time_missing", "Wall or worker duration is required to check the time cap.")


def _run_status(row, accounting_valid, report):
    status = row.get("run_status")
    if status not in _RUN_STATUSES:
        report("structure", "run_status_invalid", "run_status is not a producer-defined outcome.")
        return "invalid"
    if accounting_valid is not None and (status == "budget_violation") == accounting_valid:
        report("budget", "fe_status_mismatch", "Run outcome disagrees with the computed FE budget status.")
    verified_completion = row.get("job_status") == "completed" and row.get("solution_status") == "valid_best_found"
    if (accounting_valid is True and row.get("termination_reason") == "time_budget"
            and status not in ("timed_out", "budget_violation")):
        report("structure", "run_status_mismatch", "A time_budget termination with valid accounting must be timed_out.")
    elif status == "completed" and not verified_completion:
        report("structure", "run_status_mismatch", "Completed outcome disagrees with the recorded job or solution status.")
    elif accounting_valid is True and status == "failed" and verified_completion:
        report("structure", "run_status_mismatch", "A verified completed job with valid accounting cannot be marked failed.")
    if status in ("failed", "timed_out"):
        reasons = [f"{field}={row[field]}" for field in ("termination_reason", "worker_exception")
                   if isinstance(row.get(field), str) and row[field]]
        detail = ", ".join(reasons) if reasons else "no termination reason or worker exception was recorded"
        report("structure", f"run_{status}", f"Recorded {status}: {detail}.", severity="warning")
    return status


def _regret(row, reference, zero_by_instance, stats, report):
    expected_star = reference.get("f_star") if isinstance(reference, dict) else None
    star, zero, best = (row.get(field) for field in ("f_star", "f_zero", "best_objective_raw"))
    reference_matches = _number(star) and _number(expected_star) and star == expected_star
    if not reference_matches:
        report("regret", "reference_value_mismatch", "f_star does not match a finite frozen reference.")
    zero_consistent = True
    if _number(zero):
        previous = zero_by_instance.setdefault(row["instance_id"], zero)
        zero_consistent = zero == previous
        if not zero_consistent:
            report("regret", "zero_reference_changed", "Recorded f_zero changes for the same benchmark instance.")
    below_optimum = (
        _number(best) and _number(expected_star) and best < expected_star
        and not math.isclose(best, expected_star, rel_tol=_REFERENCE_REL_TOL, abs_tol=_REFERENCE_ABS_TOL)
    )
    if below_optimum:
        report("regret", "BETTER_THAN_KNOWN_OPTIMUM",
               "The recorded best minimization objective is below the frozen optimum beyond numeric tolerance.")
    valid_gap = _number(zero) and _number(expected_star)
    gap = float(zero) - float(expected_star) if valid_gap else None
    if gap is None or not math.isfinite(gap) or gap <= 0:
        report("regret", "reference_gap_invalid", "f_zero minus the frozen f_star must be finite and positive.")
        return

    regret, error = row.get("normalized_regret"), row.get("normalization_error")
    if best is None:
        stats["unavailable_no_objective"] += 1
        if row.get("run_status") == "completed":
            report("regret", "completed_objective_missing", "A completed run has no recorded best objective.")
        if ("normalized_regret" not in row or regret is not None or error != "no_objective_value"):
            report("regret", "regret_mismatch", "Without an objective, normalized_regret must be null with the runner's reason.")
        return
    if not _number(best):
        report("regret", "objective_value_invalid", "best_objective_raw must be finite or null on a failed run.")
        return
    expected_regret = (float(best) - float(expected_star)) / gap
    if (not math.isfinite(expected_regret) or not _number(regret) or "normalization_error" not in row
            or error is not None or not math.isclose(regret, expected_regret,
                                                      rel_tol=_REFERENCE_REL_TOL, abs_tol=_REFERENCE_ABS_TOL)):
        report("regret", "regret_mismatch", "Normalized regret does not match the finite recorded values and frozen reference.")
        return
    if reference_matches and zero_consistent and not below_optimum:
        stats["valid_values"] += 1
        stats["values_above_one"] += regret > 1


def _at_path(value, parts):
    for part in parts:
        if value is None:
            return None
        if not isinstance(value, dict):
            return value
        value = value.get(part)
    return value


def _check_profile(profile, dimensions, report):
    if not isinstance(profile, dict):
        report("ela", "ela_shape_invalid", "The mapped landscape profile must be a JSON object.")
        return False
    if type(profile.get("sample_count")) is not int or profile["sample_count"] != _PROFILE_EVALUATIONS:
        report("ela", "ela_sample_count", f"An ELA v1 profile must have {_PROFILE_EVALUATIONS} samples.")
        return False
    statuses = profile.get("feature_status")
    if (profile.get("schema_version") != "ela.v1" or profile.get("valid") is not True
            or type(profile.get("dimension")) is not int or profile["dimension"] != dimensions
            or not isinstance(statuses, dict) or any(not isinstance(value, str) for value in statuses.values())
            or any(field not in profile or (profile[field] is not None and not _number(profile[field]))
                   for field in _FEATURES)):
        report("ela", "ela_shape_invalid", "ELA v1 feature values, dimension, validity or status fields are invalid.")
        return False
    if all(profile[field] is None for field in _FEATURES):
        report("ela", "ela_features_empty", "At least one ELA v1 feature must be a finite number.")
        return False
    invalid_r2 = [field for field in ("linear_model_r2", "quadratic_model_r2")
                  if profile[field] is not None and not 0 <= profile[field] <= 1]
    if invalid_r2:
        report("ela", "ela_r2_out_of_range", f"R² must be within [0, 1] for {', '.join(invalid_r2)}.")
        return False
    return True


def validate_rows(rows, instances, references, metadata, time_cap, ela_path, issue):
    """Validate recorded identities, consumption, regret and within-group ELA evidence."""
    counts = Counter(dict.fromkeys((*_RUN_STATUSES, "invalid"), 0))
    regret = {"valid_values": 0, "values_above_one": 0, "unavailable_no_objective": 0}
    ela = {"path": ela_path or DEFAULT_ELA_PATH, "rows_with_features": 0, "rows_missing_features": 0,
           "rows_invalid_features": 0, "groups_checked": 0, "groups_incomplete": 0}
    parts = ela["path"].split(".")
    by_group = defaultdict(dict)
    group_rows = {}
    solver_cards = {}
    job_ids = {}
    zero_by_instance = {}
    seen = set()
    for line, row in rows:
        run_key = row["run_key"]

        def report(section, code, message, severity="error"):
            issue(section, code, message, run_key, line, severity=severity)

        _structure(row, instances[row["instance_id"]], metadata, report)
        _solver_card(row, solver_cards, report)
        _job_identity(row, line, job_ids, report)

        group = (row["instance_id"], row["budget"], row["seed"])
        profiles = by_group[group]
        group_rows.setdefault(group, (run_key, line))
        profile = _at_path(row, parts)
        valid_profile = profile is not None and _check_profile(profile, row.get("dimensions"), report)
        if profile is None:
            ela["rows_missing_features"] += 1
            report("ela", "ela_missing", f"No ELA v1 profile found at {ela['path']}.")
        elif valid_profile:
            ela["rows_with_features"] += 1
            previous = profiles.setdefault(row["solver_id"], (profile, run_key, line))[0]
            if profile != previous:
                report("ela", "ela_group_mismatch", "ELA evidence differs for repeated records of the same run.")
        else:
            ela["rows_invalid_features"] += 1

        status = _run_status(row, _budget(row, valid_profile, report), report)
        if run_key not in seen:
            counts[status] += 1
            seen.add(run_key)
        _timing(row, time_cap, report)
        _regret(row, references.get(row["instance_id"]), zero_by_instance, regret, report)

    row_status = "PASS" if rows else "NOT_RUN"
    ela["status"] = row_status
    for group, profiles in by_group.items():
        if len(profiles) == 4:
            ela["groups_checked"] += 1
        else:
            ela["groups_incomplete"] += 1
            identity = "|".join(map(str, group))
            issue("ela", "ela_group_incomplete", f"Group {identity} has {len(profiles)} of 4 valid solver profiles.",
                  *group_rows[group])
        recorded = iter(profiles.values())
        first = next(recorded, None)
        if first is not None:
            for profile, run_key, line in recorded:
                if profile != first[0]:
                    issue("ela", "ela_group_mismatch",
                          "ELA profile differs across solvers for the same instance, budget and seed.", run_key, line)
    return {
        "structure": {"rows_checked": len(rows), "run_status_counts": dict(counts)},
        "accounting": {"rows_checked": len(rows), "status": row_status},
        "budget": {"rows_checked": len(rows), "status": row_status},
        "timing": {"rows_checked": len(rows), "status": row_status},
        "regret": {**regret, "status": "PASS" if regret["valid_values"] else "NOT_RUN"},
        "ela": ela,
    }
