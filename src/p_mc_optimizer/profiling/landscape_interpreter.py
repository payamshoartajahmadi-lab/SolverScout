
from __future__ import annotations

from math import isfinite
from typing import Any


def interpret_landscape(features: dict[str, Any]) -> dict[str, Any]:
    """Convert landscape measurements into conservative structural indicators."""

    def number(name: str) -> float | None:
        value = features.get(name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return None
        try:
            numeric = float(value)
        except OverflowError:
            return None
        return numeric if isfinite(numeric) else None

    interaction = number("interaction_strength")
    linear_r2 = number("linear_model_r2")
    quadratic_r2 = number("quadratic_model_r2")
    quadratic_gain = number("quadratic_r2_gain")

    result: dict[str, Any] = {
        "schema_version": "1.0",
        "indicators": {},
        "evidence": {},
    }

    # Variable interaction
    if interaction is None:
        interaction_level = "unknown"
    elif interaction < 0.10:
        interaction_level = "low"
    elif interaction < 0.30:
        interaction_level = "moderate"
    else:
        interaction_level = "high"

    result["indicators"]["variable_interaction"] = interaction_level
    result["evidence"]["interaction_strength"] = interaction

    # Quality of quadratic approximation
    if quadratic_r2 is None:
        approximation = "unknown"
    elif quadratic_r2 >= 0.95:
        approximation = "strong"
    elif quadratic_r2 >= 0.75:
        approximation = "moderate"
    else:
        approximation = "weak"

    result["indicators"]["quadratic_approximation"] = approximation
    result["evidence"]["quadratic_model_r2"] = quadratic_r2

    # Improvement obtained by moving from linear to quadratic model
    if linear_r2 is None or quadratic_gain is None:
        nonlinearity = "unknown"
    elif quadratic_gain < 0.05:
        nonlinearity = "low"
    elif quadratic_gain < 0.25:
        nonlinearity = "moderate"
    else:
        nonlinearity = "high"

    result["indicators"]["nonlinearity"] = nonlinearity
    result["evidence"]["linear_model_r2"] = linear_r2
    result["evidence"]["quadratic_r2_gain"] = quadratic_gain

    return result
