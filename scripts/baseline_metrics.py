"""Exact SBS and VBS comparisons from an R1-validated matrix snapshot."""

from __future__ import annotations

from collections import Counter
from fractions import Fraction
from itertools import product
from statistics import median

if __package__:
    from .validate_performance_matrix import BUDGETS, DIMENSIONS, FAMILIES, SOLVERS
else:
    from validate_performance_matrix import BUDGETS, DIMENSIONS, FAMILIES, SOLVERS


SEEDS = tuple(range(1405, 1415))
GATE1_THRESHOLD = Fraction(1, 10)
TARGETS = {"0.10": Fraction(1, 10), "0.01": Fraction(1, 100)}
IDENTITY_FIELDS = ("instance_id", "solver_id", "budget", "seed")


def _index(rows):
    indexed = {}
    instances = {}
    for row in rows:
        identity = tuple(row[field] for field in IDENTITY_FIELDS)
        if row["batch_mode"] == "pilot" and row["seed"] != SEEDS[0]:
            raise ValueError("Timing pilot keys must use the first frozen seed, 1405.")
        if identity in indexed:
            raise ValueError("The matrix contains a repeated instance/solver/budget/seed tuple.")
        indexed[identity] = row
        attributes = (row["family"], row["dimensions"])
        if instances.setdefault(row["instance_id"], attributes) != attributes:
            raise ValueError("An instance has inconsistent family or dimension across runs.")

    groups = Counter(instances.values())
    if groups != dict.fromkeys(product(FAMILIES, DIMENSIONS), 3):
        raise ValueError("Expected 36 distinct instances, three per family and dimension.")
    expected = set(product(instances, SOLVERS, BUDGETS, SEEDS))
    if indexed.keys() != expected:
        raise ValueError("Expected all four solvers, both budgets and seeds 1405–1414 for each instance.")
    return indexed, instances


def _mean(values):
    return sum(values, Fraction()) / len(values)


def _winner(scores, solvers):
    best = min(scores.values())
    tied = [solver for solver in solvers if scores[solver] == best]
    return tied[0], tied


def select_sbs(training_means, solvers):
    """Choose one solver using only the 27 training-instance means for this fold."""
    scores = {solver: _mean([row[solver] for row in training_means]) for solver in solvers}
    winner, tied = _winner(scores, solvers)
    return winner, tied, scores


def _run_stats(rows):
    observed_wall = [Fraction(str(row["elapsed_wall_seconds"])) for row in rows
                     if row.get("elapsed_wall_seconds") is not None]
    return {
        "count": len(rows),
        "status_counts": dict(sorted(Counter(row["run_status"] for row in rows).items())),
        "mean_charged_fe": float(_mean([row["objective_evaluations_charged_total"] for row in rows])),
        "mean_wall_seconds": float(_mean(observed_wall)) if observed_wall else None,
        "wall_time_count": len(observed_wall),
    }


def _selected_stats(rows, *, hypothetical):
    successful_nr = [
        Fraction(str(row["normalized_regret"])) for row in rows
        if row["run_status"] == "completed" and row.get("solution_status") == "valid_best_found"
    ]
    targets = {}
    total = len(rows)
    for label, threshold in TARGETS.items():
        successes = sum(value <= threshold for value in successful_nr)
        targets[label] = {"successes": successes, "total": total, "rate": successes / total}
    return {
        **_run_stats(rows),
        "hypothetical": hypothetical,
        "target_rates": targets,
        "first_evaluation_to_target": "N/A",
        "first_wall_seconds_to_target": "N/A",
    }


def _missing_outcomes(input_rows):
    missing = []
    for row in input_rows:
        if row["normalized_regret"] is not None:
            continue
        if (row.get("normalization_error") != "no_objective_value"
                or row["run_status"] not in ("failed", "timed_out")
                or row.get("best_objective_raw") is not None):
            raise ValueError("A missing NR lacks the recorded failure evidence required by R2.")
        missing.append({field: row[field] for field in
                        (*IDENTITY_FIELDS, "run_key", "run_status", "normalization_error")})
    return missing


def _cell_means(indexed, instance_ids, budget):
    return {
        (instance, solver): _mean([Fraction(str(indexed[instance, solver, budget, seed]["normalized_regret"]))
                                   for seed in SEEDS])
        for instance, solver in product(instance_ids, SOLVERS)
    }


def _float_map(scores):
    return {key: float(value) for key, value in scores.items()}


