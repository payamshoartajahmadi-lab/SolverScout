"""Registered, data-bound models for the limited P5 file routes.

No generated Python is executed here. The numerical worker calls these
adapters with a file reference authenticated by the application.
"""

from __future__ import annotations

import csv
from collections import defaultdict
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
import math
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from typing import Annotated, Literal

from jsonschema import Draft202012Validator
from pydantic import Field, ValidationError, field_validator

from p_mc_optimizer.agent.data import MAX_UPLOAD
from p_mc_optimizer.domain.base import ContractModel

from . import checkers
from .executable import ExecutableValidationError, validate_solution
from .expressions import MAX_SAFE_INTEGER, NumericError, number
from .models import AgentProblem, MAX_CONSTRAINTS, MAX_VARIABLES
from .verification import _comparison


ASSIGNMENT_SCHEMA = "agent.assignment_problem/1"
ROUTING_SOLVER = "ortools.routing.tsp_cycle"
SCHEDULING_SOLVER = "ortools.cp_sat.job_shop"
ORTOOLS_VERSION = "9.10.4067"
CHECKER_IDS = {ROUTING_SOLVER: checkers.ROUTING, SCHEDULING_SOLVER: checkers.SCHEDULING}
Name = Annotated[str, Field(min_length=1, max_length=200)]


class AssignmentTemplate(ContractModel):
    schema_version: Literal[ASSIGNMENT_SCHEMA]
    title: Name
    artifact_ref: Annotated[str, Field(min_length=1, max_length=160)]
    row_id_column: Name
    row_entity: Name
    column_entity: Name
    cost_unit: Name
    sense: Literal["minimize"]
    one_to_one: Literal[True]
    additional_constraints: list[Name] = Field(default_factory=list, max_length=100)

    @field_validator("title", "row_id_column", "row_entity", "column_entity", "cost_unit")
    @classmethod
    def nonblank(cls, value):
        if not value.strip() or value != value.strip():
            raise ValueError("An explicit, nonblank label is required")
        return value

    @field_validator("one_to_one", mode="before")
    @classmethod
    def exact_true(cls, value):
        if value is not True:
            raise ValueError("The one-to-one condition must be explicitly true")
        return value


class RoutingParameters(ContractModel):
    first_solution_strategy: Literal["PATH_CHEAPEST_ARC"] = "PATH_CHEAPEST_ARC"
    local_search_metaheuristic: Literal["GREEDY_DESCENT"] = "GREEDY_DESCENT"


class SchedulingParameters(ContractModel):
    num_search_workers: Annotated[int, Field(ge=1, le=1)] = 1


PARAMETERS = {ROUTING_SOLVER: RoutingParameters, SCHEDULING_SOLVER: SchedulingParameters}
_CHECK_INSTALLED = object()


def dependency_reason(installed_version=_CHECK_INSTALLED):
    if installed_version is _CHECK_INSTALLED:
        try:
            installed_version = version("ortools")
        except PackageNotFoundError:
            installed_version = None
    if installed_version is None:
        return "DEPENDENCY_UNAVAILABLE"
    if installed_version != ORTOOLS_VERSION:
        return "DEPENDENCY_VERSION_UNSUPPORTED"
    return None


def _assignment_error(code, expected):
    return NumericError(code, "داده یا صورت‌بندی تخصیص با قرارداد یک‌به‌یک سازگار نیست.",
                        field_path="problem.assignment", expected=expected)


