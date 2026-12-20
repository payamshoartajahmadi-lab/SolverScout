"""Trusted SciPy adapters for AgentProblem revision snapshots."""

from __future__ import annotations

from importlib.metadata import version
from time import monotonic
from typing import Annotated

from pydantic import Field, ValidationError

from p_mc_optimizer.domain.base import ContractModel

from .expressions import NumericError, difference
from .models import MAX_VARIABLES, AgentProblem, Real


LP = "scipy.linprog.highs"
MILP = "scipy.milp.highs"
SLSQP = "scipy.minimize.slsqp"


class LPParameters(ContractModel):
    presolve: bool = True


class MILPParameters(LPParameters):
    mip_rel_gap: Annotated[Real, Field(ge=0)] | None = None


class SLSQPParameters(ContractModel):
    maxiter: Annotated[int, Field(ge=1, le=100_000)] = 100
    ftol: Annotated[Real, Field(gt=0)] = 1e-6
    x0: Annotated[list[Real], Field(max_length=MAX_VARIABLES)] | None = None


PARAMETERS = {LP: LPParameters, MILP: MILPParameters, SLSQP: SLSQPParameters}


class EvaluationLimit(Exception):
    """The next objective evaluation would exceed the hard FE limit."""


def smoothness_failures(problem: AgentProblem) -> list[str]:
    bounds = {variable.name: (variable.lower, variable.upper) for variable in problem.variables}
    expressions = list(problem.objective_expressions)
    expressions.extend(expression for pair in problem.constraint_expressions for expression in pair)
    return [expression.name for expression in expressions if not expression.smooth(bounds)]


def compatibility(problem: AgentProblem, solver: str, *, check_affine: bool = True) -> str | None:
    if not problem.deterministic or len(problem.objectives) != 1:
        return "UNSUPPORTED_PROBLEM_CAPABILITY"
    if solver != MILP and any(variable.type != "real" for variable in problem.variables):
        return "UNSUPPORTED_PROBLEM_CAPABILITY"
    if solver in (LP, MILP) and check_affine:
        try:
            _compile_linear(problem)
        except NumericError as error:
            return error.code
    if solver == SLSQP and smoothness_failures(problem):
        return "SMOOTHNESS_NOT_ESTABLISHED"
    return None


def _compile_linear(problem):
    objective = problem.objective_expressions[0].affine()
    constraints = []
    for constraint, (lhs, rhs) in zip(problem.constraints, problem.constraint_expressions, strict=True):
        try:
            form = difference(lhs.affine(), rhs.affine())
        except ArithmeticError:
            raise NumericError("EXPRESSION_DOMAIN_ERROR", "ضریب قید خطی متناهی نیست.", expression=constraint.name) from None
        constraints.append((constraint.relation, form))
    return objective, constraints


