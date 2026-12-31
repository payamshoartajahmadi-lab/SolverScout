"""A bounded, binary64 interpreter and affine compiler for agent problems."""

from __future__ import annotations

import ast
import io
import math
import operator
import tokenize
from dataclasses import dataclass

from pydantic_core import PydanticCustomError

from p_mc_optimizer.problems.dsl import CONSTANTS, FUNCTIONS, RESERVED_NAMES


MAX_EXPRESSION_LENGTH = 65_536
MAX_EXPRESSION_DEPTH = 64
MAX_PROBLEM_NODES = 100_000
MAX_SAFE_INTEGER = 2**53 - 1
_UNARY = {ast.UAdd: operator.pos, ast.USub: operator.neg}
_BINARY = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul,
           ast.Div: operator.truediv, ast.Pow: math.pow}


class NumericError(ValueError):
    def __init__(self, code: str, message: str, **details):
        super().__init__(message)
        self.code = code
        self.details = details


def _invalid(message="ساختار عبارت عددی پشتیبانی نمی‌شود.", **details):
    return NumericError("INVALID_EXPRESSION", message, **details)


def number(value: object) -> float:
    if type(value) not in (float, int):
        raise NumericError("NONFINITE_NUMBER", "یک عدد حقیقی متناهی لازم است.")
    if isinstance(value, int) and abs(value) > MAX_SAFE_INTEGER:
        raise NumericError("NUMERIC_RANGE_UNSUPPORTED", "مقدار صحیح از بازهٔ دقیق float64 خارج است.")
    result = float(value)
    if not math.isfinite(result):
        raise NumericError("NONFINITE_NUMBER", "یک عدد حقیقی متناهی لازم است.")
    return result + 0.0


def pydantic_error(error: NumericError) -> PydanticCustomError:
    return PydanticCustomError(error.code, str(error), error.details)


def _checked(value: float) -> float:
    if not math.isfinite(value):
        raise ArithmeticError("Nonfinite intermediate result")
    return value


@dataclass(frozen=True)
class Expression:
    name: str
    tree: tuple

    def evaluate(self, point: dict[str, float]) -> float:
        try:
            return _evaluate(self.tree, point)
        except (ArithmeticError, ValueError) as exc:
            raise NumericError(
                "EXPRESSION_DOMAIN_ERROR", "عبارت در این نقطه مقدار متناهی تولید نکرد.",
                expression=self.name, point=point, reason=type(exc).__name__,
            ) from None

    def affine(self) -> tuple[float, dict[str, float]]:
        try:
            return _affine(self.tree)
        except (ArithmeticError, ValueError) as exc:
            if isinstance(exc, NumericError):
                raise
            raise NumericError(
                "EXPRESSION_DOMAIN_ERROR", "ضریب ثابت عبارت خطی متناهی نیست.",
                expression=self.name, point={}, reason=type(exc).__name__,
            ) from None

    def smooth(self, bounds: dict[str, tuple[float | None, float | None]]) -> bool:
        """Conservative structural certificate of differentiability on the stated domain."""
        try:
            self.affine()
        except NumericError as error:
            if error.code != "UNSUPPORTED_PROBLEM_CAPABILITY":
                return False
        else:
            return True
        return _smooth(self.tree, bounds)


def compile_expression(
    text: str, name: str, variables: set[str], parameters: dict, remaining_nodes: int
) -> tuple[Expression, int, set[str]]:
    if not text.strip() or len(text) > MAX_EXPRESSION_LENGTH:
        raise _invalid("طول عبارت عددی خارج از دامنه است.", expression=name)
    wrapped = "(\n" + text.strip() + "\n)"
    try:
        for token in tokenize.generate_tokens(io.StringIO(wrapped).readline):
            if token.type == tokenize.OP and token.string == "^":
                raise _invalid("عملگر ^ در عبارت مجاز نیست. برای توان از ** استفاده کن.",
                               expression=name, expected="**", received="^",
                               repair_hint="توان را با ** بنویس، مثلاً x**2. عبارت را با همان معنا دوباره بفرست.")
            if token.type == tokenize.COMMENT or (token.type == tokenize.NAME and not token.string.isascii()):
                raise _invalid(expression=name)
        tree = ast.parse(wrapped, mode="eval")
    except (SyntaxError, tokenize.TokenError, RecursionError, UnicodeError):
        raise _invalid(expression=name) from None

    pending = [(tree, 1)]
    count = 0
    while pending:
        node, depth = pending.pop()
        count += 1
        if depth > MAX_EXPRESSION_DEPTH or count > remaining_nodes:
            raise _invalid("عمق یا شمار گره‌های عبارت از سقف مدل بیشتر است.", expression=name)
        pending.extend((child, depth + 1) for child in ast.iter_child_nodes(node))
    unresolved: set[str] = set()
    compiled = _compile(tree.body, variables, parameters, unresolved)
    return Expression(name, compiled), remaining_nodes - count, unresolved