def _assignment_rows(path, id_column):
    """Strict complete square matrix. Preserve row and column identifiers."""
    expected = "CSV square cost matrix with unique row/column IDs and all finite numeric costs"
    try:
        if Path(path).stat().st_size > MAX_UPLOAD:
            raise _assignment_error("ASSIGNMENT_SIZE_LIMIT", MAX_UPLOAD)
        with Path(path).open(encoding="utf-8-sig", newline="") as stream:
            rows = csv.reader(stream, strict=True)
            header = next(rows, [])
            if len(header) < 2 or header[0] != id_column or len(set(header)) != len(header):
                raise _assignment_error("ASSIGNMENT_HEADER_INVALID", expected)
            if any(not label.strip() or label != label.strip() or len(label) > 200 for label in header):
                raise _assignment_error("ASSIGNMENT_HEADER_INVALID", expected)
            columns = header[1:]
            size = len(columns)
            if size * size > MAX_VARIABLES or size * 2 > MAX_CONSTRAINTS:
                raise _assignment_error("ASSIGNMENT_SIZE_LIMIT", {"variables": MAX_VARIABLES, "constraints": MAX_CONSTRAINTS})
            identifiers, costs = [], []
            for row in rows:
                if len(row) != size + 1 or len(identifiers) == size:
                    raise _assignment_error("ASSIGNMENT_MATRIX_INCOMPLETE", expected)
                label = row[0]
                if not label.strip() or label != label.strip() or len(label) > 200 or label in identifiers:
                    raise _assignment_error("ASSIGNMENT_ROW_ID_INVALID", expected)
                identifiers.append(label)
                try:
                    entries = [Decimal(value) for value in row[1:]]
                    if any(not entry.is_finite() or (entry == entry.to_integral_value() and abs(entry) > MAX_SAFE_INTEGER)
                           for entry in entries):
                        raise ValueError
                    values = [number(float(entry)) for entry in entries]
                    if any(value == 0 and entry != 0 for value, entry in zip(values, entries, strict=True)):
                        raise ValueError
                    costs.append(values)
                except (InvalidOperation, ValueError, OverflowError):
                    raise _assignment_error("ASSIGNMENT_COST_INVALID", expected) from None
            if len(identifiers) != size:
                raise _assignment_error("ASSIGNMENT_MATRIX_INCOMPLETE", expected)
            if not math.isfinite(max(abs(value) for row in costs for value in row) * size):
                raise _assignment_error("ASSIGNMENT_COST_INVALID", "finite total assignment cost")
            return identifiers, columns, costs
    except NumericError:
        raise
    except (OSError, UnicodeError, csv.Error):
        raise _assignment_error("ASSIGNMENT_DATA_INVALID", expected) from None


def _sum_expression(terms):
    # Keep the generated expression depth logarithmic in the number of terms.
    while len(terms) > 1:
        terms = [f"({terms[index]}+{terms[index + 1]})" if index + 1 < len(terms) else terms[index]
                 for index in range(0, len(terms), 2)]
    return terms[0]


def build_assignment_problem(path, artifact_ref, specification):
    """Return the standard expression MILP and its immutable source binding."""
    template = AssignmentTemplate.model_validate(specification)
    if template.additional_constraints:
        raise _assignment_error("ASSIGNMENT_EXTRA_CONSTRAINTS_UNSUPPORTED", "standard one-to-one constraints only")
    # Parse a copy of the exact bytes that are hashed; the source may never be changed by this helper.
    try:
        if Path(path).stat().st_size > MAX_UPLOAD:
            raise _assignment_error("ASSIGNMENT_SIZE_LIMIT", MAX_UPLOAD)
        content = Path(path).read_bytes()
    except OSError:
        raise _assignment_error("ASSIGNMENT_DATA_INVALID", "readable frozen CSV") from None
    if len(content) > MAX_UPLOAD:
        raise _assignment_error("ASSIGNMENT_SIZE_LIMIT", MAX_UPLOAD)
    with TemporaryDirectory(prefix="solverscout-assignment-") as temporary:
        snapshot = Path(temporary) / "assignment.csv"
        snapshot.write_bytes(content)
        rows, columns, costs = _assignment_rows(snapshot, template.row_id_column)
    size = len(rows)
    names = [[f"x_{i}_{j}" for j in range(size)] for i in range(size)]
    variables = [{"name": names[i][j], "label_fa": f"{rows[i]} → {columns[j]}", "type": "binary"}
                 for i in range(size) for j in range(size)]
    terms = [f"costs[{i}][{j}]*{names[i][j]}" for i in range(size) for j in range(size)]
    constraints = [
        {"name": f"row_{i}", "lhs": _sum_expression(names[i]), "relation": "eq", "rhs": "1"}
        for i in range(size)
    ] + [
        {"name": f"column_{j}", "lhs": _sum_expression([names[i][j] for i in range(size)]),
         "relation": "eq", "rhs": "1"}
        for j in range(size)
    ]
    # The existing AgentProblem validator applies the expression length, byte size and AST limits.
    model = AgentProblem.model_validate({
        "title": template.title, "variables": variables, "parameters": {"costs": costs},
        "objectives": [{"name": "cost", "sense": "minimize", "expression": _sum_expression(terms)}],
        "constraints": constraints, "data_refs": [artifact_ref],
        "assumptions": [f"{template.row_entity} → {template.column_entity}; one-to-one; {template.cost_unit}"],
    }).model_dump(mode="json")
    binding = {"schema_version": "assignment.binding/1", "artifact_sha256": sha256(content).hexdigest(),
               "specification": dict(template.model_dump(mode="json"), artifact_ref=artifact_ref),
               "row_ids": rows, "column_ids": columns,
               "variable_bindings": [{"variable": names[i][j], "row_id": rows[i], "column_id": columns[j]}
                                     for i in range(size) for j in range(size)]}
    return model, binding


