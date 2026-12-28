"""Small input and result helper staged alongside each Python invocation.

The legacy contract uses only the standard library. Executable models use
the application's JSON Schema validator and are checked again by the host.
"""
from __future__ import annotations

import atexit
from copy import deepcopy
import json
import math
import os
from pathlib import Path, PurePosixPath
import runpy
from time import monotonic

MIB = 1024 * 1024
MAX_RESULT = 4 * MIB
RUNTIME_HELPER_VERSION = 2
STRUCTURED_RESULT = "agent.python_result/2"
VERIFICATION_RESULT = "agent.python_verification/1"
OBSERVATIONS_FILE = ".evaluation-observations.json"
ERROR_FIELD = "__solverscout_result_error__"
ARTIFACT_MEDIA = {
    ".json": "application/json", ".csv": "text/csv", ".tsv": "text/tab-separated-values",
    ".txt": "text/plain", ".md": "text/markdown", ".png": "image/png",
}
KNOWN_FIELDS = frozenset({
    "result", "summary", "proposed_problem", "candidates", "values", "reported_objective_values",
    "artifacts", "claims", "optimality", "feasible", "data_refs", "path", "media_type", "title",
    "input_files", "result.json", "protocol", "returncode", "errors", "content_b64",
    "stdout_b64", "stderr_b64", "stdout_truncated", "stderr_truncated", "schema_version",
    "solution", "solver_metadata", "name", "library", "status", "parameters", "evaluation",
    "objective_values", "checks", "metrics", "lhs", "rhs", "satisfied", "checked_count",
    "verification", "checker_id", "input_alias",
})
EXPECTED = frozenset({
    "object", "object or null", "array", "array or null", "string", "boolean or null", "boolean",
    "finite number", "integer", "JSON object", "unique relative artifact path", "approved media type for path",
    "invocation input alias or artifact reference", "required field", "supported result field",
    "size within contract limits", "UTF-8 result.json", "valid result.json", "valid export protocol",
    "binary content within contract limits", "solution matching the registered JSON schema",
    "finite JSON object within contract limits", "one reported objective value",
    "registered objective names", "registered check names", "nonnegative integer",
    "agent.python_result/2", "agent.python_verification/1",
})
VALID_TYPES = frozenset({"object", "array", "string", "boolean", "number", "null", "missing", "other"})
ISSUES = frozenset({
    "type_mismatch", "missing_field", "unexpected_field", "size_limit", "invalid_value",
    "unknown_alias", "missing_result_file", "invalid_result_file", "invalid_export",
})
EXECUTABLE_ERRORS = frozenset({
    "EXECUTABLE_MODEL_REPLACEMENT_FORBIDDEN", "INVALID_EVALUATION_OUTPUT",
    "MISSING_REQUIRED_CHECK", "INVALID_STRUCTURED_SOLUTION", "EVALUATOR_EXECUTION_FAILED",
    "CHECKER_MODEL_INCOMPATIBLE",
})


def type_name(value) -> str:
    return {dict: "object", list: "array", str: "string", bool: "boolean",
            int: "number", float: "number", type(None): "null"}.get(type(value), "other")


def field_path(items, allowed_fields=()) -> list:
    return [item if (type(item) is int and 0 <= item <= 10_000
                     or isinstance(item, str) and (item in KNOWN_FIELDS or item in allowed_fields)) else "<key>"
            for item in list(items)[:12]]


def issue(path, expected, actual_type, reason="type_mismatch") -> dict:
    return {"field_path": field_path(path), "expected": expected,
            "actual_type": actual_type, "issue": reason}


def executable_issue(path, expected, value, code, *, reason="invalid_value", allowed_fields=()) -> dict:
    details = issue(path, expected, "missing" if value is _UNSET else type_name(value), reason)
    details.update(field_path=field_path(path, allowed_fields), error_code=code)
    return details


def _mapping(data, path, *, required=(), allowed=None):
    if type(data) is not dict:
        return issue(path, "object", type_name(data))
    for key in required:
        if key not in data:
            return issue([*path, key], "required field", "missing", "missing_field")
    if allowed is not None:
        for key in data:
            if key not in allowed:
                return issue([*path, key], "supported result field", type_name(data[key]), "unexpected_field")
    return None


