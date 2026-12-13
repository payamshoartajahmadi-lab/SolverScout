"""Replay three offline selection policies on the current R1/R2 snapshot."""

from __future__ import annotations

from collections import Counter, defaultdict
from dataclasses import dataclass
from fractions import Fraction
from functools import cache
from hashlib import sha256
from itertools import product
import math
from statistics import median

if __package__:
    from . import baseline_metrics as r2
    from .performance_matrix_checks import _at_path
else:
    import baseline_metrics as r2
    from performance_matrix_checks import _at_path


POLICIES = ("random_solver", "rule_based", "ela_knn")
FEATURES = (
    "linear_model_r2", "quadratic_model_r2", "interaction_strength", "objective_skewness",
    "objective_excess_kurtosis", "objective_correlation_mean",
)
K = 3
RULE = "dimensions <= 10: de.original; dimensions > 10: cma_es.mealpy"


class NumpyUnavailable(ImportError):
    """The random replay requires the project's NumPy environment."""


@dataclass(frozen=True)
class KnnModel:
    active_features: tuple[str, ...]
    feature_statistics: dict
    training: dict
    means: dict
    standardized: dict


@cache
def _numpy():
    try:
        import numpy
    except (ImportError, OSError) as exc:
        raise NumpyUnavailable("NumPy is required for Random when an R3 budget passes Gate 1.") from exc
    return numpy


def _choice(solver_id=None, *, reason=None, **evidence):
    return {
        "solver_id": solver_id, "status": "SELECTED" if solver_id else "NOT_EVALUABLE",
        "reason": reason, "evidence": evidence,
    }


def random_solver(seed, problem_math_hash):
    label = f"loa-seed-v1|{seed}|{problem_math_hash}|selection|none|0"
    selection_seed = int.from_bytes(sha256(label.encode("utf-8")).digest()[:8], "big") % 2**32
    numpy = _numpy()
    generator = numpy.random.Generator(numpy.random.PCG64(selection_seed))
    solver = sorted(r2.SOLVERS)[int(generator.integers(len(r2.SOLVERS)))]
    return _choice(solver, selection_seed=selection_seed, problem_math_hash=problem_math_hash)


def rule_based(dimensions):
    solver = "de.original" if dimensions <= 10 else "cma_es.mealpy"
    return _choice(solver, dimensions=dimensions, rule=RULE)


def _finite(value):
    if not math.isfinite(value):
        raise ArithmeticError("A feature calculation produced a non-finite value.")
    return value


def _nullable_median(values):
    present = [_finite(float(value)) for value in values if value is not None]
    return _finite(median(present)) if present else None


def _feature_statistics(training, feature, missing_profile_count):
    values = [vector[feature] for vector in training.values()]
    fill = _nullable_median(values)
    statistics = {"imputation_median": fill, "missing_count": values.count(None),
                  "missing_profile_count": missing_profile_count, "mean": None, "scale": None, "reason": None}
    if fill is None:
        statistics["reason"] = "ALL_MISSING"
        return statistics
    filled = [fill if value is None else value for value in values]
    if min(filled) == max(filled):
        statistics.update(mean=filled[0], scale=0.0, reason="CONSTANT")
        return statistics
    mean = _finite(math.fsum(filled) / len(filled))
    scale = _finite(math.sqrt(math.fsum((value - mean) ** 2 for value in filled) / len(filled)))
    if scale <= 0:
        raise ArithmeticError(f"Feature {feature} has no representable positive population standard deviation.")
    statistics.update(mean=mean, scale=scale)
    return statistics


def _standardize(vector, active, statistics):
    return tuple(_finite((vector[feature] - statistics[feature]["mean"]) / statistics[feature]["scale"])
                 for feature in active)


def _impute(vector, active, statistics):
    replacements = {feature: statistics[feature]["imputation_median"]
                    for feature in active if vector.get(feature) is None}
    return {feature: replacements.get(feature, vector.get(feature)) for feature in active}, replacements