def validate_assignment_binding(problem, binding, input_path):
    try:
        source = binding["specification"]
        model, expected = build_assignment_problem(input_path, source["artifact_ref"], source)
    except (KeyError, TypeError, ValidationError):
        raise _assignment_error("ASSIGNMENT_BINDING_MISMATCH", "original assignment binding") from None
    if binding != expected or model != problem:
        raise _assignment_error("ASSIGNMENT_BINDING_MISMATCH", "same input hash, one-to-one model and identities")
    # Costs come from a fresh parse of the original file rather than solver output.
    return model["parameters"]["costs"]


def verify_assignment(problem, binding, candidates, input_path, begin_objective=lambda: None):
    costs = validate_assignment_binding(problem, binding, input_path)
    rows, columns = binding["row_ids"], binding["column_ids"]
    row_index, column_index = ({value: index for index, value in enumerate(ids)} for ids in (rows, columns))
    tolerance = problem["tolerances"]
    fields = binding["variable_bindings"]
    results = []
    for candidate in candidates:
        values = candidate.get("values")
        selected, row_counts, column_counts = [], defaultdict(int), defaultdict(int)
        complete = isinstance(values, dict) and values.keys() == {field["variable"] for field in fields}
        binary = complete
        if complete:
            for field in fields:
                i, j = row_index[field["row_id"]], column_index[field["column_id"]]
                try:
                    value = number(values[field["variable"]])
                    nearest = round(value)
                    if nearest not in (0, 1) or abs(value - nearest) > tolerance["integrality_atol"]:
                        binary = False
                    elif nearest:
                        row_counts[rows[i]] += 1
                        column_counts[columns[j]] += 1
                        selected.append({"row_id": rows[i], "column_id": columns[j], "cost": costs[i][j]})
                except NumericError:
                    binary = False
        row_once = complete and all(row_counts[row] == 1 for row in rows)
        column_once = complete and all(column_counts[column] == 1 for column in columns)
        objective = None
        if binary:
            begin_objective()
            objective = math.fsum(item["cost"] for item in selected)
        reported = candidate.get("reported_objective_values")
        objective_matches = reported is None
        if objective is not None and reported is not None:
            try:
                objective_matches = len(reported) == 1 and _comparison(
                    number(reported[0]), objective, "eq", tolerance["objective_atol"], tolerance["objective_rtol"],
                )["passed"]
            except (NumericError, TypeError, KeyError):
                objective_matches = False
        checks = {"complete_variables": complete, "binary_values": binary, "one_per_row": row_once,
                  "one_per_column": column_once, "objective_matches": objective_matches}
        passed = all(checks.values())
        results.append({"status": "verified_feasible" if passed else "invalid_candidate",
                        "verification_level": "registered_assignment", "validation_status": "passed" if passed else "failed",
                        "feasible": complete and binary and row_once and column_once,
                        "objective_values": [objective], "checks": [{"name": name, "passed": passed} for name, passed in checks.items()],
                        "assignments": selected,
                        "artifact_sha256": binding["artifact_sha256"], "cost_unit": binding["specification"]["cost_unit"]})
    return results