def _highs(problem, solver: str, params, deadline: float):
    import numpy as np
    from scipy.optimize import Bounds, LinearConstraint, linprog, milp
    from scipy.sparse import coo_array

    (offset, coefficients), constraints = _compile_linear(problem)
    names = {variable.name: i for i, variable in enumerate(problem.variables)}
    size = len(names)
    sign = 1 if problem.objectives[0].sense == "minimize" else -1
    cost = np.array([sign * coefficients.get(name, 0.0) for name in names])
    bounds = [(variable.lower, variable.upper) for variable in problem.variables]

    def rows(entries, *, normalize_upper_bounds=False):
        indices, variables, values, targets = [], [], [], []
        for index, (relation, (constant, terms)) in enumerate(entries):
            sign = -1 if normalize_upper_bounds and relation == "ge" else 1
            targets.append(-sign * constant)
            for name, value in terms.items():
                indices.append(index)
                variables.append(names[name])
                values.append(sign * value)
        matrix = coo_array(
            (values, (np.asarray(indices, dtype=np.int32), np.asarray(variables, dtype=np.int32))),
            shape=(len(entries), size),
        ).tocsc()
        return matrix, targets

    options = {"presolve": params.presolve, "time_limit": max(1e-6, deadline - monotonic())}
    if solver == LP:
        equal = [row for row in constraints if row[0] == "eq"]
        inequalities = [row for row in constraints if row[0] != "eq"]
        a_eq, b_eq = rows(equal) if equal else (None, None)
        a_ub, b_ub = rows(inequalities, normalize_upper_bounds=True) if inequalities else (None, None)
        result = linprog(cost, A_ub=a_ub, b_ub=b_ub, A_eq=a_eq, b_eq=b_eq, bounds=bounds,
                         method="highs", options=options)
    else:
        lb = [-np.inf if lo is None else lo for lo, _ in bounds]
        ub = [np.inf if hi is None else hi for _, hi in bounds]
        linear = None
        if constraints:
            matrix, targets = rows(constraints)
            left = [-np.inf if relation == "le" else target
                    for (relation, _), target in zip(constraints, targets, strict=True)]
            right = [np.inf if relation == "ge" else target
                     for (relation, _), target in zip(constraints, targets, strict=True)]
            linear = LinearConstraint(matrix, left, right)
        if params.mip_rel_gap is not None:
            options["mip_rel_gap"] = params.mip_rel_gap
        result = milp(cost, integrality=[int(variable.type != "real") for variable in problem.variables],
                      bounds=Bounds(lb, ub), constraints=linear, options=options)

    backend_status = {0: "optimal", 1: "limit_reached", 2: "infeasible", 3: "unbounded"}.get(result.status, "solver_error")
    # linprog can expose default MIP fields even for a continuous model.
    original_bound = result.get("mip_dual_bound") if solver == MILP else None
    if original_bound is not None:
        original_bound = sign * original_bound + offset
    return _result(problem, solver, params, result, backend_status, "solver_stop",
                   optimality_status="solver_reported_optimal" if result.status == 0 else "unknown",
                   bound=original_bound)


def _initial_point(problem):
    point = []
    for variable in problem.variables:
        lo, hi = variable.lower, variable.upper
        if lo is not None and hi is not None:
            value = lo / 2 + hi / 2
        elif lo is not None:
            value = max(lo, 0.0)
        elif hi is not None:
            value = min(hi, 0.0)
        else:
            value = 0.0
        point.append(value)
    return point


def _slsqp(problem, params, telemetry):
    import numpy as np
    from scipy.optimize import OptimizeResult, minimize

    names = [variable.name for variable in problem.variables]
    expression = problem.objective_expressions[0]
    sign = 1 if problem.objectives[0].sense == "minimize" else -1
    bounds = [(variable.lower, variable.upper) for variable in problem.variables]
    x0 = _initial_point(problem) if params.x0 is None else params.x0
    if len(x0) != len(names) or any(
        (lo is not None and val < lo) or (hi is not None and val > hi)
        for val, (lo, hi) in zip(x0, bounds, strict=True)
    ):
        raise NumericError("INVALID_SOLVER_PARAMETERS", "نقطهٔ اولیه با بعد یا کران مدل سازگار نیست.")
    best_value = None
    best_x = None

    def point(vector):
        return {name: float(value) for name, value in zip(names, vector, strict=True)}

    def objective(vector):
        nonlocal best_value, best_x
        telemetry.begin_objective()
        raw = expression.evaluate(point(vector))
        value = sign * raw
        if best_value is None or value < best_value:
            best_value, best_x = value, np.asarray(vector).copy()
        return value

    constraints = {"eq": [], "ineq": []}
    for constraint, expr_pair in zip(problem.constraints, problem.constraint_expressions, strict=True):
        lhs, rhs = expr_pair
        if constraint.relation == "le":
            lhs, rhs = rhs, lhs
        constraints["eq" if constraint.relation == "eq" else "ineq"].append((lhs, rhs))

    def constraint_vector(pairs):
        def values(vector):
            values_by_name = point(vector)
            return [lhs.evaluate(values_by_name) - rhs.evaluate(values_by_name) for lhs, rhs in pairs]
        return values

    try:
        result = minimize(
            objective, x0, method="SLSQP", bounds=bounds,
            constraints=[{"type": kind, "fun": constraint_vector(pairs)} for kind, pairs in constraints.items() if pairs],
            options={"maxiter": params.maxiter, "ftol": params.ftol},
        )
        backend_status = "converged" if result.success else "limit_reached" if result.get("status") == 9 else "solver_stopped"
        reason = "solver_stop"
    except EvaluationLimit:
        result = OptimizeResult(x=best_x, success=False, status=None, message="Objective evaluation limit reached")
        backend_status, reason = "limit_reached", "evaluation_budget"
    data = _result(problem, SLSQP, params, result, backend_status, reason, optimality_status="not_proven")
    data["x0"] = x0
    data["objective_evaluations"] = telemetry.count
    return data