def train_knn(training_profiles, training_means):
    """Fit one training vector per instance, using no held-out profiles or outcomes."""
    if len(training_profiles) < K or training_profiles.keys() != training_means.keys():
        raise ValueError(f"kNN requires at least {K} distinct aligned training instances.")
    training = {
        instance: {feature: _nullable_median(profile.get(feature) for profile in profiles) for feature in FEATURES}
        for instance, profiles in sorted(training_profiles.items())
    }
    missing = {feature: sum(profile.get(feature) is None for profiles in training_profiles.values()
                            for profile in profiles) for feature in FEATURES}
    statistics = {feature: _feature_statistics(training, feature, missing[feature]) for feature in FEATURES}
    active = tuple(feature for feature, info in statistics.items() if info["reason"] is None)
    standardized = {
        instance: _standardize(_impute(vector, active, statistics)[0], active, statistics)
        for instance, vector in training.items()
    }
    means = {instance: {solver: Fraction(str(scores[solver])) for solver in r2.SOLVERS}
             for instance, scores in training_means.items()}
    return KnnModel(active, statistics, training, means, standardized)


def predict_knn(model, features):
    """Select from one held-out profile. Neighbor scores use training NR only."""
    active = model.active_features
    if not active:
        return _choice(reason="NO_USABLE_TRAIN_FEATURES")
    values = {feature: features.get(feature) for feature in active}
    if all(value is None for value in values.values()):
        return _choice(reason="NO_OBSERVED_ACTIVE_FEATURE", active_values=values)
    filled, replacements = _impute(values, active, model.feature_statistics)
    try:
        test = _standardize(filled, active, model.feature_statistics)
        distances = [(_finite(math.fsum((left - right) ** 2 for left, right in zip(test, known, strict=True))), instance)
                     for instance, known in model.standardized.items()]
    except ArithmeticError as exc:
        return _choice(reason="INVALID_FEATURE_DISTANCE", active_values=values,
                       imputed_features=replacements, detail=str(exc))
    closest = sorted(distances)[:K]
    neighbors = [{"instance_id": instance, "distance_squared": distance} for distance, instance in closest]
    scores = {solver: r2._mean([model.means[instance][solver] for _, instance in closest]) for solver in r2.SOLVERS}
    solver, ties = r2._winner(scores, r2.SOLVERS)
    return _choice(solver, active_values=values, imputed_features=replacements,
                   neighbors=neighbors, scores=r2._float_map(scores),
                   scores_exact={solver: str(score) for solver, score in scores.items()}, solver_ties=ties)


def comparison(sbs_nr, vbs_nr, policy_nr):
    """Return exact per-instance comparisons before any reporting conversion."""
    sbs = Fraction(str(sbs_nr))
    vbs = Fraction(str(vbs_nr))
    gap = sbs - vbs
    if gap < 0:
        raise ArithmeticError("The recorded R2 SBS/VBS gap cannot be negative.")
    improvement = sbs - Fraction(str(policy_nr)) if policy_nr is not None else None
    ratio = improvement / gap if improvement is not None and gap else None
    reason = "MISSING_POLICY_DECISION" if improvement is None else ("ZERO_SBS_VBS_GAP" if not gap else None)
    return {"gap": gap, "improvement": improvement, "gap_closed": ratio, "zero_gap": not gap, "reason": reason}


def _serialized_numbers(values):
    return {**{key: float(value) if value is not None else None for key, value in values.items()},
            **{f"{key}_exact": str(value) if value is not None else None for key, value in values.items()}}


def _budget_authorizations(budgets):
    authorizations = {}
    if budgets.keys() != {str(budget) for budget in r2.BUDGETS}:
        raise ValueError("R3 requires one explicit R2 authorization result for each frozen budget.")
    for budget in r2.BUDGETS:
        entry = budgets[str(budget)]
        status, gate = entry.get("status"), entry.get("gate1")
        if status in {"NOT_EVALUATED", "NOT_EVALUABLE"} and gate == status:
            authorizations[str(budget)] = {"status": status, "reason": entry["reason"]}
        elif status == "EVALUATED" and gate in {"PASS", "FAIL"}:
            authorizations[str(budget)] = ({"status": "AUTHORIZED", "reason": None} if gate == "PASS" else
                                           {"status": "SKIPPED_GATE1", "reason": "GATE1_FAIL"})
        else:
            raise ValueError(f"Unknown R2 authorization for budget {budget}: status={status!r}, gate1={gate!r}.")
        authorizations[str(budget)]["r2"] = entry
    return authorizations