def _folds_and_baselines(instances, instance_ids, budget, means):
    scores = {instance: {solver: means[instance, solver] for solver in SOLVERS} for instance in instance_ids}
    folds, held_out = [], []
    for family in FAMILIES:
        train_ids = [instance for instance in instance_ids if instances[instance][0] != family]
        test_ids = [instance for instance in instance_ids if instances[instance][0] == family]
        sbs, sbs_ties, training_means = select_sbs([scores[instance] for instance in train_ids], SOLVERS)
        folds.append({
            "budget": budget, "test_family": family,
            "train_ids": train_ids, "test_ids": test_ids,
            "train_count": len(train_ids), "test_count": len(test_ids),
            "training_means": _float_map(training_means), "sbs_solver": sbs, "sbs_ties": sbs_ties,
        })
        for instance in test_ids:
            solver_means = scores[instance]
            vbs, vbs_ties = _winner(solver_means, SOLVERS)
            sbs_nr, vbs_nr = solver_means[sbs], solver_means[vbs]
            gap = sbs_nr - vbs_nr
            if gap < 0:
                raise ArithmeticError("The computed VBS gap cannot be negative.")
            held_out.append({
                "budget": budget, "instance_id": instance, "family": family, "dimension": instances[instance][1],
                "seeds": list(SEEDS), "solver_means": _float_map(solver_means),
                "sbs_solver": sbs, "sbs_nr": sbs_nr, "sbs_ties": sbs_ties,
                "vbs_solver": vbs, "vbs_nr": vbs_nr, "vbs_ties": vbs_ties,
                "gap": gap, "zero_gap": gap == 0,
            })
    return folds, held_out


def _group_stats(budget, group_type, group, rows):
    sbs = [row["sbs_nr"] for row in rows]
    vbs = [row["vbs_nr"] for row in rows]
    mean_gap = _mean([row["gap"] for row in rows])
    return {
        "budget": budget, "group_type": group_type, "group": group, "instances": len(rows),
        "mean_sbs_nr": float(_mean(sbs)), "median_sbs_nr": float(median(sbs)),
        "mean_vbs_nr": float(_mean(vbs)), "median_vbs_nr": float(median(vbs)),
        "mean_gap": float(mean_gap), "zero_gap_count": sum(row["zero_gap"] for row in rows),
        "gate1": ("PASS" if mean_gap >= GATE1_THRESHOLD else "FAIL") if group_type == "budget" else None,
    }


def _aggregates(budget, held_out):
    groups = [_group_stats(budget, "budget", "all", held_out)]
    for field, values in (("family", FAMILIES), ("dimension", DIMENSIONS)):
        for group in values:
            groups.append(_group_stats(budget, field, group, [row for row in held_out if row[field] == group]))
    return groups


def _selection_rows(indexed, held_out, policy_column):
    return [
        indexed[row["instance_id"], row[policy_column], row["budget"], seed]
        for row in held_out for seed in SEEDS
    ]


def analyze(rows):
    """Return per-budget decisions and deterministically ordered fold, baseline, and group records."""
    indexed, instances = _index(rows)
    instance_ids = sorted(instances, key=lambda inst: (FAMILIES.index(instances[inst][0]), inst))
    budgets, folds, baselines, aggregates = {}, [], [], []
    for budget in BUDGETS:
        input_rows = [
            indexed[instance, solver, budget, seed]
            for instance, solver, seed in product(instance_ids, SOLVERS, SEEDS)
        ]
        missing = _missing_outcomes(input_rows)
        result = {
            "valid_nr_count": len(input_rows) - len(missing),
            "missing_outcome_count": len(missing),
            "incomplete_cell_count": len({(row["instance_id"], row["solver_id"]) for row in missing}),
            "missing_outcomes": missing,
            "input_runs": _run_stats(input_rows),
        }
        budgets[str(budget)] = result
        if missing:
            result.update(
                status="NOT_EVALUABLE", reason="MISSING_NUMERIC_OUTCOME", gate1="NOT_EVALUABLE",
                mean_gap=None, mean_gap_exact=None, mean_sbs_nr=None, mean_vbs_nr=None, selected_runs={},
            )
            continue

        means = _cell_means(indexed, instance_ids, budget)
        budget_folds, held_out = _folds_and_baselines(instances, instance_ids, budget, means)
        groups = _aggregates(budget, held_out)
        overall = groups[0]
        result.update(
            status="EVALUATED", reason=None, gate1=overall["gate1"],
            mean_gap=overall["mean_gap"], mean_gap_exact=str(_mean([row["gap"] for row in held_out])),
            mean_sbs_nr=overall["mean_sbs_nr"], mean_vbs_nr=overall["mean_vbs_nr"],
            selected_runs={
                "SBS": _selected_stats(_selection_rows(indexed, held_out, "sbs_solver"), hypothetical=False),
                "VBS": _selected_stats(_selection_rows(indexed, held_out, "vbs_solver"), hypothetical=True),
            },
        )
        folds.extend(budget_folds)
        baselines.extend({**row, **{key: float(row[key]) for key in ("sbs_nr", "vbs_nr", "gap")}}
                         for row in held_out)
        aggregates.extend(groups)
    return budgets, folds, baselines, aggregates
