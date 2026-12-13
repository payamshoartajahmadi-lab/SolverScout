"""Validate explicit overrides against the installed constructor without calling it."""

from __future__ import annotations

import ast
import inspect
from textwrap import dedent

from p_mc_optimizer.catalog.adapter import (
    _installed_classes, _scalar, current_library_version, resolve_configuration,
)
from p_mc_optimizer.domain.models import DomainError


def _invalid(name=None):
    detail = f" ({name})" if name else ""
    return DomainError("CATALOG_CONFIGURATION_INVALID", f"پارامتر یا قرارداد سازنده معتبر نیست{detail}.")


def _validator_bounds(cls):
    """Read only literal bounds on direct calls to the package's validators."""
    kinds = {"check_int": int, "check_float": float, "check_bool": bool, "check_str": str}
    try:
        body = ast.parse(dedent(inspect.getsource(cls.__init__))).body[0].body
    except (OSError, TypeError, SyntaxError, AttributeError):
        return {}
    bounds = {}
    for statement in body:
        call = getattr(statement, "value", None)
        if not isinstance(call, ast.Call) or len(call.args) < 2:
            continue
        validator = call.func
        argument = call.args[1]
        if (not isinstance(validator, ast.Attribute) or validator.attr not in kinds
                or ast.unparse(validator.value) != "self.validator" or not isinstance(argument, ast.Name)):
            continue
        try:
            bounds[argument.id] = (
                kinds[validator.attr], ast.literal_eval(call.args[2]) if len(call.args) == 3 else None,
            )
        except (TypeError, ValueError, SyntaxError):
            # Constraints that depend on other settings belong to qualification.
            bounds[argument.id] = (kinds[validator.attr], None)
    return bounds


def registered_configuration(implementation_id, overrides):
    cls = _installed_classes(current_library_version()).get(implementation_id)
    if cls is None:
        raise _invalid()
    try:
        fields = inspect.signature(cls).parameters
    except (TypeError, ValueError) as exc:
        raise _invalid() from exc
    bounds = _validator_bounds(cls)
    annotations = {"int": int, "float": float, "bool": bool, "str": str}
    for name, value in overrides.items():
        if name not in fields or not _scalar(value):
            raise _invalid(name)
        parameter = fields[name]
        expected = annotations.get(parameter.annotation, parameter.annotation)
        if expected is inspect.Parameter.empty and parameter.default is not inspect.Parameter.empty:
            expected = type(parameter.default)
        expected, limits = bounds.get(name, (expected, None))
        if expected not in (int, float, str, bool, type(None)) or type(value) is not expected:
            raise _invalid(name)
        if expected in (int, float) and type(limits) in (list, tuple) and len(limits) == 2:
            low, high = limits
            inside = (low <= value <= high) if type(limits) is list else (low < value < high)
            if not inside:
                raise _invalid(name)
        if expected in (bool, str) and type(limits) in (list, tuple) and value not in limits:
            raise _invalid(name)
    config = resolve_configuration(implementation_id, overrides)
    if config is None:
        raise _invalid()
    return config