def _choice_rows(budget, fold, profiles, attributes, means):
    fold_id = f"{budget}|{fold['test_family']}"
    train = fold["train_ids"]
    training_profiles = {instance: [profiles[instance, seed] for seed in r2.SEEDS] for instance in train}
    training_means = {instance: {solver: means[instance, solver] for solver in r2.SOLVERS} for instance in train}
    fold_record = {"fold_id": fold_id, "budget": budget, "test_family": fold["test_family"],
                   "train_ids": train, "test_ids": fold["test_ids"], "seeds": list(r2.SEEDS),
                   "train_count": fold["train_count"], "test_count": fold["test_count"],
                   "train_profile_count": len(train) * len(r2.SEEDS),
                   "r2_fold": f"folds.csv#{fold_id}", "sbs_solver": fold["sbs_solver"],
                   "sbs_training_means": fold["training_means"], "sbs_ties": fold["sbs_ties"]}
    try:
        model = train_knn(training_profiles, training_means)
    except ArithmeticError as exc:
        model = None
        fold_record.update(status="NOT_EVALUABLE", reason="INVALID_TRAIN_FEATURE_SCALE", detail=str(exc),
                           active_features=[], feature_statistics={}, training={})
    else:
        fold_record.update(status="TRAINED" if model.active_features else "NOT_EVALUABLE",
                           reason=None if model.active_features else "NO_USABLE_TRAIN_FEATURES",
                           active_features=list(model.active_features), feature_statistics=model.feature_statistics,
                           training={instance: {"features": vector,
                                                "normalized_regret_means": r2._float_map(model.means[instance]),
                                                "normalized_regret_means_exact": {solver: str(value) for solver, value
                                                                                  in model.means[instance].items()}}
                                     for instance, vector in model.training.items()})

    decisions = []
    for instance, seed in product(fold["test_ids"], r2.SEEDS):
        dimensions, math_hash = attributes[instance, seed]
        knn = (predict_knn(model, profiles[instance, seed]) if model is not None else
               _choice(reason=fold_record["reason"], detail=fold_record["detail"]))
        knn["evidence"]["profile_key"] = [instance, budget, seed]
        choices = (random_solver(seed, math_hash), rule_based(dimensions), knn)
        for policy, choice in zip(POLICIES, choices, strict=True):
            decisions.append({"budget": budget, "test_family": fold["test_family"], "dimension": dimensions,
                              "instance_id": instance, "seed": seed, "policy": policy, "fold_id": fold_id,
                              "decision_key": f"{instance}|{budget}|{seed}|{policy}", **choice})
    return fold_record, decisions


def _score_decision(decision, indexed):
    solver = decision["solver_id"]
    row = None if solver is None else indexed[decision["instance_id"], solver, decision["budget"], decision["seed"]]
    fields = {"run_key": "run_key", "normalized_regret": "normalized_regret", "run_status": "run_status",
              "solution_status": "solution_status", "charged_fe": "objective_evaluations_charged_total",
              "elapsed_wall_seconds": "elapsed_wall_seconds"}
    recorded = {key: row.get(source) if row is not None else None for key, source in fields.items()}
    missing_wall_time = row is not None and recorded["elapsed_wall_seconds"] is None
    return {**decision, **recorded, "wall_time_reason": "WALL_TIME_NOT_RECORDED" if missing_wall_time else None}


def _instance_comparisons(baselines, decisions, means):
    by_instance = defaultdict(list)
    for decision in decisions:
        by_instance[decision["instance_id"], decision["policy"]].append(decision)
    records = []
    for base, policy in product(baselines, POLICIES):
        instance = base["instance_id"]
        chosen = by_instance[instance, policy]
        valid = [Fraction(str(row["normalized_regret"])) for row in chosen if row["normalized_regret"] is not None]
        p = r2._mean(valid) if len(valid) == len(r2.SEEDS) else None
        s = means[instance, base["sbs_solver"]]
        v = means[instance, base["vbs_solver"]]
        records.append({"budget": base["budget"], "family": base["family"], "dimension": base["dimension"],
                        "instance_id": instance, "policy": policy, "fold_id": chosen[0]["fold_id"],
                        "decision_keys": [row["decision_key"] for row in chosen], "valid_seeds": len(valid),
                        "sbs_solver": base["sbs_solver"], "vbs_solver": base["vbs_solver"],
                        "sbs_nr": s, "vbs_nr": v, "policy_nr": p,
                        "status": "EVALUATED" if p is not None else "NOT_EVALUABLE", **comparison(s, v, p)})
    return records