def _bounded(value, kind, path, expected, cap, *, minimum=0):
    if type(value) is not kind:
        return issue(path, expected, type_name(value))
    if not minimum <= len(value) <= cap:
        return issue(path, "size within contract limits", type_name(value), "size_limit")
    return None


def _number(value, path):
    if type(value) not in (int, float):
        return issue(path, "finite number", type_name(value))
    try:
        if math.isfinite(value):
            return None
    except OverflowError:
        pass
    return issue(path, "finite number", "number", "invalid_value")


def result_issue(payload, allowed_refs=None) -> dict | None:
    """Check result shape and report one fixed-vocabulary field error."""
    fields = ("summary", "proposed_problem", "candidates", "artifacts", "claims")
    if error := _mapping(payload, (), required=("summary", "candidates", "artifacts"), allowed=fields):
        return error
    if error := _bounded(payload["summary"], str, ("summary",), "string", 12000):
        return error
    problem = payload.get("proposed_problem")
    if problem is not None:
        if type(problem) is not dict:
            return issue(("proposed_problem",), "object or null", type_name(problem))
        if "data_refs" in problem:
            refs = problem["data_refs"]
            if error := _bounded(refs, list, ("proposed_problem", "data_refs"), "array", 500):
                return error
            for index, ref in enumerate(refs):
                path = ("proposed_problem", "data_refs", index)
                if type(ref) is not str:
                    return issue(path, "string", type_name(ref))
                if allowed_refs is not None and ref not in allowed_refs:
                    return issue(path, "invocation input alias or artifact reference", "string", "unknown_alias")
    candidates = payload["candidates"]
    if error := _bounded(candidates, list, ("candidates",), "array", 2000):
        return error
    for index, candidate in enumerate(candidates):
        path = ("candidates", index)
        if error := _mapping(candidate, path, required=("values",), allowed=("values", "reported_objective_values")):
            return error
        values = candidate["values"]
        if error := _bounded(values, dict, (*path, "values"), "object", 2000, minimum=1):
            return error
        for key, value in values.items():
            value_path = (*path, "values", key)
            if type(key) is not str:
                return issue(value_path, "string", type_name(key))
            if error := _number(value, value_path):
                return error
        objectives = candidate.get("reported_objective_values")
        if objectives is not None:
            field = (*path, "reported_objective_values")
            if error := _bounded(objectives, list, field, "array or null", 8):
                return error
            for offset, value in enumerate(objectives):
                if error := _number(value, (*field, offset)):
                    return error
    claims = payload.get("claims", {})
    if error := _mapping(claims, ("claims",), allowed=("optimality", "feasible")):
        return error
    if "optimality" in claims:
        if error := _bounded(claims["optimality"], str, ("claims", "optimality"), "string", 80):
            return error
    if claims.get("feasible") is not None and type(claims["feasible"]) is not bool:
        return issue(("claims", "feasible"), "boolean or null", type_name(claims["feasible"]))
    return artifacts_issue(payload["artifacts"])


def json_body(value) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")


def _finite_json(value, *, depth=1, max_depth=32) -> bool:
    if depth > max_depth:
        return False
    if type(value) is dict:
        return all(type(key) is str and _finite_json(entry, depth=depth + 1, max_depth=max_depth)
                   for key, entry in value.items())
    if type(value) is list:
        return all(_finite_json(entry, depth=depth + 1, max_depth=max_depth) for entry in value)
    if type(value) is float:
        return _number(value, ()) is None
    return value is None or type(value) in (bool, str, int)


def _json_object(value, cap, *, max_depth=32) -> bool:
    try:
        return type(value) is dict and _finite_json(value, max_depth=max_depth) and len(json_body(value)) <= cap
    except (UnicodeError, ValueError, RecursionError):
        return False


def schema_field_names(schema) -> set[str]:
    """Field names originate in the frozen schema, never from rejected data."""
    names = set(schema.get("properties", ()))
    for subschema in schema.get("properties", {}).values():
        names.update(schema_field_names(subschema))
    if "items" in schema:
        names.update(schema_field_names(schema["items"]))
    return names


