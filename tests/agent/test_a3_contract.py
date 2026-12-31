"""A3 wire contract, before any eligibility, reservation or worker dispatch."""
import pytest
from pydantic import ValidationError

from p_mc_optimizer.agent.contracts import ComparisonRequest, RunSolver, tool_definitions


A, B = "card_" + "1" * 20, "card_" + "2" * 20
PAIR = {"card_refs": [A, B], "reason": "مقایسهٔ دو روش برای تابع چندقله‌ای",
        "evaluation_limit": 500, "time_limit_seconds": 10}
REQUEST = {"problem_ref": "p", "comparison": PAIR}


def _wire(**options):
    return {r["function"]["name"]: r["function"]["parameters"] for r in tool_definitions(**options)}


def test_opt_in_only_and_no_new_tool():
    ordinary = _wire()
    adaptive = _wire(execution_policy="adaptive_v1")
    fixed = _wire(execution_policy="adaptive_v1", fixed_method_requested=True)
    assert ordinary.keys() == fixed.keys() == adaptive.keys()
    for row in [ordinary, fixed]:
        assert "comparison" not in row["run_solver"]["properties"]
    obj = adaptive["run_solver"]["properties"]["comparison"]
    assert set(obj["required"]) == set(PAIR) and not obj["additionalProperties"]
    cards = obj["properties"]["card_refs"]
    assert cards["minItems"] == cards["maxItems"] == 2 and cards["uniqueItems"]
    assert obj["properties"]["schema_version"]["const"] == "agent.comparison/1"
    assert "adaptive_stage" in adaptive["run_solver"]["properties"]


def test_explicit_pair_is_not_a_worker_request():
    parsed = ComparisonRequest.model_validate(REQUEST | {"profile_ref": "ela"})
    assert parsed.comparison.schema_version == "agent.comparison/1"
    assert parsed.comparison.card_refs == [A, B] and parsed.profile_ref == "ela"
    with pytest.raises(ValidationError):
        RunSolver.model_validate(REQUEST | {"solver_id": "fake"})


@pytest.mark.parametrize("change", [
    {"card_refs": [A]}, {"card_refs": [B, B]}, {"card_refs": [A, B, A]},
    {"card_refs": [A, "DE"]}, {"reason": " \n"}, {"reason": "x" * 401},
    {"evaluation_limit": True}, {"evaluation_limit": 0}, {"evaluation_limit": 500.1},
    {"time_limit_seconds": -1}, {"time_limit_seconds": float("inf")}, {"time_limit_seconds": True},
    {"time_limit_seconds": 61},
    {"schema_version": "agent.comparison/2"}, {"seed": 1}, {"position": 2},
])
def test_invalid_pair(change):
    with pytest.raises(ValidationError):
        ComparisonRequest.model_validate(REQUEST | {"comparison": PAIR | change})


@pytest.mark.parametrize("missing", list(PAIR))
def test_all_pair_fields_required(missing):
    with pytest.raises(ValidationError):
        ComparisonRequest.model_validate(REQUEST | {"comparison": {k: v for k, v in PAIR.items() if k != missing}})


@pytest.mark.parametrize("injected", ["solver_id", "config_id", "card_ref", "adaptive_stage",
                                     "comparison_pair", "parameters", "evaluation_limit", "problem"])
def test_no_mixed_or_private_fields(injected):
    with pytest.raises(ValidationError):
        ComparisonRequest.model_validate(REQUEST | {injected: None})
