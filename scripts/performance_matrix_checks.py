"""Checks on recorded SolverScout matrix rows. This module never evaluates a problem."""

from __future__ import annotations

import json
import math
from collections import Counter, defaultdict

DEFAULT_ELA_PATH = "profile.landscape_features"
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


def _structure(row, instance, metadata, solver_cards, report):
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

    solver = row["solver_id"]
    card = row.get("solver_card")
    if (not isinstance(card, dict) or card.get("algorithm_id") != solver
            or not isinstance(card.get("config_id"), str) or not card["config_id"]
            or not isinstance(card.get("configuration_snapshot"), dict)
            or not card["configuration_snapshot"]):
        report("structure", "solver_card_invalid",
               "solver_card must identify the row solver and provide its configuration snapshot.")
    else:
        encoded = json.dumps(card, sort_keys=True, separators=(",", ":"))
        if encoded != solver_cards.setdefault(solver, encoded):
            report("structure", "solver_config_changed", "Solver card differs from its first recorded snapshot.")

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


def _accounting(row, time_cap, report):
    limit = row.get("objective_evaluation_budget")
    if type(limit) is not int or limit != row["budget"]:
        report("accounting", "fe_budget_mismatch", "objective_evaluation_budget does not equal the run budget.")
    values = [row.get(field) for field in _FE_FIELDS]
    invalid = [field for field, value in zip(_FE_FIELDS, values) if type(value) is not int or value < 0]
    if invalid:
        report("accounting", "fe_components_invalid", f"Nonnegative integer FE fields required: {', '.join(invalid)}.")
    else:
        known, unknown, reserved, charged, allocated, unallocated, unused = values
        if charged != known + unknown + reserved:
            report("accounting", "fe_total_mismatch", "Charged FE differs from known + unknown charged + active reservations.")
        if allocated != charged + unused or allocated + unallocated != row["budget"]:
            report("accounting", "fe_allocation_mismatch", "Allocated, unallocated and unused FE do not reconcile.")
        if charged > row["budget"] or known + unknown + reserved > row["budget"]:
            report("accounting", "fe_budget_exceeded", "Charged FE exceeds the declared evaluation budget.")
        accounting_valid = type(limit) is int and known + unknown + reserved <= limit
        if row.get("budget_accounting_valid") is not accounting_valid:
            report("accounting", "fe_flag_mismatch", "budget_accounting_valid disagrees with the runner's FE formula.")
        if row.get("run_status") in _RUN_STATUSES and (row["run_status"] == "budget_violation") == accounting_valid:
            report("accounting", "fe_status_mismatch", "Run outcome disagrees with the computed FE budget status.")

    has_wall_time = False
    for field in _TIMING_FIELDS:
        value = row.get(field)
        if value is None:
            continue
        if not _number(value) or value < 0:
            report("accounting", "run_time_invalid", f"{field} must be a finite nonnegative duration.")
            continue
        has_wall_time |= field != "elapsed_compute_seconds"
        if value > time_cap:
            report("accounting", "run_time_exceeded", f"{field} exceeds the {time_cap}-second cap.")
    if not has_wall_time:
        report("accounting", "run_time_missing", "Wall or worker duration is required to check the time cap.")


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
    if reference_matches and zero_consistent:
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
    if type(profile.get("sample_count")) is not int or profile["sample_count"] != 492:
        report("ela", "ela_sample_count", "An ELA v1 profile must have 492 samples.")
        return False
    statuses = profile.get("feature_status")
    if (profile.get("schema_version") != "ela.v1" or profile.get("valid") is not True
            or type(profile.get("dimension")) is not int or profile["dimension"] != dimensions
            or not isinstance(statuses, dict) or any(not isinstance(value, str) for value in statuses.values())
            or any(field not in profile or (profile[field] is not None and not _number(profile[field]))
                   for field in _FEATURES)):
        report("ela", "ela_shape_invalid", "ELA v1 feature values, dimension, validity or status fields are invalid.")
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
    zero_by_instance = {}
    seen = set()
    for line, row in rows:
        run_key = row["run_key"]

        def report(section, code, message):
            issue(section, code, message, run_key, line)

        status = row.get("run_status")
        if status not in _RUN_STATUSES:
            report("structure", "run_status_invalid", "run_status is not a producer-defined outcome.")
            status = "invalid"
        elif status == "completed" and (row.get("job_status") != "completed"
                                        or row.get("solution_status") != "valid_best_found"):
            report("structure", "run_status_mismatch", "Completed outcome disagrees with the recorded job or solution status.")
        if run_key not in seen:
            counts[status] += 1
            seen.add(run_key)

        _structure(row, instances[row["instance_id"]], metadata, solver_cards, report)
        _accounting(row, time_cap, report)
        _regret(row, references.get(row["instance_id"]), zero_by_instance, regret, report)

        group = (row["instance_id"], row["budget"], row["seed"])
        profiles = by_group[group]
        group_rows.setdefault(group, (run_key, line))
        profile = _at_path(row, parts)
        if profile is None:
            ela["rows_missing_features"] += 1
        elif _check_profile(profile, row.get("dimensions"), report):
            ela["rows_with_features"] += 1
            previous = profiles.setdefault(row["solver_id"], (profile, run_key, line))[0]
            if profile != previous:
                report("ela", "ela_group_mismatch", "ELA evidence differs for repeated records of the same run.")
        else:
            ela["rows_invalid_features"] += 1

    has_mapped_evidence = bool(ela["rows_with_features"] or ela["rows_invalid_features"])
    ela["status"] = "PASS" if has_mapped_evidence else "NOT_RUN"
    for group, profiles in by_group.items():
        if len(profiles) == 4:
            ela["groups_checked"] += 1
        else:
            ela["groups_incomplete"] += 1
            identity = "|".join(map(str, group))
            issue("ela", "ela_missing", f"Group {identity} has {len(profiles)} of 4 valid solver profiles.",
                  *group_rows[group], severity="error" if ela_path or has_mapped_evidence else "warning")
        recorded = iter(profiles.values())
        first = next(recorded, None)
        if first is not None:
            for profile, run_key, line in recorded:
                if profile != first[0]:
                    issue("ela", "ela_group_mismatch",
                          "ELA profile differs across solvers for the same instance, budget and seed.", run_key, line)
    return {
        "structure": {"rows_checked": len(rows), "run_status_counts": dict(counts)},
        "accounting": {"rows_checked": len(rows)},
        "regret": regret,
        "ela": ela,
    }