def solution_issue(solution, schema, *, path=("solution",)) -> dict | None:
    from jsonschema import Draft202012Validator

    expected = "solution matching the registered JSON schema"
    code = "INVALID_STRUCTURED_SOLUTION"
    if not _json_object(solution, MIB, max_depth=12):
        return executable_issue(path, expected, solution, code)
    error = next(Draft202012Validator(schema).iter_errors(solution), None)
    if error is not None:
        location, value, reason = [*path, *error.absolute_path], error.instance, "invalid_value"
        if error.validator == "required":
            missing = next(key for key in error.validator_value if key not in error.instance)
            location.append(missing)
            expected, value, reason = "required field", _UNSET, "missing_field"
        elif error.validator == "type":
            expected = "finite number" if error.validator_value == "number" else error.validator_value
            reason = "type_mismatch"
        elif error.validator in {"minLength", "maxLength", "minItems", "maxItems"}:
            expected, reason = "size within contract limits", "size_limit"
        return executable_issue(location, expected, value, code, reason=reason,
                                allowed_fields=schema_field_names(schema))
    return None


def structured_result_issue(payload, executable, *, artifacts=True) -> dict | None:
    if executable is None:
        return executable_issue(("schema_version",), "agent.python_result/2", payload,
                                "INVALID_STRUCTURED_SOLUTION")
    fields = ("schema_version", "summary", "candidates", "solver_metadata")
    required = ("schema_version", "summary", "candidates")
    if artifacts:
        fields += ("artifacts",)
        required += ("artifacts",)
    if type(payload) is dict and "proposed_problem" in payload:
        return executable_issue(("proposed_problem",), "supported result field", payload["proposed_problem"],
                                "EXECUTABLE_MODEL_REPLACEMENT_FORBIDDEN")
    if details := _mapping(payload, (), required=required, allowed=fields):
        return details
    if payload["schema_version"] != STRUCTURED_RESULT:
        return executable_issue(("schema_version",), STRUCTURED_RESULT, payload["schema_version"],
                                "INVALID_STRUCTURED_SOLUTION")
    if details := _bounded(payload["summary"], str, ("summary",), "string", 12000):
        return details
    if details := _bounded(payload["candidates"], list, ("candidates",), "array", 100):
        return details
    for index, candidate in enumerate(payload["candidates"]):
        path = ("candidates", index)
        if details := _mapping(candidate, path, required=("solution",),
                               allowed=("solution", "reported_objective_values")):
            return details
        if details := solution_issue(candidate["solution"], executable["solution_schema"], path=(*path, "solution")):
            return details
        if "reported_objective_values" in candidate:
            claims = candidate["reported_objective_values"]
            field = (*path, "reported_objective_values")
            if type(claims) is not list or len(claims) != len(executable["objective_names"]):
                return issue(field, "one reported objective value", type_name(claims))
            if details := _number(claims[0], (*field, 0)):
                return details
    if "solver_metadata" in payload:
        metadata = payload["solver_metadata"]
        if not _json_object(metadata, 32 * 1024):
            return issue(("solver_metadata",), "finite JSON object within contract limits", type_name(metadata))
        if details := _mapping(metadata, ("solver_metadata",), allowed=("name", "library", "status", "parameters")):
            return details
        for key in ("name", "library", "status"):
            if key in metadata and type(metadata[key]) is not str:
                return issue(("solver_metadata", key), "string", type_name(metadata[key]))
        if "parameters" in metadata and type(metadata["parameters"]) is not dict:
            return issue(("solver_metadata", "parameters"), "object", type_name(metadata["parameters"]))
    return artifacts_issue(payload["artifacts"]) if artifacts else None


