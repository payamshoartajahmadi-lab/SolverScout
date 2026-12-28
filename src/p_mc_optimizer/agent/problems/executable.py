"""Host contract for executable formulations and their structured solutions."""

import ast
from hashlib import sha256
import json
from typing import Annotated, Any, Literal

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError
from pydantic import Field, field_validator, model_validator
from pydantic_core import PydanticCustomError

from p_mc_optimizer.domain.base import ContractModel

EXECUTABLE_SCHEMA_VERSION = "agent.executable_problem/1"
MAX_PROBLEM_BYTES = 2 * 1024 * 1024
MAX_SOLUTION_BYTES = 1024 * 1024
MAX_SCHEMA_BYTES = 64 * 1024
MAX_JSON_DEPTH = 12
SCHEMA_KEYWORDS = {
    "type", "properties", "required", "additionalProperties", "items", "minItems", "maxItems",
    "enum", "const", "minimum", "maximum", "minLength", "maxLength", "description", "title",
}
SCHEMA_TYPES = {"object", "array", "string", "number", "integer", "boolean", "null"}
HASH_FIELDS = ("problem", "input_bindings", "source_bindings", "checker_binding", "tolerances", "evaluator_seed")

Name = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$", max_length=80)]
Reference = Annotated[str, Field(min_length=1, max_length=160)]


class ExecutableValidationError(ValueError):
    def __init__(self, code, message_fa, field_path, expected):
        super().__init__(message_fa)
        self.code = code
        self.message_fa = message_fa
        self.details = {"field_path": field_path, "expected": expected}


def _check_json(value, *, depth_limit=None, depth=1):
    if depth_limit is not None and depth > depth_limit:
        raise ValueError("JSON depth exceeds the permitted maximum")
    if isinstance(value, dict):
        if any(type(key) is not str for key in value):
            raise ValueError("JSON object keys must be strings")
        children = value.values()
    elif isinstance(value, list):
        children = value
    elif value is None or type(value) in {str, bool, int, float}:
        return
    else:
        raise ValueError("Value is not a JSON type")
    for child in children:
        _check_json(child, depth_limit=depth_limit, depth=depth + 1)


def canonical_json(value, *, max_depth=None):
    _check_json(value, depth_limit=max_depth)
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def executable_problem_sha256(record):
    return sha256(canonical_json({key: record[key] for key in HASH_FIELDS})).hexdigest()


def is_executable(record):
    return bool(record and record.get("problem", {}).get("schema_version") == EXECUTABLE_SCHEMA_VERSION)


def normalize_python(code):
    return code.replace("\r\n", "\n").replace("\r", "\n")


def _bounded_json(value, *, bytes_limit, code, path, max_depth=None):
    expected = f"finite JSON, at most {bytes_limit} UTF-8 bytes"
    if max_depth is not None:
        expected += f" and {max_depth} levels"
    try:
        if len(canonical_json(value, max_depth=max_depth)) <= bytes_limit:
            return
    except (ValueError, RecursionError, UnicodeError, OverflowError):
        pass
    raise ExecutableValidationError(code, "نوع، اندازه یا عمق دادهٔ JSON معتبر نیست.", path, expected)


def _schema_error(path, expected):
    return ExecutableValidationError("INVALID_SOLUTION_SCHEMA", "ساختار schema جواب معتبر نیست.", path, expected)


