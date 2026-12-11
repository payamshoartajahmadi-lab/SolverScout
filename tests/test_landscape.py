import numpy as np
import pytest

from p_mc_optimizer.profiling.landscape import extract_landscape_features


def test_sphere_is_well_approximated_by_quadratic_model():
    rng = np.random.default_rng(42)
    x = rng.uniform(-1, 1, size=(500, 3))
    y = np.sum(x**2, axis=1)

    result = extract_landscape_features(
        x, y, lower=[-1] * 3, upper=[1] * 3
    )

    assert result["valid"]
    assert result["schema_version"] == "ela.v1"
    assert result["quadratic_model_r2"] is not None
    assert result["quadratic_model_r2"] > 0.99


def test_interaction_function_is_detected_by_quadratic_model():
    rng = np.random.default_rng(43)
    x = rng.uniform(-1, 1, size=(500, 2))
    y = x[:, 0] * x[:, 1]

    result = extract_landscape_features(
        x, y, lower=[-1, -1], upper=[1, 1]
    )

    assert result["valid"]
    assert result["quadratic_model_r2"] > 0.99
    assert result["interaction_strength"] is not None
    assert result["interaction_strength"] > 0.9


def test_constant_objective_does_not_create_fake_statistics():
    rng = np.random.default_rng(44)
    x = rng.uniform(-1, 1, size=(100, 2))
    y = np.full(100, 5.0)

    result = extract_landscape_features(
        x, y, lower=[-1, -1], upper=[1, 1]
    )

    assert result["valid"]
    assert result["objective_skewness"] is None
    assert result["objective_excess_kurtosis"] is None
    assert result["objective_correlation_mean"] is None


def test_invalid_input_is_rejected():
    x = np.array([[0.0, 0.0], [0.5, 0.5]])
    y = np.array([1.0, 2.0])

    result = extract_landscape_features(
        x, y, lower=[-1, -1], upper=[1, 1]
    )

    assert not result["valid"]
    assert result["feature_status"]["input"] == "invalid"

def test_landscape_features_are_invariant_to_large_objective_scaling():
    rng = np.random.default_rng(42)
    x = rng.uniform(-1.0, 1.0, size=(200, 3))

    y = (
        1.0
        + x[:, 0] ** 2
        + 2.0 * x[:, 1] ** 2
        + 0.5 * x[:, 0] * x[:, 2]
    )

    lower = [-1.0, -1.0, -1.0]
    upper = [1.0, 1.0, 1.0]

    original = extract_landscape_features(x, y, lower, upper)
    scaled = extract_landscape_features(x, y * 1e200, lower, upper)

    keys = [
        "objective_coefficient_of_variation",
        "objective_skewness",
        "objective_excess_kurtosis",
        "linear_model_r2",
        "quadratic_model_r2",
        "quadratic_r2_gain",
        "interaction_strength",
    ]

    for key in keys:
        assert original[key] == pytest.approx(
            scaled[key], rel=1e-8, abs=1e-10
        )