_INSTANCE_NUMBERS = ("sbs_nr", "vbs_nr", "policy_nr", "improvement", "gap", "gap_closed")
_GROUP_NUMBERS = ("mean_policy_nr", "median_policy_nr", "mean_sbs_nr", "mean_vbs_nr", "mean_improvement",
                  "mean_gap", "sum_improvement", "sum_gap", "ratio_of_sums", "mean_defined_ratios")


def _serialize_instance(row):
    return {**row, **_serialized_numbers({key: row[key] for key in _INSTANCE_NUMBERS})}


def _group_metrics(samples, ratios):
    values = [row["policy_nr"] for row in samples]
    numer = sum((row["improvement"] for row in samples), Fraction())
    denom = sum((row["gap"] for row in samples), Fraction())
    return {
        "mean_policy_nr": r2._mean(values), "median_policy_nr": median(values),
        "mean_sbs_nr": r2._mean([row["sbs_nr"] for row in samples]),
        "mean_vbs_nr": r2._mean([row["vbs_nr"] for row in samples]),
        "mean_improvement": numer / len(samples), "mean_gap": denom / len(samples),
        "sum_improvement": numer, "sum_gap": denom, "ratio_of_sums": numer / denom if denom else None,
        "mean_defined_ratios": r2._mean(ratios) if ratios else None,
    }


def _selected_run_statistics(predictions, complete):
    selected = [row for row in predictions if row["solver_id"] is not None]
    counts = dict(sorted(Counter(row["run_status"] for row in selected).items()))
    wall_count = sum(row["elapsed_wall_seconds"] is not None for row in selected)
    stats = {"status_counts": counts, "mean_charged_fe": None, "mean_wall_seconds": None,
             "wall_time_count": wall_count, "target_rates": None,
             "first_evaluation_to_target": "N/A", "first_wall_seconds_to_target": "N/A"}
    if complete:
        raw = [{**row, "objective_evaluations_charged_total": row["charged_fe"]} for row in selected]
        stats.update(r2._selected_stats(raw, hypothetical=False))
        del stats["hypothetical"]
        del stats["count"]
    return stats


def _group(budget, group_type, group, policy, instances, predictions):
    complete_pairs = sum(row["policy_nr"] is not None for row in instances)
    complete = complete_pairs == len(instances)
    ratios = [row["gap_closed"] for row in instances if row["gap_closed"] is not None]
    zero = sum(row["zero_gap"] for row in instances)
    selected = sum(row["solver_id"] is not None for row in predictions)
    metrics = _group_metrics(instances, ratios) if complete else dict.fromkeys(_GROUP_NUMBERS)
    all_zero = complete and zero == len(instances)
    return {
        "budget": budget, "group_type": group_type, "group": group, "policy": policy,
        "status": "EVALUATED" if complete else "NOT_EVALUABLE",
        "reason": None if complete else "MISSING_POLICY_DECISION",
        "ratio_reason": "ZERO_SBS_VBS_GAP" if all_zero else (None if complete else "MISSING_POLICY_DECISION"),
        "instances": len(instances), "complete_pairs": complete_pairs, "defined_ratios": len(ratios),
        "zero_gap_count": zero, "expected_decisions": len(predictions), "selected_decisions": selected,
        "missing_decisions": len(predictions) - selected,
        "missing_decision_reasons": dict(sorted(Counter(row["reason"] for row in predictions
                                                       if row["solver_id"] is None).items())),
        "solver_counts": {solver: sum(row["solver_id"] == solver for row in predictions) for solver in r2.SOLVERS},
        **_serialized_numbers(metrics), **_selected_run_statistics(predictions, complete),
    }


