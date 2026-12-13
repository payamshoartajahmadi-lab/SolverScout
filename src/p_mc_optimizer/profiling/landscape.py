"""Lightweight, deterministic landscape feature extraction.

This module analyzes existing objective samples only. It never evaluates
the objective function and does not introduce additional function evaluations.
"""

from __future__ import annotations

from itertools import combinations

import numpy as np


SCHEMA_VERSION = "ela.v1"


def _r2(y: np.ndarray, prediction: np.ndarray) -> float | None:
    with np.errstate(over="ignore", invalid="ignore"):
        residual = float(np.sum((y - prediction) ** 2))
    total = float(np.sum((y - np.mean(y)) ** 2))
    if not np.isfinite(residual) or total <= np.finfo(float).eps:
        return None
    return float(np.clip(1.0 - residual / total, 0.0, 1.0))


def _fit_r2(matrix: np.ndarray, y: np.ndarray) -> tuple[float | None, np.ndarray | None, str]:
    try:
        coefficients, _, rank, _ = np.linalg.lstsq(matrix, y, rcond=None)
    except np.linalg.LinAlgError:
        return None, None, "fit_error"
    if rank != matrix.shape[1]:
        return None, None, "rank_deficient"
    with np.errstate(over="ignore", invalid="ignore"):
        prediction = matrix @ coefficients
    if not (np.all(np.isfinite(coefficients)) and np.all(np.isfinite(prediction))):
        return None, None, "fit_error"
    r2 = _r2(y, prediction)
    if r2 is None:
        return None, None, "fit_error"
    return r2, coefficients, "available"