def _check_schema_node(schema, path, depth):
    if not isinstance(schema, dict) or depth > MAX_JSON_DEPTH:
        raise _schema_error(path, "schema object within 12 levels")
    leftovers = schema.keys() - SCHEMA_KEYWORDS
    if leftovers:
        raise _schema_error(f"{path}.{min(leftovers)}", "supported JSON Schema keyword")
    kind = schema.get("type")
    if not isinstance(kind, str) or kind not in SCHEMA_TYPES:
        raise _schema_error(f"{path}.type", sorted(SCHEMA_TYPES))
    if kind == "object":
        if schema.get("additionalProperties") is not False:
            raise _schema_error(f"{path}.additionalProperties", False)
        if not isinstance(schema.get("required"), list):
            raise _schema_error(f"{path}.required", "array of required property names")
        if "properties" not in schema:
            raise _schema_error(f"{path}.properties", "object of property schemas")
    if "additionalProperties" in schema and schema["additionalProperties"] is not False:
        raise _schema_error(f"{path}.additionalProperties", False)
    if "properties" in schema:
        properties = schema["properties"]
        if not isinstance(properties, dict) or len(properties) > 2000:
            raise _schema_error(f"{path}.properties", "object with at most 2000 property schemas")
        if kind == "object" and any(not isinstance(name, str) or name not in properties for name in schema["required"]):
            raise _schema_error(f"{path}.required", "array of declared property names")
        for name, child in properties.items():
            _check_schema_node(child, f"{path}.properties.{name}", depth + 1)
    if kind == "array":
        maximum = schema.get("maxItems")
        if type(maximum) is not int or not 0 <= maximum <= 10000:
            raise _schema_error(f"{path}.maxItems", "integer in [0, 10000]")
        if "items" not in schema:
            raise _schema_error(f"{path}.items", "item schema object")
    if "items" in schema:
        _check_schema_node(schema["items"], f"{path}.items", depth + 1)
    if kind == "string":
        maximum = schema.get("maxLength")
        if type(maximum) is not int or not 0 <= maximum <= 4000:
            raise _schema_error(f"{path}.maxLength", "integer in [0, 4000]")
    if "enum" in schema and (not isinstance(schema["enum"], list) or len(schema["enum"]) > 10000):
        raise _schema_error(f"{path}.enum", "array with at most 10000 allowed values")


def validate_solution_schema(schema):
    path = "problem.solution_schema"
    _bounded_json(schema, bytes_limit=MAX_SCHEMA_BYTES, code="INVALID_SOLUTION_SCHEMA", path=path)
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise _schema_error(f"{path}.type", "object")
    _check_schema_node(schema, path, 1)
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as error:
        location = ".".join(map(str, error.absolute_path))
        raise _schema_error(f"{path}.{location}" if location else path, error.message[:500]) from None


def validate_solution(solution, schema):
    code = "INVALID_STRUCTURED_SOLUTION"
    _bounded_json(solution, bytes_limit=MAX_SOLUTION_BYTES, max_depth=MAX_JSON_DEPTH, code=code, path="solution")
    error = next(Draft202012Validator(schema).iter_errors(solution), None)
    if error is not None:
        location = ".".join(map(str, error.absolute_path))
        expected = error.validator_value
        if isinstance(expected, list) and len(expected) > 20:
            expected = {"sample": expected[:20], "count": len(expected)}
        raise ExecutableValidationError(code, "جواب با schema مدل ثبت‌شده سازگار نیست.",
                                        f"solution.{location}" if location else "solution",
                                        {"keyword": error.validator, "value": expected})


def _contract_error(error):
    return PydanticCustomError(error.code, error.message_fa, error.details)


class ExecutableObjective(ContractModel):
    name: Name
    label_fa: str = Field(max_length=500)
    sense: Literal["minimize", "maximize"]
    unit: str | None = Field(None, max_length=80)


class ExecutableCheck(ContractModel):
    name: Name
    description_fa: str = Field(min_length=1, max_length=2000)

    @field_validator("description_fa")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Description cannot be blank")
        return value


class NumericCheck(ExecutableCheck):
    kind: Literal["numeric"]
    relation: Literal["le", "eq", "ge"]


class PredicateCheck(ExecutableCheck):
    kind: Literal["predicate"]


class Evaluator(ContractModel):
    language: Literal["python"]
    entrypoint: Literal["evaluate"]
    code: str = Field(min_length=1, max_length=64 * 1024)

    @field_validator("code")
    @classmethod
    def normalize_and_parse(cls, source):
        code = normalize_python(source)
        expected = "exactly one synchronous top-level function evaluate(solution, ctx)"
        try:
            if len(source.encode("utf-8")) > 64 * 1024:
                raise ValueError("UTF-8 limit exceeded")
            syntax = ast.parse(code)
        except (ValueError, SyntaxError, RecursionError) as error:
            details = {"field_path": "problem.evaluator.code", "expected": expected}
            if isinstance(error, SyntaxError):
                details.update(line=error.lineno, column=error.offset)
            raise PydanticCustomError("INVALID_EVALUATOR_SYNTAX", "کد ارزیاب Python از نظر نحوی معتبر نیست.", details) from None
        entrypoints = [node for node in syntax.body
                       if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == "evaluate"]
        if len(entrypoints) == 1 and isinstance(entrypoints[0], ast.FunctionDef):
            definition = entrypoints[0]
            args = definition.args
            if ([arg.arg for arg in (*args.posonlyargs, *args.args)] == ["solution", "ctx"]
                    and not (args.defaults or args.kwonlyargs or args.vararg or args.kwarg or definition.decorator_list)):
                return code
        raise PydanticCustomError("INVALID_EVALUATOR_ENTRYPOINT", "امضای تابع ارزیاب معتبر نیست.",
                                  {"field_path": "problem.evaluator.code", "expected": expected})