def _strict_input(solver, path):
    """Apply adapter-specific limits while retaining the historical checker contract."""
    if solver == ROUTING_SOLVER:
        nodes, depot, matrix = checkers._routing_data(Path(path))
        if (len(nodes) > MAX_VARIABLES or any(type(value) is not int for row in matrix for value in row)
                or max(max(row) for row in matrix) * len(nodes) > MAX_SAFE_INTEGER):
            raise NumericError("TSP_COST_RANGE_UNSUPPORTED", "هزینه‌های مسیر باید صحیح نامنفی و مجموع آن‌ها در بازهٔ دقیق باشد.",
                               expected={"integer_nonnegative": True, "max_tour_cost_bound": MAX_SAFE_INTEGER,
                                         "max_nodes": MAX_VARIABLES})
        return nodes, depot, matrix
    operations = checkers._operations(Path(path))
    if len(operations) > MAX_CONSTRAINTS or sum(duration for _, duration in operations.values()) > MAX_SAFE_INTEGER:
        raise NumericError("JOB_SHOP_RANGE_UNSUPPORTED", "تعداد عملیات یا جمع مدت‌ها از دامنهٔ پشتیبانی‌شده خارج است.",
                           expected={"max_operations": MAX_CONSTRAINTS, "max_horizon": MAX_SAFE_INTEGER})
    return operations


def _check_model(problem, solver, binding):
    if not isinstance(problem, dict) or problem.get("schema_version") != "agent.executable_problem/1":
        raise NumericError("UNSUPPORTED_PROBLEM_REPRESENTATION", "حل‌گر به مدل اجرایی ثبت‌شده نیاز دارد.")
    if problem.get("deterministic") is not True:
        raise NumericError("UNSUPPORTED_PROBLEM_CAPABILITY", "این مسیر برای مدل قطعی است.")
    try:
        expected = checkers.checker_binding(problem)
    except checkers.CheckerError as error:
        raise NumericError(error.code, str(error), field_path=error.field_path, expected=error.expected) from None
    if expected is None or expected["id"] != CHECKER_IDS[solver] or binding != expected:
        raise NumericError("CHECKER_MODEL_INCOMPATIBLE", "مدل و بررسی‌کنندهٔ ثبت‌شده با مسیر حل سازگار نیستند.")
    if len(problem.get("data_refs", [])) != 1 or problem.get("parameters"):
        # A registered adapter consumes exactly its declared file. Other data or model parameters could change the problem.
        raise NumericError("REGISTERED_INPUT_SCOPE_UNSUPPORTED", "روش ثبت‌شده تنها یک فایل با قرارداد مشخص و بدون پارامتر اضافه می‌پذیرد.")


