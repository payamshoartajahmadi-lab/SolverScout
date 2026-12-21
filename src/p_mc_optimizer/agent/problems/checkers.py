"""Versioned, independent checks for canonical routing and job-shop models.

The local worker can load this standard-library module without loading an
evaluator or importing the application.
"""
import csv
import hashlib
import json
import math
from collections import defaultdict
from pathlib import Path


ROUTING = "routing.tsp_cycle.v1"
SCHEDULING = "scheduling.job_shop.v1"
_TSP_CHECKS = ("route_closed", "visits_once", "known_nodes")
_SHOP_CHECKS = ("all_operations", "machine_assignment", "durations", "precedence",
                "machine_no_overlap", "nonnegative_integer_times")
_SHOP_FIELDS = {"job": "string", "operation": "integer", "machine": "string",
                "start": "integer", "end": "integer"}
CHECKER_CONTRACTS = {
    ROUTING: ("distance", _TSP_CHECKS, "route", ".json"),
    SCHEDULING: ("makespan", _SHOP_CHECKS, "tasks", ".csv"),
}


class CheckerError(ValueError):
    def __init__(self, code, field_path, expected, message):
        self.code = code
        self.field_path = field_path
        self.expected = expected
        super().__init__(message)


def _required_shape(schema, properties):
    return (schema.get("type") == "object" and set(schema.get("properties", {})) == set(properties)
            and set(schema.get("required", [])) == set(properties)
            and schema.get("additionalProperties") is False
            and all(schema["properties"][key].get("type") == kind for key, kind in properties.items()))


def checker_binding(model):
    """Validate the structured family before binding the exact trusted checker."""
    checker_id = model.get("verification", {}).get("checker_id")
    if checker_id is None:
        return None
    contract = CHECKER_CONTRACTS.get(checker_id)
    if contract is None:
        raise CheckerError("CHECKER_MODEL_INCOMPATIBLE", "/verification/checker_id",
                           sorted(CHECKER_CONTRACTS), "شناسهٔ checker ثبت‌شده نیست.")
    objective, checks, solution_key, _ = contract
    objectives = [(row["name"], row["sense"]) for row in model["objectives"]]
    declared = {row["name"]: row["kind"] for row in model["checks"]}
    if objectives != [(objective, "minimize")] or declared != dict.fromkeys(checks, "predicate"):
        raise CheckerError("CHECKER_MODEL_INCOMPATIBLE", "/verification/checker_id",
                           {"objective": objective, "sense": "minimize", "predicate_checks": list(checks)},
                           "هدف یا کنترل‌های مدل با دامنهٔ checker ثبت‌شده سازگار نیست.")
    schema = model["solution_schema"]
    shape_ok = _required_shape(schema, {solution_key: "array"})
    if shape_ok:
        items = schema["properties"][solution_key]["items"]
        shape_ok = items.get("type") == "integer" if checker_id == ROUTING else _required_shape(items, _SHOP_FIELDS)
    if not shape_ok:
        raise CheckerError("CHECKER_MODEL_INCOMPATIBLE", "/solution_schema", {solution_key: "array"},
                           "ساختار جواب با قرارداد checker ثبت‌شده سازگار نیست.")
    return {"id": checker_id, "version": 1, "sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}


def _data_error(expected):
    return CheckerError("CHECKER_MODEL_INCOMPATIBLE", "/verification/input_alias", expected,
                        "دادهٔ متصل به checker با قرارداد خانواده سازگار نیست.")


def _unique_object(pairs):
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("duplicate member")
        result[name] = value
    return result


def _distance_valid(value):
    try:
        return type(value) in (float, int) and math.isfinite(value) and value >= 0
    except OverflowError:
        return False


def _routing_data(path):
    expected = "JSON: unique integer nodes, depot in nodes, finite nonnegative n×n distance_matrix"
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_object)
    except (ValueError, OSError, RecursionError):
        raise _data_error(expected) from None
    if not isinstance(data, dict) or set(data) != {"nodes", "depot", "distance_matrix"}:
        raise _data_error(expected)
    nodes, depot, matrix = data["nodes"], data["depot"], data["distance_matrix"]
    if (not isinstance(nodes, list) or len(nodes) < 2 or not all(type(node) is int for node in nodes)
            or len(set(nodes)) != len(nodes) or type(depot) is not int or depot not in nodes
            or not isinstance(matrix, list) or len(matrix) != len(nodes)
            or any(not isinstance(row, list) or len(row) != len(nodes)
                   or not all(_distance_valid(value) for value in row) for row in matrix)):
        raise _data_error(expected)
    return nodes, depot, matrix


