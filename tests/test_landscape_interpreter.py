
from p_mc_optimizer.profiling.landscape_interpreter import interpret_landscape


def test_strong_interaction_and_quadratic_structure():
    features = {
        "interaction_strength": 0.45,
        "linear_model_r2": 0.40,
        "quadratic_model_r2": 0.98,
        "quadratic_r2_gain": 0.58,
    }

    result = interpret_landscape(features)

    assert result["indicators"]["variable_interaction"] == "high"
    assert result["indicators"]["quadratic_approximation"] == "strong"
    assert result["indicators"]["nonlinearity"] == "high"


def test_low_interaction_and_low_nonlinearity():
    features = {
        "interaction_strength": 0.02,
        "linear_model_r2": 0.96,
        "quadratic_model_r2": 0.98,
        "quadratic_r2_gain": 0.02,
    }

    result = interpret_landscape(features)

    assert result["indicators"]["variable_interaction"] == "low"
    assert result["indicators"]["quadratic_approximation"] == "strong"
    assert result["indicators"]["nonlinearity"] == "low"


def test_missing_features_are_reported_as_unknown():
    result = interpret_landscape({})

    assert result["indicators"]["variable_interaction"] == "unknown"
    assert result["indicators"]["quadratic_approximation"] == "unknown"
    assert result["indicators"]["nonlinearity"] == "unknown"


def test_boolean_values_are_not_accepted_as_numeric_features():
    features = {
        "interaction_strength": True,
        "linear_model_r2": False,
        "quadratic_model_r2": True,
        "quadratic_r2_gain": False,
    }

    result = interpret_landscape(features)

    assert result["indicators"]["variable_interaction"] == "unknown"
    assert result["indicators"]["quadratic_approximation"] == "unknown"
    assert result["indicators"]["nonlinearity"] == "unknown"
