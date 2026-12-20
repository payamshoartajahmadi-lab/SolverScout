"""Pure reproduction of the frozen R3 three-neighbor deterministic policy.

No research package is imported. Callers must supply one split and its
training-only profiles and outcomes; held-out outcomes are never accepted.
"""

from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction
import math
from statistics import median


FEATURES = (
    "linear_model_r2", "quadratic_model_r2", "interaction_strength", "objective_skewness",
    "objective_excess_kurtosis", "objective_correlation_mean",
)
R3_SOLVERS = ("abc.original", "cma_es.mealpy", "de.original", "pso.original")
K = 3


@dataclass(frozen=True)
class KnnModel:
    active_features: tuple[str, ...]
    feature_statistics: dict
    training: dict
    means: dict
    standardized: dict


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
    stats = {"imputation_median": fill, "missing_count": values.count(None),
             "missing_profile_count": missing_profile_count, "mean": None, "scale": None, "reason": None}
    if fill is None:
        stats["reason"] = "ALL_MISSING"
        return stats
    filled = [fill if value is None else value for value in values]
    if min(filled) == max(filled):
        stats.update(mean=filled[0], scale=0.0, reason="CONSTANT")
        return stats
    mean = _finite(math.fsum(filled) / len(filled))
    scale = _finite(math.sqrt(math.fsum((value - mean) ** 2 for value in filled) / len(filled)))
    if scale <= 0:
        raise ArithmeticError(f"Feature {feature} has no representable positive population standard deviation.")
    stats.update(mean=mean, scale=scale)
    return stats


def _standardize(vector, active, statistics):
    return tuple(_finite((vector[feature] - statistics[feature]["mean"]) / statistics[feature]["scale"])
                 for feature in active)


def _impute(vector, active, statistics):
    replacements = {feature: statistics[feature]["imputation_median"]
                    for feature in active if vector.get(feature) is None}
    return {feature: replacements.get(feature, vector.get(feature)) for feature in active}, replacements


def fit_features(training_profiles, training_means):
    """Fit feature transformations from distinct training instance profiles only."""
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
    return KnnModel(active, statistics, training, training_means, standardized)


def fit_r3(training_profiles, training_means):
    if len(training_profiles) < K or training_profiles.keys() != training_means.keys():
        raise ValueError(f"kNN requires at least {K} distinct aligned training instances.")
    means = {instance: {solver: Fraction(str(scores[solver])) for solver in R3_SOLVERS}
             for instance, scores in training_means.items()}
    return fit_features(training_profiles, means)


def _choice(solver_id=None, *, reason=None, **evidence):
    return {"solver_id": solver_id, "status": "SELECTED" if solver_id else "NOT_EVALUABLE",
            "reason": reason, "evidence": evidence}


def nearest(model, features):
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
    return {"status": "NEIGHBORS", "reason": None, "evidence": {
        "active_values": values, "imputed_features": replacements,
        "neighbors": [{"instance_id": instance, "distance_squared": distance} for distance, instance in closest],
    }}


def predict_r3(model, features):
    """R3 tie order, training means and evidence are reproduced exactly."""
    result = nearest(model, features)
    if result["status"] != "NEIGHBORS":
        return result
    evidence = result["evidence"]
    closest = [row["instance_id"] for row in evidence["neighbors"]]
    scores = {solver: sum((model.means[instance][solver] for instance in closest), Fraction()) / len(closest)
              for solver in R3_SOLVERS}
    best = min(scores.values())
    ties = [solver for solver in R3_SOLVERS if scores[solver] == best]
    return _choice(ties[0], **evidence, scores={key: float(value) for key, value in scores.items()},
                   scores_exact={key: str(value) for key, value in scores.items()}, solver_ties=ties)
