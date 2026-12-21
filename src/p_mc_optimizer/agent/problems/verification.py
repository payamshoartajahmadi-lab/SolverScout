"""Re-evaluate candidate values against the immutable mathematical model."""

from __future__ import annotations

import math
from collections.abc import Callable

from .expressions import MAX_SAFE_INTEGER, NumericError, number
from .models import AgentProblem


def _finite_or_none(value: float):
    return value if math.isfinite(value) else None


def _comparison(left: float, right: float, relation: str, atol: float, rtol: float) -> dict:
    residual = left - right
    violation = abs(residual) if relation == "eq" else max(0.0, residual if relation == "le" else -residual)
    scale = max(abs(left), abs(right))
    threshold = atol + rtol * scale
    if math.isfinite(violation) and math.isfinite(threshold):
        passed = violation <= threshold
    else:
        normalized = left / scale - right / scale
        normalized = abs(normalized) if relation == "eq" else max(0.0, normalized if relation == "le" else -normalized)
        passed = normalized <= atol / scale + rtol
    return {"lhs": left, "rhs": right, "relation": relation, "passed": passed,
            "violation": _finite_or_none(violation), "threshold": _finite_or_none(threshold)}


def _point(problem, values):
    expected = {variable.name for variable in problem.variables}
    if not isinstance(values, dict):
        raise NumericError("INVALID_CANDIDATE_VALUES", "مقادیر متغیرها باید یک نگاشت باشند.")
    if values.keys() != expected:
        raise NumericError(
            "CANDIDATE_SYMBOL_MISMATCH", "نام متغیرهای جواب با مدل برابر نیست.",
            missing=sorted(expected - values.keys()), extra=sorted(values.keys() - expected),
        )
    return {variable.name: number(values[variable.name]) for variable in problem.variables}


def _error_payload(error):
    return {"code": error.code, "message_fa": str(error), "details": error.details}


def _verify_candidate(problem: AgentProblem, candidate: dict, begin_objective: Callable[[], None]) -> dict:
    try:
        if not isinstance(candidate, dict):
            raise NumericError("INVALID_CANDIDATE_VALUES", "ساختار جواب قابل بررسی نیست.")
        point = _point(problem, candidate.get("values"))
    except NumericError as error:
        return {"status": "invalid_candidate", "objective_values": [], "errors": [_error_payload(error)]}

    tolerances = problem.tolerances
    constraint_policy = (tolerances.constraint_atol, tolerances.constraint_rtol)
    objective_policy = (tolerances.objective_atol, tolerances.objective_rtol)
    domains, objectives, constraints, errors = [], [], [], []
    for variable in problem.variables:
        value = point[variable.name]
        for bound, relation in ((variable.lower, "ge"), (variable.upper, "le")):
            if bound is not None:
                domains.append({"variable": variable.name, "kind": "bound",
                                **_comparison(value, bound, relation, *constraint_policy)})
        if variable.type != "real":
            nearest = round(value)
            passed = (abs(value) <= MAX_SAFE_INTEGER and abs(value - nearest) <= tolerances.integrality_atol
                      and (variable.type != "binary" or nearest in {0, 1}))
            domains.append({"variable": variable.name, "kind": "integrality", "value": value,
                            "nearest_integer": nearest if abs(value) <= MAX_SAFE_INTEGER else None,
                            "threshold": tolerances.integrality_atol, "passed": passed,
                            "violation": abs(value - nearest)})

    reported = candidate.get("reported_objective_values")
    if reported is not None and (not isinstance(reported, list) or len(reported) != len(problem.objectives)):
        errors.append({"code": "REPORTED_OBJECTIVE_ARITY", "message_fa": "شمار هدف‌های اعلام‌شده با مدل برابر نیست."})
        reported = None
    objective_values = []
    for index, expression in enumerate(problem.objective_expressions):
        actual = None
        try:
            begin_objective()
            actual = expression.evaluate(point)
            if reported is None:
                comparison = {"passed": True}
            else:
                claimed = number(reported[index])
                comparison = _comparison(claimed, actual, "eq", *objective_policy)
                if not comparison["passed"]:
                    errors.append({"code": "OBJECTIVE_VALUE_MISMATCH", "objective": expression.name,
                                   "message_fa": "مقدار هدف اعلام‌شده با ارزیابی مستقل برابر نیست."})
            objectives.append({"name": expression.name, "value": actual, **comparison})
        except NumericError as error:
            errors.append(_error_payload(error))
            objectives.append({"name": expression.name, "value": actual, "passed": False})
        objective_values.append(actual)

    for constraint, (left, right) in zip(problem.constraints, problem.constraint_expressions, strict=True):
        try:
            details = _comparison(left.evaluate(point), right.evaluate(point), constraint.relation, *constraint_policy)
        except NumericError as error:
            details = {"passed": False, "violation": None, "error": _error_payload(error)}
        constraints.append({"name": constraint.name, **details})

    failed_constraints = sum(not row["passed"] for row in constraints)
    violations = [row["violation"] for row in constraints]
    valid = not errors and not failed_constraints and all(domain["passed"] for domain in domains)
    return {
        "status": "verified_feasible" if valid else "invalid_candidate",
        "values": point,
        "objective_values": objective_values,
        "objectives": objectives,
        "domains": domains,
        "constraints": constraints,
        "failed_constraint_count": failed_constraints,
        "max_constraint_violation": max(violations, default=0.0) if None not in violations else None,
        "errors": errors,
    }


def verify(problem: AgentProblem, args: dict, begin_objective: Callable[[], None]) -> dict:
    if not problem.deterministic:
        return {"verification_status": "verification_unavailable", "code": "STOCHASTIC_VERIFICATION_UNSUPPORTED",
                "candidates": [], "preferred_index": None, "nondominated_indices": []}

    candidates = args.get("candidates", [])
    if not candidates:
        backend_status = args.get("backend_status")
        if args.get("trusted") is True:
            status = {
                "infeasible": "solver_reported_infeasible",
                "unbounded": "solver_reported_unbounded",
            }.get(backend_status, "no_feasible_found")
        else:
            status = "verification_unavailable"
        return {"verification_status": status, "backend_status": backend_status,
                "candidates": [], "preferred_index": None, "nondominated_indices": []}

    checks = [_verify_candidate(problem, candidate, begin_objective) for candidate in candidates]
    feasible = [index for index, check in enumerate(checks) if check["status"] == "verified_feasible"]
    preferred = None
    nondominated = []
    if feasible:
        sense = [1 if obj.sense == "minimize" else -1 for obj in problem.objectives]
        scores = {index: tuple(sign * val for sign, val in zip(sense, checks[index]["objective_values"], strict=True))
                  for index in feasible}
        if len(sense) == 1:
            preferred = min(feasible, key=scores.__getitem__)
        else:
            def dominates(first, second):
                return first != second and all(a <= b for a, b in zip(first, second, strict=True))

            nondominated = [
                index for index, score in scores.items()
                if not any(dominates(other, score) for other in scores.values())
            ]
    return {"verification_status": "verified_feasible" if feasible else "invalid_candidate",
            "candidates": checks, "preferred_index": preferred, "nondominated_indices": nondominated,
            "dominance_scope": "submitted_candidates" if len(problem.objectives) > 1 else None}