def _routing(solution, path):
    nodes, depot, matrix = _routing_data(path)
    expected = "finite total of route edges"
    positions = {node: index for index, node in enumerate(nodes)}
    route = solution["route"]
    known = all(type(node) is int and node in positions for node in route)
    checks = {
        "route_closed": len(route) == len(nodes) + 1 and route[0] == depot and route[-1] == depot,
        "visits_once": known and len(route[:-1]) == len(nodes) and set(route[:-1]) == positions.keys(),
        "known_nodes": known,
    }
    if not known or len(route) < 2:
        raise CheckerError("INVALID_STRUCTURED_SOLUTION", "/solution/route",
                           "route of known nodes with at least one edge", "هزینهٔ مسیر قابل محاسبه نیست.")
    try:
        distance = math.fsum(matrix[positions[left]][positions[right]] for left, right in zip(route, route[1:]))
    except (OverflowError, ValueError):
        raise _data_error(expected) from None
    return _evaluation("distance", distance, checks)


def _operations(path):
    expected = "CSV: job,operation,machine,duration; positive contiguous operation IDs, positive duration"
    operations = {}
    sequences = defaultdict(list)
    try:
        with path.open(encoding="utf-8-sig", newline="") as stream:
            rows = csv.DictReader(stream, strict=True)
            if rows.fieldnames != ["job", "operation", "machine", "duration"]:
                raise ValueError
            for row in rows:
                if None in row or any(value is None or not value.strip() for value in row.values()):
                    raise ValueError
                job, machine = row["job"], row["machine"]
                operation, duration = int(row["operation"]), int(row["duration"])
                key = (job, operation)
                if operation < 1 or duration < 1 or key in operations:
                    raise ValueError
                operations[key] = (machine, duration)
                sequences[job].append(operation)
        if not operations or any(sorted(ops) != list(range(1, len(ops) + 1)) for ops in sequences.values()):
            raise ValueError
    except (ValueError, OSError, csv.Error):
        raise _data_error(expected) from None
    return operations


def _scheduling(solution, path):
    operations = _operations(path)
    tasks = solution["tasks"]
    if not tasks:
        raise CheckerError("INVALID_STRUCTURED_SOLUTION", "/solution/tasks",
                           "at least one completed operation", "زمان پایان برنامهٔ خالی تعریف نشده است.")
    task_by_key = {(row["job"], row["operation"]): row for row in tasks}
    all_operations = len(tasks) == len(task_by_key) and task_by_key.keys() == operations.keys()
    known = all((row["job"], row["operation"]) in operations for row in tasks)
    assigned = known and all(row["machine"] == operations[(row["job"], row["operation"])][0] for row in tasks)
    integer_times = all(type(row[field]) is int and row[field] >= 0 for row in tasks for field in ("start", "end"))
    durations = known and all(row["end"] - row["start"] == operations[(row["job"], row["operation"])][1]
                              for row in tasks)
    precedence = all_operations and all(
        op == 1 or task_by_key[(job, op - 1)]["end"] <= row["start"]
        for (job, op), row in task_by_key.items()
    )
    by_machine = defaultdict(list)
    for row in tasks:
        by_machine[row["machine"]].append((row["start"], row["end"]))
    no_overlap = all(all(end <= start for (_, end), (start, _) in zip(ordered, ordered[1:]))
                     for ordered in (sorted(slots) for slots in by_machine.values()))
    return _evaluation("makespan", max(row["end"] for row in tasks), {
        "all_operations": all_operations, "machine_assignment": assigned, "durations": durations,
        "precedence": precedence, "machine_no_overlap": no_overlap, "nonnegative_integer_times": integer_times,
    })


def _evaluation(objective, value, checks):
    return {"objective_values": {objective: value},
            "checks": {name: {"satisfied": passed} for name, passed in checks.items()}}


def evaluate_registered_checker(checker_id, solution, input_path):
    """Recompute only; callers first validate the model, solution and file binding."""
    evaluate = {ROUTING: _routing, SCHEDULING: _scheduling}.get(checker_id)
    if evaluate is None:
        raise CheckerError("CHECKER_MODEL_INCOMPATIBLE", "/verification/checker_id",
                           sorted(CHECKER_CONTRACTS), "checker ثبت‌شده در دسترس نیست.")
    return evaluate(solution, Path(input_path))



def validate_checker_input(binding, path):
    """Read the selected file's structural contract without running an evaluator."""
    checker = binding["id"]
    if checker == ROUTING:
        _routing_data(Path(path))
    else:
        _operations(Path(path))


def checker_input_suffix(binding):
    return CHECKER_CONTRACTS[binding["id"]][3]