class ExecutableVerification(ContractModel):
    checker_id: Reference | None = None
    input_alias: Reference | None = None

    @model_validator(mode="after")
    def paired_checker(self):
        if (self.checker_id is None) != (self.input_alias is None):
            raise PydanticCustomError("INVALID_CHECKER_BINDING", "شناسهٔ بررسی‌کننده و alias ورودی باید با هم تعیین شوند.",
                                      {"field_path": "problem.verification", "expected": "both null or both supplied"})
        return self


class ExecutableProblem(ContractModel):
    schema_version: Literal["agent.executable_problem/1"]
    title: str = Field(min_length=1, max_length=200)
    statement_markdown: str = Field(min_length=1, max_length=12000)
    solution_schema: dict[str, Any]
    objectives: list[ExecutableObjective] = Field(min_length=1, max_length=1)
    checks: list[Annotated[NumericCheck | PredicateCheck, Field(discriminator="kind")]] = Field(max_length=10000)
    parameters: dict[str, Any] = Field(default_factory=dict)
    data_refs: list[Reference] = Field(default_factory=list, max_length=20)
    assumptions: list[Annotated[str, Field(max_length=1000)]] = Field(default_factory=list, max_length=20)
    deterministic: Literal[True]
    evaluator: Evaluator
    verification: ExecutableVerification = Field(default_factory=ExecutableVerification)
    source_refs: list[Reference] = Field(default_factory=list, max_length=20)

    @model_validator(mode="before")
    @classmethod
    def bound_payload(cls, value):
        if not isinstance(value, dict):
            return value
        if value.get("deterministic") is False:
            raise PydanticCustomError("EXECUTABLE_STOCHASTIC_NOT_IMPLEMENTED", "مدل اجرایی تصادفی پشتیبانی نمی‌شود.",
                                      {"field_path": "problem.deterministic", "expected": True})
        if "deterministic" in value and value["deterministic"] is not True:
            raise PydanticCustomError("INVALID_EXECUTABLE_DETERMINISM", "مقدار قطعی بودن مدل باید true باشد.",
                                      {"field_path": "problem.deterministic", "expected": True})
        if isinstance(value.get("objectives"), list) and len(value["objectives"]) > 1:
            raise PydanticCustomError("EXECUTABLE_MULTIOBJECTIVE_NOT_IMPLEMENTED", "مدل اجرایی چندهدفه پشتیبانی نمی‌شود.",
                                      {"field_path": "problem.objectives", "expected": "exactly one objective"})
        try:
            _bounded_json(value, bytes_limit=MAX_PROBLEM_BYTES, code="INVALID_EXECUTABLE_PROBLEM_JSON", path="problem")
        except ExecutableValidationError as error:
            raise _contract_error(error) from None
        return value

    @field_validator("title", "statement_markdown")
    @classmethod
    def nonblank(cls, value):
        if not value.strip():
            raise ValueError("Text cannot be blank")
        return value

    @field_validator("solution_schema")
    @classmethod
    def check_schema(cls, value):
        try:
            validate_solution_schema(value)
        except ExecutableValidationError as error:
            raise _contract_error(error) from None
        return value

    @field_validator("parameters")
    @classmethod
    def check_parameters(cls, value):
        try:
            _bounded_json(value, bytes_limit=256 * 1024, code="INVALID_EXECUTABLE_PARAMETERS", path="problem.parameters")
        except ExecutableValidationError as error:
            raise _contract_error(error) from None
        return value

    @field_validator("checks")
    @classmethod
    def unique_checks(cls, checks):
        if len({check.name for check in checks}) != len(checks):
            raise PydanticCustomError("DUPLICATE_MODEL_NAME", "نام کنترل‌ها باید یکتا باشد.",
                                      {"field_path": "problem.checks", "expected": "unique check names"})
        return checks
