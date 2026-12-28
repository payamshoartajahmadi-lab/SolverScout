"""Explicit P7 opt-in across the normal form and native tool contract."""
import pytest
from pydantic import ValidationError
from streamlit.testing.v1 import AppTest

from p_mc_optimizer.agent.context import bounded_context
from p_mc_optimizer.agent.contracts import CreateJob, RunSolver, tool_definitions
from test_agent_workspace_ui import _button, _workspace


def solver_schema(**settings):
    return next(row["function"]["parameters"] for row in tool_definitions(**settings)
                if row["function"]["name"] == "run_solver")


def test_p7_default_and_fixed_method_keep_p5_tool_contract():
    assert CreateJob(message="test").execution_policy == "off"
    assert "adaptive_stage" not in RunSolver(problem_ref="model", solver_id="scipy.minimize.slsqp").model_dump()
    before = solver_schema()
    assert "adaptive_stage" not in before["properties"]
    assert "AdaptiveStage" not in before.get("$defs", {})
    assert solver_schema(execution_policy="adaptive_v1", fixed_method_requested=True) == before
    active = solver_schema(execution_policy="adaptive_v1")
    assert "adaptive_stage" in active["properties"]
    parsed = RunSolver.model_validate({"problem_ref": "model", "solver_id": "mealpy:de:OriginalDE",
                                       "adaptive_stage": {"phase": "main"}, "evaluation_limit": 50})
    assert parsed.adaptive_stage.basis == "explicit"
    with pytest.raises(ValidationError):
        RunSolver.model_validate({"problem_ref": "model", "solver_id": "mealpy:de:OriginalDE",
                                  "adaptive_stage": {"phase": "comparison"}})
    initial = bounded_context([], {}, 64000)
    fixed = bounded_context([], {"execution_policy": "adaptive_v1", "fixed_method_requested": True}, 64000)
    enabled = bounded_context([], {"execution_policy": "adaptive_v1"}, 64000)
    assert "adaptive_stage" not in initial[0]["content"]
    assert "روش ثابت" in fixed[0]["content"] and "source_candidate_ref" not in fixed[0]["content"]
    assert "source_candidate_ref" in enabled[0]["content"] and "P6 در حالت مشاهده" in enabled[0]["content"]


def test_p7_ui_submits_only_explicit_policy_and_user_budget():
    app = AppTest.from_function(_workspace).run()
    assert not app.exception
    app.text_area[0].input("مسئله با بودجهٔ محدود")
    next(box for box in app.checkbox if box.label == "اجرای تطبیقی در بودجهٔ ثابت").check()
    next(box for box in app.checkbox if box.label == "روش مشخص‌شده در درخواست من ثابت بماند").check()
    next(field for field in app.number_input if field.label == "سقف کل ارزیابی تابع").set_value(4321)
    next(field for field in app.number_input if field.label == "سقف کل زمان محاسبه (ثانیه)").set_value(111)
    _button(app, "شروع حل").click().run()
    assert not app.exception
    request, = app.session_state["submitted"]
    assert request["execution_policy"] == "adaptive_v1" and request["fixed_method_requested"] is True
    assert request["budget_overrides"] == {"objective_evaluations": 4321, "compute_seconds": 111}
