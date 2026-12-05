"""Small input and result helper staged alongside each Python invocation.

This module uses only the standard library. The host still validates the
result even when a script chooses to write result.json directly.
"""
from __future__ import annotations

import json
import math
import os
from pathlib import Path, PurePosixPath

MIB = 1024 * 1024
MAX_RESULT = 4 * MIB
ERROR_FIELD = "__solverscout_result_error__"
ARTIFACT_MEDIA = {
    ".json": "application/json", ".csv": "text/csv", ".tsv": "text/tab-separated-values",
    ".txt": "text/plain", ".md": "text/markdown", ".png": "image/png",
}
KNOWN_FIELDS = frozenset({
    "result", "summary", "proposed_problem", "candidates", "values", "reported_objective_values",
    "artifacts", "claims", "optimality", "feasible", "data_refs", "path", "media_type", "title",
    "input_files", "result.json", "protocol", "returncode", "errors", "content_b64",
    "stdout_b64", "stderr_b64", "stdout_truncated", "stderr_truncated",
})
EXPECTED = frozenset({
    "object", "object or null", "array", "array or null", "string", "boolean or null", "boolean",
    "finite number", "integer", "JSON object", "unique relative artifact path", "approved media type for path",
    "invocation input alias or artifact reference", "required field", "supported result field",
    "size within contract limits", "UTF-8 result.json", "valid result.json", "valid export protocol",
    "binary content within contract limits",
})
VALID_TYPES = frozenset({"object", "array", "string", "boolean", "number", "null", "missing", "other"})
ISSUES = frozenset({
    "type_mismatch", "missing_field", "unexpected_field", "size_limit", "invalid_value",
    "unknown_alias", "missing_result_file", "invalid_result_file", "invalid_export",
})


def type_name(value) -> str:
    return {dict: "object", list: "array", str: "string", bool: "boolean",
            int: "number", float: "number", type(None): "null"}.get(type(value), "other")


def field_path(items) -> list:
    return [item if (type(item) is int and 0 <= item <= 10_000
                     or isinstance(item, str) and item in KNOWN_FIELDS) else "<key>"
            for item in list(items)[:12]]


def issue(path, expected, actual_type, reason="type_mismatch") -> dict:
    return {"field_path": field_path(path), "expected": expected,
            "actual_type": actual_type, "issue": reason}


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
        return json.loads(stream.read(2 * MIB + 256 * 1024))


# Loading the staged helper with runpy defines these names. A host import
# only uses the validation vocabulary and never opens an invocation.
_context = _load_context() if Path(__file__).name == "solverscout_runtime.py" else {}


class _InputFiles(dict):
    def __missing__(self, alias):
        _reject(issue(("input_files",), "invocation input alias or artifact reference",
                      type_name(alias), "unknown_alias"))


input_files = _InputFiles(_context.get("input_files", {}))
_UNSET = object()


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


def emit_result(*, summary, proposed_problem=None, candidates=_UNSET, artifacts=_UNSET, claims=_UNSET) -> None:
    """Atomically emit the result or a structured error for a malformed payload."""
    result = {
        "summary": summary, "proposed_problem": proposed_problem,
        "candidates": [] if candidates is _UNSET else candidates,
        "artifacts": [] if artifacts is _UNSET else artifacts,
        "claims": {"optimality": "unknown"} if claims is _UNSET else claims,
    }
    allowed = input_files.keys() | _context.get("artifacts", {}).keys()
    if details := result_issue(result, allowed):
        _reject(details)
    try:
        data = json.dumps(result, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, TypeError, UnicodeError, RecursionError, OverflowError):
        _reject(issue(("result.json",), "JSON object", "object", "invalid_value"))
    if len(data) > MAX_RESULT:
        _reject(issue(("result.json",), "size within contract limits", "object", "size_limit"))
    _write(data)
