"""Structured mathematical model independent of ProblemInput 1.0."""

from __future__ import annotations

import json
import math
from typing import Annotated, Literal

from pydantic import BeforeValidator, Field, PrivateAttr, model_validator
from pydantic_core import PydanticCustomError

from p_mc_optimizer.domain.base import ContractModel
from p_mc_optimizer.problems.dsl import RESERVED_NAMES

from .expressions import (
    MAX_EXPRESSION_LENGTH, MAX_PROBLEM_NODES, MAX_SAFE_INTEGER,
    Expression, NumericError, compile_expression, number, pydantic_error,
)


MAX_PROBLEM_BYTES = 2 * 1024 * 1024
MAX_VARIABLES = 2000
MAX_CONSTRAINTS = 10_000
MAX_OBJECTIVES = 8
Name = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")]
ExpressionText = Annotated[str, Field(min_length=1, max_length=MAX_EXPRESSION_LENGTH)]


def _number(value):
    try:
        return number(value)
    except NumericError as error:
        raise pydantic_error(error) from None


Real = Annotated[float, BeforeValidator(_number, json_schema_input_type=float)]
Nonnegative = Annotated[Real, Field(ge=0)]


class Tolerances(ContractModel):
    objective_atol: Nonnegative = 1e-8
    objective_rtol: Nonnegative = 1e-8
    constraint_atol: Nonnegative = 1e-8
    constraint_rtol: Nonnegative = 1e-8
    integrality_atol: Nonnegative = 1e-8


class AgentVariable(ContractModel):
    name: Name
    label_fa: str | None = None
    type: Literal["real", "integer", "binary"]
    lower: Real | None = None
    upper: Real | None = None

    @model_validator(mode="after")
    def normalize_domain(self):
        lower, upper = self.lower, self.upper
        if self.type == "binary":
            lower = 0.0 if lower is None else lower
            upper = 1.0 if upper is None else upper
            if lower < 0 or upper > 1:
                raise PydanticCustomError("INVALID_BINARY_BOUNDS", "کران متغیر دودویی باید در بازهٔ صفر تا یک باشد.")
            object.__setattr__(self, "lower", lower)
            object.__setattr__(self, "upper", upper)
        if lower is not None and upper is not None and lower > upper:
            raise PydanticCustomError("INVALID_VARIABLE_BOUNDS", "کران پایین از کران بالا بزرگ‌تر است.")
        if self.type != "real":
            if any(bound is not None and abs(bound) > MAX_SAFE_INTEGER for bound in (lower, upper)):
                raise PydanticCustomError("NUMERIC_RANGE_UNSUPPORTED", "کران صحیح از بازهٔ دقیق float64 خارج است.")
            if lower is not None and upper is not None and math.ceil(lower) > math.floor(upper):
                raise PydanticCustomError("EMPTY_INTEGER_DOMAIN", "هیچ عدد صحیحی در این بازه وجود ندارد.")
        return self


class AgentObjective(ContractModel):
    name: Name
    sense: Literal["minimize", "maximize"]
    expression: ExpressionText


class AgentConstraint(ContractModel):
    name: Name
    lhs: ExpressionText
    relation: Literal["le", "eq", "ge"]
    rhs: ExpressionText


class AgentProblem(ContractModel):
    schema_version: Literal["agent.problem/1"] = "agent.problem/1"
    title: str = ""
    variables: Annotated[list[AgentVariable], Field(min_length=1, max_length=MAX_VARIABLES)]
    parameters: dict[Name, Real | list[Real] | list[list[Real]]] = Field(default_factory=dict)
    objectives: Annotated[list[AgentObjective], Field(min_length=1, max_length=MAX_OBJECTIVES)]
    constraints: Annotated[list[AgentConstraint], Field(max_length=MAX_CONSTRAINTS)] = Field(default_factory=list)
    data_refs: list[str] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)
    deterministic: bool = True
    tolerances: Tolerances = Field(default_factory=Tolerances)
    _objective_expressions: tuple[Expression, ...] = PrivateAttr()
    _constraint_expressions: tuple[tuple[Expression, Expression], ...] = PrivateAttr()

    @model_validator(mode="before")
    @classmethod
    def check_payload_size(cls, value):
        if isinstance(value, dict):
            try:
                content = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            except (TypeError, ValueError, OverflowError, RecursionError, UnicodeError):
                raise PydanticCustomError("INVALID_PROBLEM_JSON", "مدل باید JSON متناهی و معتبر باشد.") from None
            if len(content.encode("utf-8")) > MAX_PROBLEM_BYTES:
                raise PydanticCustomError("PROBLEM_SIZE_LIMIT", "مدل از سقف دو MiB بزرگ‌تر است.")
        return value

    @model_validator(mode="after")
    def validate_and_compile(self):
        names = {v.name for v in self.variables}
        if len(names) != len(self.variables) or names & self.parameters.keys() or (names | self.parameters.keys()) & RESERVED_NAMES:
            raise PydanticCustomError("SYMBOL_NAME_CONFLICT", "نام نمادها باید یکتا و غیررزروشده باشد.")
        for items in (self.objectives, self.constraints):
            if len({item.name for item in items}) != len(items):
                raise PydanticCustomError("DUPLICATE_MODEL_NAME", "نام هدف‌ها و نام قیدها باید یکتا باشد.")
        for parameter, value in self.parameters.items():
            if isinstance(value, list) and value and isinstance(value[0], list):
                if any(len(row) != len(value[0]) for row in value):
                    raise PydanticCustomError("INVALID_PARAMETER_SHAPE", "ماتریس پارامتر باید مستطیلی باشد.", {"parameter": parameter})
        remaining = MAX_PROBLEM_NODES
        unresolved: set[str] = set()

        def compile_named(text, name, field_path):
            nonlocal remaining
            try:
                expression, remaining, missing = compile_expression(text, name, names, self.parameters, remaining)
            except NumericError as error:
                error.details.setdefault("expression", name)
                error.details["field_path"] = f"problem.{field_path}"
                raise pydantic_error(error) from None
            unresolved.update(missing)
            return expression

        self._objective_expressions = tuple(
            compile_named(objective.expression, objective.name, f"objectives.{i}.expression")
            for i, objective in enumerate(self.objectives)
        )
        self._constraint_expressions = tuple(
            (compile_named(constraint.lhs, f"{constraint.name}.lhs", f"constraints.{i}.lhs"),
             compile_named(constraint.rhs, f"{constraint.name}.rhs", f"constraints.{i}.rhs"))
            for i, constraint in enumerate(self.constraints)
        )
        if unresolved:
            raise PydanticCustomError("UNRESOLVED_SYMBOL", "مدل نمادهای تعریف‌نشده دارد.", {"symbols": sorted(unresolved)})
        return self

    @property
    def objective_expressions(self):
        return self._objective_expressions

    @property
    def constraint_expressions(self):
        return self._constraint_expressions
