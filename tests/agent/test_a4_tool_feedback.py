"""Real tool loop, mocked provider. No rejected proposal may be executed or rewritten."""
import json
from copy import deepcopy

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.application.errors import ApiError
from test_dynamic_formulation import formulation
from test_engine import QUADRATIC, checked, reply, result_of, setup, start, tool


def _stop():
    return reply(content={"kind": "final", "answer_type": "partial_result", "answer_markdown": "بدون حل."})


def _reject(*_):
    # A campaign can intentionally suppress Pydantic errors in its own log.
    raise ValueError("PRIVATE_GUARD_DIAGNOSTIC")


@pytest.mark.parametrize("guarded", [False, True])
@pytest.mark.parametrize("field", ["objectives.0.expression", "constraints.0.rhs"])
def test_invalid_power_reaches_next_request_and_can_be_corrected(tmp_path, guarded, field):
    original = deepcopy(QUADRATIC)
    original["constraints"] = [{"name": "c", "lhs": "x", "relation": "le", "rhs": "8"}]
    original[field.split(".")[0]][0][field.split(".")[-1]] = "x^2+1"
    corrected = deepcopy(original)
    corrected[field.split(".")[0]][0][field.split(".")[-1]] = "x**2+1"
    turns = []

    def model(body):
        turns.append(body)
        if len(turns) == 1:
            return reply(calls=[tool("bad", "register_problem", {"problem": original})])
        if len(turns) == 2:
            return reply(calls=[tool("fixed", "register_problem", {"problem": corrected})])
        return _stop()

    engine, client = setup(tmp_path, model)
    admitted = []

    def guard(job, name, args, usage):
        admitted.append(args)
        if len(admitted) == 1:
            _reject()

    if guarded:
        engine.campaign_tool_guard = guard
    job = start(client, "تابع را ثبت کن.")
    assert engine.run_one()
    bad = result_of(turns[1], "bad")
    assert bad["status"] == "rejected" and not bad["data"]
    error = bad["error"]
    assert error["code"] == "INVALID_EXPRESSION"
    details = error["details"]
    assert details["field_path"] == "problem." + field
    assert details["expected"] == "**" and details["received"] == "^"
    assert "**" in details["repair_hint"]
    assert "PRIVATE_GUARD_DIAGNOSTIC" not in json.dumps(error) and "x^2+1" not in json.dumps(error)
    assert result_of(turns[2], "fixed")["status"] == "succeeded"
    state = checked(client.get(f"/agent/jobs/{job}"))
    assert state["usage"]["known_objective_evaluations"] == 0
    assert state["usage"]["model_calls"] == 3 and state["usage"]["tool_invocations"] == 2
    assert [x["revision"] for x in state["workspace"]["formulations"]] == [1]
    if guarded:
        assert admitted == [{"problem": original}, {"problem": corrected}]


@pytest.mark.parametrize("guard_error,code", [
    (ValueError("PRIVATE_GUARD_DIAGNOSTIC"), "INVALID_TOOL_ARGUMENTS"),
    (ApiError(409, "CAMPAIGN_STOPPED", "توقف کمپین"), "CAMPAIGN_STOPPED"),
    (db.RefError("LIMIT_EXCEEDED", "سهم بیشتر است.", {"field_path": "evaluation_limit"}), "LIMIT_EXCEEDED"),
])
def test_valid_contract_cannot_bypass_guard_or_echo_exception(tmp_path, guard_error, code):
    turns = []

    def model(body):
        turns.append(body)
        if len(turns) == 1:
            return reply(calls=[tool("register", "register_problem", {"problem": QUADRATIC})])
        return _stop()

    def guard(*_):
        raise guard_error

    engine, client = setup(tmp_path, model)
    engine.campaign_tool_guard = guard
    job = start(client, "ثبت مدل")
    assert engine.run_one()
    error = result_of(turns[1], "register")["error"]
    assert error["code"] == code and "PRIVATE_GUARD_DIAGNOSTIC" not in json.dumps(error)
    if isinstance(guard_error, db.RefError):
        assert error["details"] == guard_error.details
    assert not checked(client.get(f"/agent/jobs/{job}"))["workspace"]["formulations"]


def test_power_diagnostic_before_formal_review_preserves_specific_repair(tmp_path):
    turns = []
    problem = {**QUADRATIC, "objectives": [{"name": "f", "sense": "minimize", "expression": "(x-1)^2"}]}

    def model(body):
        turns.append(body)
        if len(turns) == 1:
            return reply(calls=[tool("solver", "run_solver", {"problem": problem, "solver_id": "scipy.minimize.slsqp"})])
        return _stop()

    engine, client = setup(tmp_path, model)
    job = start(client, "بررسی صورت‌بندی", review_formulation=True)
    assert engine.run_one()
    error = result_of(turns[1], "solver")["error"]
    assert error["code"] == "INVALID_EXPRESSION" and "**" in error["details"]["repair_hint"]
    state = checked(client.get(f"/agent/jobs/{job}"))
    assert not state["review"]["pending"] and state["usage"]["known_objective_evaluations"] == 0


def test_campaign_executable_rejection_distinguishes_schema_from_invalid_syntax(tmp_path):
    turns = []

    def model(body):
        turns.append(body)
        if len(turns) == 1:
            return reply(calls=[tool("executable", "register_problem", {"problem": formulation()})])
        return _stop()

    def expression_only(*_):
        raise ValueError("PROBLEM_SCHEMA")

    engine, client = setup(tmp_path, model)
    engine.campaign_tool_guard = expression_only
    job = start(client, "فقط مدل عبارتی")
    assert engine.run_one()
    error = result_of(turns[1], "executable")["error"]
    assert error["code"] == "UNSUPPORTED_PROBLEM_REPRESENTATION"
    assert error["details"]["field_path"] == "problem.schema_version"
    assert error["details"]["expected"] == "agent.problem/1"
    assert error["details"]["received"] == "agent.executable_problem/1"
    assert "def evaluate" not in json.dumps(error)
    assert not checked(client.get(f"/agent/jobs/{job}"))["workspace"]["formulations"]