def extract_landscape_features(
    samples: list[list[float]] | np.ndarray,
    scores: list[float] | np.ndarray,
    lower: list[float] | np.ndarray,
    upper: list[float] | np.ndarray,
) -> dict:
    """Extract ELA v1 features from already evaluated points.

    `scores` must use a consistent optimization direction. For example,
    maximization objectives should be negated before calling this function
    if the caller wants all scores interpreted as minimization scores.

    Unavailable features are returned as None, never as fabricated zeros.
    """
    try:
        x, y, lo, hi = (np.asarray(value, dtype=float) for value in (samples, scores, lower, upper))
    except (TypeError, ValueError, OverflowError):
        x, y, lo, hi = (np.empty(0) for _ in range(4))

    result = {
        "schema_version": SCHEMA_VERSION,
        "sample_count": int(y.size),
        "dimension": int(lo.size),
        "valid": False,
        "objective_skewness": None,
        "objective_excess_kurtosis": None,
        "objective_coefficient_of_variation": None,
        "linear_model_r2": None,
        "quadratic_model_r2": None,
        "quadratic_r2_gain": None,
        "objective_correlation_mean": None,
        "objective_correlation_max": None,
        "variable_correlation_mean": None,
        "variable_correlation_max": None,
        "interaction_strength": None,
        "feature_status": {},
    }

    if (
        x.ndim != 2
        or y.ndim != 1
        or lo.ndim != 1
        or hi.ndim != 1
        or x.shape[0] != y.size
        or x.shape[1] != lo.size
        or lo.size == 0
        or hi.size != lo.size
        or y.size < 3
        or not np.all(np.isfinite(x))
        or not np.all(np.isfinite(y))
        or not np.all(np.isfinite(lo))
        or not np.all(np.isfinite(hi))
        or np.any(hi <= lo)
        or np.any(x < lo)
        or np.any(x > hi)
    ):
        result["feature_status"]["input"] = "invalid"
        return result

    with np.errstate(over="ignore", invalid="ignore"):
        width = hi - lo
    if not np.all(np.isfinite(width)):
        result["feature_status"]["input"] = "nonfinite_width"
        return result
    # Form the bounded fraction before multiplication, even for wide finite domains.
    z = 2.0 * ((x - lo) / width) - 1.0
    result["valid"] = True
    n, _ = x.shape

    # Scale objective values before statistical calculations to avoid overflow.
    objective_scale = float(np.max(np.abs(y)))
    if objective_scale == 0.0:
        objective_scale = 1.0

    scaled_y = y / objective_scale
    y_mean = float(np.mean(scaled_y))
    y_std = float(np.std(scaled_y))
    centered = scaled_y - y_mean

    if y_std > np.finfo(float).eps:
        standardized_y = centered / y_std
        result["objective_coefficient_of_variation"] = (
            float(y_std / abs(y_mean)) if abs(y_mean) > np.finfo(float).eps else None
        )

        m3 = float(np.mean(standardized_y ** 3))
        m4 = float(np.mean(standardized_y ** 4))
        result["objective_skewness"] = m3
        result["objective_excess_kurtosis"] = m4 - 3.0
        result["feature_status"]["objective_distribution"] = "available"
    else:
        standardized_y = None
        result["feature_status"]["objective_distribution"] = "constant_objective"

    # Remove dimensions that did not vary in the observed sample.
    spread = np.ptp(z, axis=0)
    active = spread > 1e-12
    za = z[:, active]
    active_d = za.shape[1]
    if active_d < x.shape[1]:
        result["feature_status"]["variable_spread"] = (
            "constant_columns_removed" if active_d else "constant_variables"
        )

    # Linear regression.
    linear_r2 = None
    if standardized_y is None:
        linear_status = "constant_objective"
    elif not active_d:
        linear_status = "constant_variables"
    elif n >= active_d + 2:
        linear_design = np.column_stack((np.ones(n), za))
        linear_r2, _, linear_status = _fit_r2(linear_design, standardized_y)
    else:
        linear_status = "insufficient_samples"
    result["linear_model_r2"] = linear_r2
    result["feature_status"]["linear_model"] = linear_status

    # Full second-order polynomial regression, including pairwise interactions.
    quadratic_r2 = None
    interaction_strength = None
    quadratic_terms = active_d + (active_d * (active_d + 1)) // 2
    required_samples = quadratic_terms + 5

    if standardized_y is None:
        quadratic_status = "constant_objective"
    elif not active_d:
        quadratic_status = "constant_variables"
    elif n >= required_samples:
        columns = [np.ones(n)]
        columns.extend(za[:, j] for j in range(active_d))
        columns.extend(za[:, j] ** 2 for j in range(active_d))

        cross_columns = [
            za[:, i] * za[:, j]
            for i, j in combinations(range(active_d), 2)
        ]
        columns.extend(cross_columns)
        design = np.column_stack(columns)

        quadratic_r2, coefficients, quadratic_status = _fit_r2(design, standardized_y)
        if coefficients is not None:
            cross_coefficients = coefficients[1 + 2 * active_d:]
            denominator = float(np.linalg.norm(coefficients[1:]))
            if cross_coefficients.size and np.isfinite(denominator) and denominator > 1e-12:
                interaction_strength = float(np.linalg.norm(cross_coefficients) / denominator)
    else:
        quadratic_status = "insufficient_samples"

    result["quadratic_model_r2"] = quadratic_r2
    result["interaction_strength"] = interaction_strength
    result["feature_status"]["quadratic_model"] = quadratic_status
    if linear_r2 is not None and quadratic_r2 is not None:
        result["quadratic_r2_gain"] = max(0.0, quadratic_r2 - linear_r2)

    # Absolute Pearson correlations between each active variable and objective.
    if n >= 3 and active_d > 0 and y_std > 1e-12:
        correlations = []
        for j in range(active_d):
            column = za[:, j]
            if np.std(column) > 1e-12:
                value = float(np.corrcoef(column, scaled_y)[0, 1])
                if np.isfinite(value):
                    correlations.append(abs(value))
        if correlations:
            result["objective_correlation_mean"] = float(np.mean(correlations))
            result["objective_correlation_max"] = float(np.max(correlations))
            result["feature_status"]["objective_correlations"] = "available"
        else:
            result["feature_status"]["objective_correlations"] = "constant_or_invalid"
    else:
        result["feature_status"]["objective_correlations"] = "insufficient_variation"

    # Correlation among sampled input dimensions.
    if n >= 3 and active_d >= 2:
        corr = np.corrcoef(za, rowvar=False)
        upper_indices = np.triu_indices(active_d, k=1)
        pair_values = np.abs(corr[upper_indices])
        pair_values = pair_values[np.isfinite(pair_values)]
        if pair_values.size:
            result["variable_correlation_mean"] = float(np.mean(pair_values))
            result["variable_correlation_max"] = float(np.max(pair_values))
            result["feature_status"]["variable_correlations"] = "available"
        else:
            result["feature_status"]["variable_correlations"] = "invalid"
    else:
        result["feature_status"]["variable_correlations"] = "insufficient_dimensions"

    return result