def _finite_metric(value):
    import math
    if value is None:
        return None
    value = float(value)
    return value if math.isfinite(value) else None


def _result(problem, solver, params, result, backend_status, termination_reason, *, optimality_status, bound=None):
    candidates = []
    if result.get("x") is not None:
        values = {variable.name: float(value)
                  for variable, value in zip(problem.variables, result.x, strict=True)}
        if all(_finite_metric(value) is not None for value in values.values()):
            if solver in (LP, MILP):
                reported = problem.objective_expressions[0].evaluate(values)
            else:
                raw = _finite_metric(result.get("fun"))
                reported = raw if raw is None or problem.objectives[0].sense == "minimize" else -raw
            candidates.append({"values": values, "reported_objective_values": [reported] if reported is not None else None})
    return {
        "solver_id": solver, "solver_version": version("scipy"), "parameters": params.model_dump(),
        "backend_status": backend_status, "backend_code": result.get("status"),
        "backend_message": str(result.get("message", ""))[:1000],
        "termination_reason": termination_reason, "candidates": candidates,
        "optimality_status": optimality_status,
        "mip_gap": _finite_metric(result.get("mip_gap")) if solver == MILP else None,
        "objective_bound": _finite_metric(bound), "iterations": result.get("nit"),
        "nodes": result.get("mip_node_count") if solver == MILP else None,
        "solver_tolerances": {"ftol": params.ftol} if solver == SLSQP else {
            "mip_rel_gap": params.mip_rel_gap if params.mip_rel_gap is not None else 0.0001
        } if solver == MILP else {"dual_feasibility_tolerance": 1e-7, "primal_feasibility_tolerance": 1e-7},
    }


def solve(problem, args, deadline, telemetry):
    solver = args.get("solver_id")
    if solver not in PARAMETERS:
        raise NumericError("SOLVER_NOT_REGISTERED", "روش در رجیستری ثبت نشده است.")
    reason = compatibility(problem, solver, check_affine=False)
    if reason:
        message = ("همواری هدف و همهٔ قیود روی دامنهٔ مدل احراز نشده است."
                   if reason == "SMOOTHNESS_NOT_ESTABLISHED"
                   else "نوع متغیر، شمار هدف یا قطعیت با این روش سازگار نیست.")
        raise NumericError(reason, message)
    try:
        params = PARAMETERS[solver].model_validate(args.get("parameters", {}))
    except ValidationError as error:
        raise NumericError("INVALID_SOLVER_PARAMETERS", "پارامترهای روش با قرارداد سازگار نیستند.",
                           fields=[list(item["loc"]) for item in error.errors(include_input=False)]) from None
    if solver in (LP, MILP):
        if args.get("evaluation_limit") is not None:
            raise NumericError("BUDGET_POLICY_INCOMPATIBLE", "این روش شمارش کامل ارزیابی تابع ندارد.")
        data = _highs(problem, solver, params, deadline)
    else:
        data = _slsqp(problem, params, telemetry)
    data["seed"] = args.get("seed")
    return data