def _parameter_index(node, parameters, variables, unresolved):
    path = []
    while isinstance(node, ast.Subscript):
        index = node.slice
        if not isinstance(index, ast.Constant) or type(index.value) is not int or index.value < 0:
            raise _invalid("فقط اندیس صحیح ثابت و نامنفی مجاز است.")
        path.append(index.value)
        node = node.value
    if not isinstance(node, ast.Name):
        raise _invalid("فقط پارامترهای برداری و ماتریسی اندیس می‌پذیرند.")
    if node.id not in parameters:
        if node.id in variables or node.id in RESERVED_NAMES:
            raise _invalid("فقط پارامترهای برداری و ماتریسی اندیس می‌پذیرند.")
        unresolved.add(node.id)
        return ("literal", 0.0)
    value = parameters[node.id]
    for index in reversed(path):
        if not isinstance(value, list) or index >= len(value):
            raise NumericError("PARAMETER_INDEX_OUT_OF_RANGE", "اندیس پارامتر خارج از دامنه است.", parameter=node.id)
        value = value[index]
    if isinstance(value, list):
        raise _invalid("عبارت باید به یک عضو عددی پارامتر اشاره کند.", parameter=node.id)
    return ("literal", value)


def _compile(node, variables, parameters, unresolved):
    if isinstance(node, ast.Constant):
        return ("literal", number(node.value))
    if isinstance(node, ast.Name):
        if node.id in variables:
            return ("variable", node.id)
        if node.id in CONSTANTS:
            return ("literal", CONSTANTS[node.id])
        if node.id not in parameters:
            unresolved.add(node.id)
            return ("literal", 0.0)
        value = parameters[node.id]
        if isinstance(value, list):
            raise _invalid("پارامتر آرایه‌ای باید با اندیس خوانده شود.", parameter=node.id)
        return ("literal", value)
    if isinstance(node, ast.Subscript):
        return _parameter_index(node, parameters, variables, unresolved)
    if isinstance(node, ast.UnaryOp) and type(node.op) in _UNARY:
        return ("unary", type(node.op), _compile(node.operand, variables, parameters, unresolved))
    if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
        return ("binary", type(node.op), _compile(node.left, variables, parameters, unresolved),
                _compile(node.right, variables, parameters, unresolved))
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in FUNCTIONS:
        name = node.func.id
        arity_valid = len(node.args) >= 2 if name in {"min", "max"} else len(node.args) == 1
        if not arity_valid or node.keywords:
            raise _invalid("تعداد یا نوع آرگومان تابع مجاز نیست.", function=name)
        return ("call", name, tuple(_compile(child, variables, parameters, unresolved) for child in node.args))
    raise _invalid()


def _evaluate(tree, point):
    kind, operand, *children = tree
    if kind == "literal":
        return operand
    if kind == "variable":
        return point[operand]
    if kind == "unary":
        return _checked(_UNARY[operand](_evaluate(children[0], point)))
    if kind == "binary":
        return _checked(_BINARY[operand](*(_evaluate(child, point) for child in children)))
    return _checked(FUNCTIONS[operand](*(_evaluate(child, point) for child in children[0])))


def _scale(form, factor):
    constant, coefficients = form
    return _checked(constant * factor), {
        name: _checked(value * factor) for name, value in coefficients.items()
    }