def _groups(budget, instances, predictions):
    groups = _group_set(budget, "budget", "all", instances, predictions)
    for field, categories in (("family", r2.FAMILIES), ("dimension", r2.DIMENSIONS)):
        for key in categories:
            matching = [row for row in instances if row[field] == key]
            member_ids = {row["instance_id"] for row in matching}
            choices = [row for row in predictions if row["instance_id"] in member_ids]
            groups.extend(_group_set(budget, field, key, matching, choices))
    return groups


def _group_set(budget, group_type, group, instances, predictions):
    return [_group(budget, group_type, group, policy, [row for row in instances if row["policy"] == policy],
                   [row for row in predictions if row["policy"] == policy]) for policy in POLICIES]


def _budget_replay(budget, indexed, instances, folds, baselines, path):
    means = r2._cell_means(indexed, instances, budget)
    profiles, attributes = {}, {}
    for instance, seed in product(instances, r2.SEEDS):
        row = indexed[instance, r2.SOLVERS[0], budget, seed]
        profile = _at_path(row, path)
        profiles[instance, seed] = {feature: profile[feature] for feature in FEATURES}
        attributes[instance, seed] = (row["dimensions"], row["problem_math_hash"])

    trained_folds, choices = [], []
    for fold in folds:
        evidence, fold_choices = _choice_rows(budget, fold, profiles, attributes, means)
        choices.extend(fold_choices)
        trained_folds.append(evidence)
    predictions = [_score_decision(choice, indexed) for choice in choices]
    comparisons = _instance_comparisons(baselines, predictions, means)
    groups = _groups(budget, comparisons, predictions)
    return trained_folds, predictions, [_serialize_instance(row) for row in comparisons], groups


def analyze(rows, budgets, folds, baselines, ela_path):
    """Replay only authorized budgets, with separate selection and evidence lookup."""
    result = {"folds": [], "predictions": [], "instances": [], "groups": [], "numpy_version": None}
    try:
        authorizations = _budget_authorizations(budgets)
    except ValueError as exc:
        reason = "R2_AUTHORIZATION_INVALID"
        invalid = {str(budget): {"status": "NOT_EVALUATED", "reason": reason,
                                 "detail": str(exc), "r2": budgets.get(str(budget))}
                   for budget in r2.BUDGETS}
        return {**result, "status": "NOT_EVALUATED", "reason": reason, "budgets": invalid}
    result["budgets"] = authorizations
    authorized = [int(budget) for budget, entry in authorizations.items() if entry["status"] == "AUTHORIZED"]
    if authorized:
        if rows is None or not ela_path:
            raise ValueError("An authorized R3 budget has no validated source snapshot or ELA path.")
        indexed, instances = r2._index(rows)
        path = ela_path.split(".")
        result["numpy_version"] = _numpy().__version__
        for budget in authorized:
            entry = authorizations[str(budget)]
            try:
                output = _budget_replay(budget, indexed, instances,
                                        [fold for fold in folds if fold["budget"] == budget],
                                        [row for row in baselines if row["budget"] == budget], path)
            except ArithmeticError as exc:
                entry.update(status="NOT_EVALUABLE", reason="ANALYSIS_ARITHMETIC_ERROR", detail=str(exc))
                continue
            for key, data in zip(("folds", "predictions", "instances", "groups"), output, strict=True):
                result[key].extend(data)
            incomplete = any(row["status"] == "NOT_EVALUABLE" for row in output[1])
            entry.update(status="PARTIAL" if incomplete else "EVALUATED",
                         reason="MISSING_POLICY_DECISION" if incomplete else None, profiles=len(instances) * len(r2.SEEDS))

    statuses = {entry["status"] for entry in authorizations.values()}
    errors = statuses & {"NOT_EVALUATED", "NOT_EVALUABLE", "PARTIAL"}
    if not errors:
        return {**result, "status": "COMPLETE" if authorized else "SKIPPED_GATE1", "reason": None}
    if result["predictions"]:
        return {**result, "status": "PARTIAL", "reason": "INCOMPLETE_POLICY_ANALYSIS"}
    error = next(entry for entry in authorizations.values() if entry["status"] in errors)
    return {**result, "status": error["status"], "reason": error["reason"]}
