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


def _constructor_body(constructor):
    try:
        return ast.parse(dedent(inspect.getsource(constructor))).body[0].body
    except (OSError, TypeError, SyntaxError, AttributeError) as exc:
        raise _invalid() from exc


def _direct_validators(body):
    kinds = {"check_int": int, "check_float": float, "check_bool": bool, "check_str": str}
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
            limits = ast.literal_eval(call.args[2]) if len(call.args) == 3 else None
        except (TypeError, ValueError, SyntaxError):
            # Constraints that depend on other settings belong to qualification.
            limits = None
        yield argument.id, kinds[validator.attr], limits


def _forwarded_parameters(body, constructor, parameters):
    """Follow explicit, unchanged arguments to an unconditional zero-argument super call."""
    forwarded = {}
    for index, statement in enumerate(body):
        for call in ast.walk(statement):
            if not (isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute)
                    and call.func.attr == "__init__"):
                continue
            used = {node.id for arg in (*call.args, *call.keywords) for node in ast.walk(arg)
                    if isinstance(node, ast.Name)} & parameters.keys()
            if not used:
                continue
            caller = call.func.value
            arguments = [*call.args, *(entry.value for entry in call.keywords)]
            transformed = any(
                node.id in used
                for arg in arguments if not isinstance(arg, ast.Name)
                for node in ast.walk(arg) if isinstance(node, ast.Name)
            )
            assigned = {node.id for prior in body[:index] for node in ast.walk(prior)
                        if isinstance(node, ast.Name) and isinstance(node.ctx, (ast.Store, ast.Del))}
            keyword_expansions = [arg.value for arg in call.keywords if arg.arg is None]
            if (forwarded or not isinstance(statement, ast.Expr) or statement.value is not call
                    or ast.unparse(caller) != "super()" or transformed or used & assigned
                    or any(isinstance(arg, ast.Starred) for arg in call.args)
                    or any(not isinstance(node, ast.Name) for node in keyword_expansions)):
                raise _invalid(parameters[min(used)])
            try:
                bound = inspect.signature(constructor).bind_partial(
                    None, *call.args, **{entry.arg: entry.value for entry in call.keywords if entry.arg},
                )
            except (TypeError, ValueError) as exc:
                raise _invalid(parameters[min(used)]) from exc
            forwarded = {name: parameters[value.id] for name, value in bound.arguments.items()
                         if isinstance(value, ast.Name) and value.id in parameters}
            if set(forwarded.values()) != {parameters[name] for name in used}:
                raise _invalid(parameters[min(used)])
    return forwarded


def _validator_bounds(cls, names):
    constructors = [base.__dict__["__init__"] for base in cls.__mro__ if "__init__" in base.__dict__]
    parameters = {name: name for name in names}
    bounds = {name: [] for name in names}
    for constructor, parent in zip(constructors, constructors[1:]):
        if not parameters:
            break
        body = _constructor_body(constructor)
        for name, expected, limits in _direct_validators(body):
            if name in parameters:
                bounds[parameters[name]].append((expected, limits))
        parameters = _forwarded_parameters(body, parent, parameters)
    if parameters:
        raise _invalid(next(iter(parameters.values())))
    return bounds


def _check_bound(name, value, expected, limits):
    if expected not in (int, float, str, bool, type(None)) or type(value) is not expected:
        raise _invalid(name)
    if expected in (int, float) and type(limits) in (list, tuple) and len(limits) == 2:
        low, high = limits
        inside = (low <= value <= high) if type(limits) is list else (low < value < high)
        if not inside:
            raise _invalid(name)
    if expected in (bool, str) and type(limits) in (list, tuple) and value not in limits:
        raise _invalid(name)


def registered_configuration(implementation_id, overrides):
    cls = _installed_classes(current_library_version()).get(implementation_id)
    if cls is None:
        raise _invalid()
    try:
        fields = inspect.signature(cls).parameters
    except (TypeError, ValueError) as exc:
        raise _invalid() from exc
    bounds = _validator_bounds(cls, overrides)
    annotations = {"int": int, "float": float, "bool": bool, "str": str}
    for name, value in overrides.items():
        if name not in fields or not _scalar(value):
            raise _invalid(name)
        parameter = fields[name]
        expected = annotations.get(parameter.annotation, parameter.annotation)
        if expected is inspect.Parameter.empty and parameter.default is not inspect.Parameter.empty:
            expected = type(parameter.default)
        for expected_type, limits in bounds[name] or [(expected, None)]:
            _check_bound(name, value, expected_type, limits)
    config = resolve_configuration(implementation_id, overrides)
    if config is None:
        raise _invalid()
    return config