def evaluation_issue(value, executable) -> dict | None:
    code = "INVALID_EVALUATION_OUTPUT"
    if details := _mapping(value, (), required=("objective_values", "checks"),
                           allowed=("objective_values", "checks", "metrics")):
        return dict(details, error_code=code)
    objectives, checks = value["objective_values"], value["checks"]
    names = set(executable["objective_names"])
    fields = names | set(executable["checks"])
    if type(objectives) is not dict or objectives.keys() != names:
        return executable_issue(("objective_values",), "registered objective names", objectives, code)
    for name, objective in objectives.items():
        if _number(objective, ()):
            return executable_issue(("objective_values", name), "finite number", objective, code,
                                    allowed_fields=fields)
    expected_checks = executable["checks"]
    if type(checks) is not dict:
        return executable_issue(("checks",), "registered check names", checks, code)
    if missing := next((name for name in expected_checks if name not in checks), None):
        return executable_issue(("checks", missing), "required field", _UNSET, "MISSING_REQUIRED_CHECK",
                                reason="missing_field", allowed_fields=fields)
    if checks.keys() != expected_checks.keys():
        return executable_issue(("checks",), "registered check names", checks, code)
    for name, check in checks.items():
        path = ("checks", name)
        numeric = expected_checks[name]["kind"] == "numeric"
        required = ("lhs", "rhs") if numeric else ("satisfied",)
        allowed = required if numeric else ("satisfied", "checked_count")
        if details := _mapping(check, path, required=required, allowed=allowed):
            return dict(details, field_path=field_path((*path, *details["field_path"][2:]), fields),
                        error_code=code)
        if numeric:
            for key in required:
                if _number(check[key], ()):
                    return executable_issue((*path, key), "finite number", check[key], code, allowed_fields=fields)
        else:
            if type(check["satisfied"]) is not bool:
                return executable_issue((*path, "satisfied"), "boolean", check["satisfied"], code,
                                        allowed_fields=fields)
            if "checked_count" in check:
                count = check["checked_count"]
                if type(count) is not int or count < 0 or _number(count, ()):
                    return executable_issue((*path, "checked_count"), "nonnegative integer", count, code,
                                            allowed_fields=fields)
    if "metrics" in value and not _json_object(value["metrics"], 32 * 1024):
        return executable_issue(("metrics",), "finite JSON object within contract limits", value["metrics"], code)
    return None


def artifacts_issue(artifacts) -> dict | None:
    if error := _bounded(artifacts, list, ("artifacts",), "array", 8):
        return error
    seen = set()
    for index, artifact in enumerate(artifacts):
        fields = ("path", "media_type", "title")
        base = ("artifacts", index)
        if error := _mapping(artifact, base, required=fields, allowed=fields):
            return error
        for name, cap in (("path", 240), ("media_type", 64), ("title", 256)):
            if error := _bounded(artifact[name], str, (*base, name), "string", cap):
                return error
        value = artifact["path"]
        path = PurePosixPath(value)
        if (path.is_absolute() or not path.parts or ".." in path.parts or path in seen
                or "\\" in value or ":" in value or "\x00" in value):
            return issue((*base, "path"), "unique relative artifact path", "string", "invalid_value")
        seen.add(path)
        if ARTIFACT_MEDIA.get(path.suffix.lower()) != artifact["media_type"]:
            return issue((*base, "media_type"), "approved media type for path", "string", "invalid_value")
    return None


def _load_context() -> dict:
    inputs = Path(os.environ.get("SOLVERSCOUT_INPUTS", "/inputs"))
    with (inputs / "context.json").open("rb") as stream:
        return json.loads(stream.read(4 * MIB))


# Loading the staged helper with runpy defines these names. A host import
# only uses the validation vocabulary and never opens an invocation.
_context = _load_context() if Path(__file__).name == "solverscout_runtime.py" else {}
_executable = _context.get("executable")


class _InputFiles(dict):
    def __missing__(self, alias):
        _reject(issue(("input_files",), "invocation input alias or artifact reference",
                      type_name(alias), "unknown_alias"))


input_files = _InputFiles(_context.get("input_files", {}))
_UNSET = object()
_observed_calls = 0
_evaluator_seconds = 0.0
_evaluator = None


def _write(payload: bytes) -> None:
    work = Path(os.environ.get("SOLVERSCOUT_WORK", "/work"))
    temporary = work / ".result.pending"
    with temporary.open("xb") as stream:
        stream.write(payload)
    temporary.replace(work / "result.json")


def _reject(details: dict) -> None:
    # The current Docker supervisor exports this small object through its
    # normal result channel. The host never accepts it as a solve result.
    _write(json.dumps({ERROR_FIELD: details, "artifacts": []}).encode("utf-8"))
    raise ValueError("SolverScout rejected result.json; see the structured tool error")