def _check_schema_capacity(problem, solver, data):
    key = "route" if solver == ROUTING_SOLVER else "tasks"
    schema = problem["solution_schema"]["properties"][key]
    expected = len(data[0]) + 1 if solver == ROUTING_SOLVER else len(data)
    if not schema.get("minItems", 0) <= expected <= schema["maxItems"]:
        raise NumericError("CHECKER_MODEL_INCOMPATIBLE", "ظرفیت ساختار جواب با داده سازگار نیست.", expected=expected)
    # Restrictive generated JSON Schema constraints may encode additional requirements the adapter cannot honor.
    allowed_shape_keys = {"type", "properties", "required", "additionalProperties", "description", "title",
                          "items", "maxItems", "minItems", "maxLength", "minLength", "minimum", "maximum"}

    def walk(node):
        if set(node) - allowed_shape_keys:
            raise NumericError("CHECKER_MODEL_INCOMPATIBLE", "ساختار جواب دارای محدودیت اضافهٔ پشتیبانی‌نشده است.")
        for child in node.get("properties", {}).values():
            walk(child)
        if "items" in node:
            walk(node["items"])

    walk(problem["solution_schema"])
    if solver == ROUTING_SOLVER:
        item_validator = Draft202012Validator(schema["items"])
        if not all(item_validator.is_valid(node) for node in data[0]):
            raise NumericError("CHECKER_MODEL_INCOMPATIBLE", "شناسهٔ گره با ساختار جواب سازگار نیست.")
    else:
        properties = schema["items"]["properties"]
        validators = {field: Draft202012Validator(item) for field, item in properties.items()}
        for (job, op), (machine, _) in data.items():
            if any(not validators[field].is_valid(value)
                   for field, value in (("job", job), ("machine", machine), ("operation", op))):
                raise NumericError("CHECKER_MODEL_INCOMPATIBLE", "شناسهٔ عملیات با ظرفیت ساختار جواب سازگار نیست.")
        horizon = sum(duration for _, duration in data.values())
        if any(not validators[field].is_valid(value) for field in ("start", "end") for value in (0, horizon)):
            raise NumericError("CHECKER_MODEL_INCOMPATIBLE", "کران زمان در ساختار جواب محدودیت اضافه ایجاد می‌کند.")


def compatibility(problem, solver_id, *, checker_binding=None, input_path=None):
    if solver_id not in PARAMETERS:
        return "SOLVER_NOT_REGISTERED"
    try:
        _check_model(problem, solver_id, checker_binding)
        if input_path is None:
            return "REGISTERED_INPUT_REQUIRED"
        data = _strict_input(solver_id, input_path)
        _check_schema_capacity(problem, solver_id, data)
    except (NumericError, checkers.CheckerError) as error:
        return error.code
    return None


@contextmanager
def _registered_snapshot(problem, solver, registered_input):
    if not isinstance(registered_input, dict):
        raise NumericError("REGISTERED_INPUT_REQUIRED", "فایل منجمد ثبت‌شده برای حل لازم است.")
    try:
        path, checksum, binding = (registered_input[key] for key in ("path", "sha256", "checker_binding"))
        _check_model(problem, solver, binding)
        if Path(path).stat().st_size > MAX_UPLOAD:
            raise NumericError("REGISTERED_INPUT_SIZE_LIMIT", "اندازهٔ فایل ثبت‌شده بیش از سقف است.")
        contents = Path(path).read_bytes()
        if len(contents) > MAX_UPLOAD or sha256(contents).hexdigest() != checksum:
            raise NumericError("ARTIFACT_SNAPSHOT_CHANGED", "هش فایل با نسخهٔ ثبت‌شده برابر نیست.")
    except (KeyError, OSError, TypeError):
        raise NumericError("REGISTERED_INPUT_REQUIRED", "فایل منجمد ثبت‌شده خوانده نشد.") from None
    with TemporaryDirectory(prefix="solverscout-registered-") as temporary:
        snapshot = Path(temporary) / ("input" + checkers.checker_input_suffix(binding))
        snapshot.write_bytes(contents)
        try:
            data = _strict_input(solver, snapshot)
            _check_schema_capacity(problem, solver, data)
        except checkers.CheckerError as error:
            raise NumericError(error.code, str(error), field_path=error.field_path, expected=error.expected) from None
        yield snapshot, data


def _remaining(deadline):
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise NumericError("BUDGET_EXHAUSTED", "زمان کافی برای حل وجود ندارد.")
    return remaining