def difference(left, right):
    return _combine(left, right, -1.0)


def _combine(left, right, sign):
    constant = _checked(left[0] + sign * right[0])
    coeffs = left[1].copy()
    for name, value in right[1].items():
        coeffs[name] = _checked(coeffs.get(name, 0.0) + sign * value)
    return constant, {name: value for name, value in coeffs.items() if value != 0.0}


def _nonlinear():
    return NumericError("UNSUPPORTED_PROBLEM_CAPABILITY", "آداپتور خطی به عبارت affine نیاز دارد.")


def _affine(tree):
    kind, operand, *children = tree
    if kind == "literal":
        return operand, {}
    if kind == "variable":
        return 0.0, {operand: 1.0}
    if kind == "unary":
        return _scale(_affine(children[0]), -1 if operand is ast.USub else 1)
    if kind == "call":
        forms = [_affine(child) for child in children[0]]
        if any(coefficients for _, coefficients in forms):
            raise _nonlinear()
        return _checked(FUNCTIONS[operand](*(constant for constant, _ in forms))), {}

    left, right = map(_affine, children)
    # A syntactically nonlinear subtree is rejected even when algebraic
    # cancellation could disguise evaluation-domain restrictions.
    if operand is ast.Add:
        return _combine(left, right, 1.0)
    if operand is ast.Sub:
        return difference(left, right)
    if operand is ast.Mult:
        if left[1] and right[1]:
            raise _nonlinear()
        return _scale(right, left[0]) if not left[1] else _scale(left, right[0])
    if operand is ast.Div:
        if right[1] or right[0] == 0.0:
            raise _nonlinear()
        # Divide directly, avoiding an overflowing reciprocal for subnormals.
        return _checked(left[0] / right[0]), {
            name: _checked(value / right[0]) for name, value in left[1].items()
        }
    if left[1] or right[1]:
        raise _nonlinear()
    return _checked(math.pow(left[0], right[0])), {}


def _affine_interval(tree, bounds):
    """Bound the affine form without evaluating the objective at any point."""
    try:
        constant, coefficients = _affine(tree)
    except (ArithmeticError, ValueError):
        return None
    lower = upper = constant
    for name, coefficient in coefficients.items():
        if coefficient == 0:
            continue
        lo, hi = bounds[name]
        if coefficient < 0:
            lo, hi = hi, lo
        lower = lower + coefficient * lo if lo is not None else -math.inf
        upper = upper + coefficient * hi if hi is not None else math.inf
    # Unknown overflow/cancellation cannot establish a domain condition.
    if math.isnan(lower) or math.isnan(upper):
        return None
    return lower, upper


def _positive(tree, bounds):
    interval = _affine_interval(tree, bounds)
    return interval is not None and interval[0] > 0


def _nonzero(tree, bounds):
    interval = _affine_interval(tree, bounds)
    return interval is not None and (interval[0] > 0 or interval[1] < 0)


def _smooth(tree, bounds):
    kind, operand, *children = tree
    if kind in {"literal", "variable"}:
        return True
    if kind == "unary":
        return _smooth(children[0], bounds)
    if kind == "call":
        arguments = children[0]
        if not all(_smooth(child, bounds) for child in arguments):
            return False
        if operand in {"sin", "cos", "exp"}:
            return True
        if operand in {"sqrt", "log"}:
            return _positive(arguments[0], bounds)
        if operand == "abs":
            return _nonzero(arguments[0], bounds)
        # A constant expression is safe if its constant-domain analysis succeeds.
        interval = _affine_interval(tree, bounds)
        return interval is not None and interval[0] == interval[1] and math.isfinite(interval[0])
    left, right = children
    if not (_smooth(left, bounds) and _smooth(right, bounds)):
        return False
    if operand in {ast.Add, ast.Sub, ast.Mult}:
        return True
    if operand is ast.Div:
        return _nonzero(right, bounds)
    try:
        exponent, coefficients = _affine(right)
    except (ArithmeticError, ValueError):
        pass
    else:
        if not coefficients and float(exponent).is_integer():
            return exponent >= 0 or _nonzero(left, bounds)
    return _positive(left, bounds)