def emit_result(*, summary, proposed_problem=None, candidates=_UNSET, artifacts=_UNSET, claims=_UNSET,
                structured_candidates=_UNSET, solver_metadata=_UNSET) -> None:
    """Atomically emit the result or a structured error for a malformed payload."""
    files = [] if artifacts is _UNSET else artifacts
    if _executable is not None or structured_candidates is not _UNSET or solver_metadata is not _UNSET:
        if proposed_problem is not None:
            _reject(executable_issue(("proposed_problem",), "supported result field", proposed_problem,
                                     "EXECUTABLE_MODEL_REPLACEMENT_FORBIDDEN"))
        if candidates is not _UNSET or claims is not _UNSET or structured_candidates is _UNSET:
            _reject(executable_issue(("candidates",), STRUCTURED_RESULT, candidates, "INVALID_STRUCTURED_SOLUTION"))
        result = {"schema_version": STRUCTURED_RESULT, "summary": summary,
                  "candidates": structured_candidates, "artifacts": files}
        if solver_metadata is not _UNSET:
            result["solver_metadata"] = solver_metadata
        if details := structured_result_issue(result, _executable):
            _reject(details)
    else:
        result = {
            "summary": summary, "proposed_problem": proposed_problem,
            "candidates": [] if candidates is _UNSET else candidates, "artifacts": files,
            "claims": {"optimality": "unknown"} if claims is _UNSET else claims,
        }
        allowed = input_files.keys() | _context.get("artifacts", {}).keys()
        if details := result_issue(result, allowed):
            _reject(details)
    try:
        data = json_body(result)
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        _reject(issue(("result.json",), "JSON object", "object", "invalid_value"))
    if len(data) > MAX_RESULT:
        _reject(issue(("result.json",), "size within contract limits", "object", "size_limit"))
    _write(data)


def _record_observations() -> None:
    """Record the helper's observed evaluator calls, never a complete FE count."""
    work = Path(os.environ.get("SOLVERSCOUT_WORK", "/work"))
    target = work / OBSERVATIONS_FILE
    prior = 0
    seconds = 0.0
    try:
        with target.open("rb") as stream:
            record = json.loads(stream.read(128))
        value = record.get("observed_evaluator_calls")
        if type(value) is int and 0 <= value <= (1 << 53):
            prior = value
        seconds = record.get("evaluator_seconds", 0.0)
        if type(seconds) not in (int, float) or _number(seconds, ()) or seconds < 0:
            seconds = 0.0
    except (OSError, ValueError, AttributeError):
        pass
    temporary = target.with_suffix(".pending")
    try:
        temporary.write_bytes(json_body({"observed_evaluator_calls": prior + _observed_calls,
                                         "evaluator_seconds": seconds + _evaluator_seconds}))
        temporary.replace(target)
    except OSError:
        pass


if _executable is not None and _executable["mode"] in {"solve", "evaluator"}:
    atexit.register(_record_observations)


def evaluate(solution) -> dict:
    """Evaluate under the frozen problem, data, and seed in this process."""
    global _evaluator, _observed_calls, _evaluator_seconds
    if _executable is None or _executable["mode"] not in {"solve", "evaluator"}:
        raise ValueError("evaluate requires a registered executable problem")
    if details := solution_issue(solution, _executable["solution_schema"]):
        _reject(details)
    ctx = {"input_files": _InputFiles(input_files), "parameters": deepcopy(_executable["parameters"]),
           "seed": _executable["evaluator_seed"], "model": dict(_executable["model"])}
    _observed_calls += 1
    started = monotonic()
    try:
        if _evaluator is None:
            evaluator_path = Path(__file__).with_name("evaluator.py")
            _evaluator = runpy.run_path(str(evaluator_path))["evaluate"]
        value = _evaluator(deepcopy(solution), ctx)
    finally:
        _evaluator_seconds += monotonic() - started
    if details := evaluation_issue(value, _executable):
        _reject(details)
    return value


def _emit_verification() -> None:
    solution = _executable["solution"]
    if _executable["mode"] == "evaluator":
        value = evaluate(solution)
    else:
        checker = runpy.run_path(str(Path(__file__).with_name("registered_checker.py")))
        try:
            value = checker["evaluate_registered_checker"](
                _executable["checker_id"], solution, Path(input_files[_executable["checker_alias"]]),
            )
        except checker["CheckerError"] as exc:
            code = ("INVALID_STRUCTURED_SOLUTION" if exc.code == "INVALID_STRUCTURED_SOLUTION"
                    else "CHECKER_MODEL_INCOMPATIBLE")
            expected = ("solution matching the registered JSON schema" if code == "INVALID_STRUCTURED_SOLUTION"
                        else "registered check names")
            path = exc.field_path.strip("/").split("/")
            _reject(executable_issue(path, expected, solution, code,
                                     allowed_fields=schema_field_names(_executable["solution_schema"])))
        if details := evaluation_issue(value, _executable):
            _reject(details)
    _write(json_body({"schema_version": VERIFICATION_RESULT, "evaluation": value, "artifacts": []}))