def _routing(data, parameters, deadline):
    from ortools.constraint_solver import pywrapcp, routing_enums_pb2

    nodes, depot, matrix = data
    manager = pywrapcp.RoutingIndexManager(len(nodes), 1, nodes.index(depot))
    routing = pywrapcp.RoutingModel(manager)
    transit = routing.RegisterTransitCallback(lambda i, j: matrix[manager.IndexToNode(i)][manager.IndexToNode(j)])
    routing.SetArcCostEvaluatorOfAllVehicles(transit)
    options = pywrapcp.DefaultRoutingSearchParameters()
    options.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    options.local_search_metaheuristic = routing_enums_pb2.LocalSearchMetaheuristic.GREEDY_DESCENT
    time_limit_ms = max(1, int(_remaining(deadline) * 1000))
    options.time_limit.FromMilliseconds(time_limit_ms)
    result = routing.SolveWithParameters(options)
    code = routing.status()
    status = {0: "solver_stopped", 1: "converged", 2: "limit_reached", 3: "solver_stopped",
              4: "limit_reached", 5: "solver_error", 6: "infeasible", 7: "optimal"}.get(code, "solver_error")
    solution = None
    value = None
    if result is not None:
        index = routing.Start(0)
        route = [nodes[manager.IndexToNode(index)]]
        while not routing.IsEnd(index):
            index = result.Value(routing.NextVar(index))
            route.append(nodes[manager.IndexToNode(index)])
        solution, value = {"route": route}, result.ObjectiveValue()
    return solution, value, status, code, {"time_limit_ms": time_limit_ms}, (
        "solver_reported_optimal" if status == "optimal" else "not_proven")


def _scheduling(data, parameters, deadline, seed):
    from ortools.sat.python import cp_model

    model = cp_model.CpModel()
    horizon = sum(duration for _, duration in data.values())
    starts, ends, intervals = {}, {}, defaultdict(list)
    for index, (key, (machine, duration)) in enumerate(sorted(data.items())):
        start = model.NewIntVar(0, horizon, f"start_{index}")
        end = model.NewIntVar(0, horizon, f"end_{index}")
        intervals[machine].append(model.NewIntervalVar(start, duration, end, f"op_{index}"))
        starts[key], ends[key] = start, end
    for job, op in starts:
        if op > 1:
            model.Add(ends[job, op - 1] <= starts[job, op])
    for machine_intervals in intervals.values():
        model.AddNoOverlap(machine_intervals)
    makespan = model.NewIntVar(0, horizon, "makespan")
    model.AddMaxEquality(makespan, list(ends.values()))
    model.Minimize(makespan)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = parameters.num_search_workers
    applied_seed = seed % (2**31 - 1)
    time_limit = _remaining(deadline)
    solver.parameters.random_seed = applied_seed
    solver.parameters.max_time_in_seconds = time_limit
    code = solver.Solve(model)
    status = {cp_model.OPTIMAL: "optimal", cp_model.FEASIBLE: "limit_reached", cp_model.INFEASIBLE: "infeasible",
              cp_model.UNKNOWN: "limit_reached", cp_model.MODEL_INVALID: "solver_error"}.get(code, "solver_error")
    solution, value = None, None
    if code in (cp_model.OPTIMAL, cp_model.FEASIBLE):
        solution = {"tasks": [{"job": job, "operation": op, "machine": data[job, op][0],
                               "start": solver.Value(starts[job, op]), "end": solver.Value(ends[job, op])}
                              for job, op in sorted(data)]}
        value = solver.Value(makespan)
    return solution, value, status, code, {"random_seed": applied_seed, "max_time_in_seconds": time_limit}, (
        "solver_reported_optimal" if status == "optimal" else "not_proven")


def solve(problem, args, deadline):
    solver = args.get("solver_id")
    if solver not in PARAMETERS:
        raise NumericError("SOLVER_NOT_REGISTERED", "روش ثبت‌شده نیست.")
    if args.get("evaluation_limit") is not None or args.get("hard_fe"):
        raise NumericError("BUDGET_POLICY_INCOMPATIBLE", "این آداپتور شمار کامل ارزیابی تابع ندارد.")
    try:
        installed = version("ortools")
    except PackageNotFoundError:
        installed = None
    if reason := dependency_reason(installed):
        raise NumericError(reason, "افزونهٔ نسخهٔ تأییدشدهٔ OR-Tools در این محیط در دسترس نیست.",
                           expected=ORTOOLS_VERSION, installed=installed)
    try:
        parameters = PARAMETERS[solver].model_validate(args.get("parameters", {}))
    except ValidationError as error:
        raise NumericError("INVALID_SOLVER_PARAMETERS", "پارامترهای آداپتور نامعتبر است.",
                           fields=[list(item["loc"]) for item in error.errors(include_input=False)]) from None
    with _registered_snapshot(problem, solver, args.get("registered_input")) as (_, data):
        if solver == ROUTING_SOLVER:
            solution, value, backend, code, effective, optimality = _routing(data, parameters, deadline)
        else:
            solution, value, backend, code, effective, optimality = _scheduling(data, parameters, deadline, args["seed"])
        candidates = []
        if solution is not None:
            try:
                validate_solution(solution, problem["solution_schema"])
            except ExecutableValidationError as error:
                raise NumericError(error.code, error.message_fa, **error.details) from None
            candidates.append({"solution": solution, "reported_objective_values": [value]})
    return {"solver_id": solver, "solver_version": installed, "library": "ortools",
            "parameters": parameters.model_dump(mode="json") | effective,
            "seed": effective.get("random_seed"), "requested_seed": args.get("seed"),
            "backend_status": backend, "backend_code": code, "termination_reason": "solver_stop",
            "optimality_status": optimality, "candidates": candidates}


def verify(problem, args):
    """Independent checker only for a native adapter result; never invoke its generated evaluator."""
    from p_mc_optimizer.agent.compute.executable_runtime import _candidate_row, summarize_evaluation

    registered_input = args.get("registered_input")
    binding = (registered_input or {}).get("checker_binding") or {}
    solver = next((name for name, checker in CHECKER_IDS.items() if checker == binding.get("id")), None)
    if solver is None:
        raise NumericError("CHECKER_MODEL_INCOMPATIBLE", "بررسی‌کنندهٔ ثبت‌شده با مدل سازگار نیست.")
    problem_record = {"problem": problem, "tolerances": args["tolerances"]}
    checks = []
    with _registered_snapshot(problem, solver, registered_input) as (snapshot, _):
        for candidate in args["candidates"]:
            row = _candidate_row(candidate)
            checks.append(row)
            try:
                validate_solution(candidate.get("solution"), problem["solution_schema"])
                evaluation = checkers.evaluate_registered_checker(binding["id"], candidate["solution"], snapshot)
                row.update(summarize_evaluation(problem_record, candidate, evaluation), verification_level="registered_checker")
                row["validation_status"] = "passed" if row["feasible"] and not row["errors"] else "failed"
            except (ExecutableValidationError, checkers.CheckerError) as error:
                details = error.details if isinstance(error, ExecutableValidationError) else {
                    "field_path": error.field_path, "expected": error.expected}
                row.update(validation_status="failed", verification_level="registered_checker", feasible=False,
                           errors=[{"code": error.code, "message_fa": str(error), "details": details}])
    preferred = min((i for i, row in enumerate(checks) if row["validation_status"] == "passed"),
                    key=lambda i: checks[i]["objective_values"][0], default=None)
    representative = checks[preferred] if preferred is not None else next(iter(checks), {})
    if not checks:
        status = "verification_unavailable"
    elif all(row["validation_status"] == "passed" for row in checks):
        status = "passed"
    else:
        status = "failed"
    return {"representation": problem["schema_version"], "problem_ref": args["problem_ref"],
            "problem_sha256": args["problem_sha256"], "evaluator_sha256": None,
            "evaluator_seed": args.get("evaluator_seed"), "input_bindings": args["input_bindings"],
            "checker_binding": binding, "tolerances": args["tolerances"],
            "verification_status": status, "validation_status": status if checks else "unavailable",
            "verification_level": "registered_checker" if checks else "none",
            "feasible": all(row["feasible"] is True for row in checks) if checks else None,
            "optimality_evidence": representative.get("optimality_evidence", "none"),
            "objective_values": representative.get("objective_values", []), "preferred_index": preferred,
            "candidate_refs": [row["candidate_ref"] for row in checks], "candidates": checks}
