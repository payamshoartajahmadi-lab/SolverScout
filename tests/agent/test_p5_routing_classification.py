"""Structural routing probes. No objective evaluation, solver or model dispatch."""

from copy import deepcopy
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from types import SimpleNamespace

import pytest

from p_mc_optimizer.agent import capabilities, routing
from p_mc_optimizer.agent.problems import scipy_solver, structured_solver
from p_mc_optimizer.agent.problems.checkers import ROUTING, checker_binding
from p_mc_optimizer.agent.problems.expressions import Expression, NumericError
from p_mc_optimizer.agent.problems.models import AgentProblem


FIXTURES = Path(__file__).parents[1] / "fixtures/agent_acceptance"
DE = "mealpy:evolutionary_based.DE:OriginalDE"


def problem(expression="3*x+2*y", *, kinds=("real", "real"), bounds=((None, None), (None, None)),
            constraints=(), parameters=None, sense="minimize"):
    return {"variables": [{"name": name, "type": kind, "lower": lower, "upper": upper}
                          for name, kind, (lower, upper) in zip(("x", "y"), kinds, bounds, strict=True)],
            "objectives": [{"name": "cost", "sense": sense, "expression": expression}],
            "constraints": list(constraints), "parameters": parameters or {}}


def card(identity, *, accounting="metered", version="1.16.3", **fields):
    return {"id": identity, "kind": "registered_solver", "version": version,
            "available": True, "reason_code": None, "evaluation_accounting": accounting,
            "parameter_schema": {"type": "object"}, "verification_support": ["expression"], **fields}


def standard_cards():
    return [card(scipy_solver.LP, accounting="unmetered"), card(scipy_solver.MILP, accounting="unmetered"),
            card(scipy_solver.SLSQP), {"id": "run_python", "kind": "tool", "version": "1",
                                     "available": True, "reason_code": None, "supports": {"executable_problem": True}}]


@pytest.fixture(autouse=True)
def no_evaluation(monkeypatch):
    monkeypatch.setattr(Expression, "evaluate", lambda *_: pytest.fail("classification evaluated the objective"))


@pytest.fixture
def healthy(monkeypatch):
    monkeypatch.setattr(routing, "registered_dependency_reason", lambda *_: None)


@pytest.mark.parametrize("kinds, family, method", [
    (("real", "real"), "linear", scipy_solver.LP), (("integer", "real"), "mixed_integer_linear", scipy_solver.MILP),
    (("binary", "integer"), "mixed_integer_linear", scipy_solver.MILP),
])
def test_affine_parameters_types_and_unbounded_variables_are_preserved(kinds, family, method, healthy):
    model = problem("c[0]*x + c[1]*y", kinds=kinds, parameters={"c": [3, 2]},
                    constraints=[{"name": "capacity", "lhs": "x+y", "relation": "le", "rhs": "4"}])
    original = deepcopy(model)
    route = routing.route_capabilities(model, standard_cards())
    assert route["family"] == family and route["recommended"]["solver_id"] == method
    assert route["evidence"]["affine_objectives"] == route["evidence"]["affine_constraints"] == 1
    assert route["evidence"]["finite_bound_count"] == (1 if "binary" in kinds else 0)
    assert model == original


def test_linear_goal_with_quadratic_constraint_excludes_both_linear_adapters(healthy):
    model = problem(constraints=[{"name": "circle", "lhs": "x*x+y*y", "relation": "le", "rhs": "4"}])
    route = routing.route_capabilities(model, standard_cards())
    assert route["family"] == "smooth_nonlinear" and route["recommended"]["solver_id"] == scipy_solver.SLSQP
    assert route["evidence"]["affine_objectives"] == 1 and route["evidence"]["affine_constraints"] == 0
    for solver in (scipy_solver.LP, scipy_solver.MILP):
        with pytest.raises(NumericError) as error:
            routing.dispatch_option(route, solver)
        assert error.value.code == "UNSUPPORTED_PROBLEM_CAPABILITY"


@pytest.mark.parametrize("expression, smooth", [("(x-3)**2+2", True), ("sin(x)*exp(y)", True),
    ("abs(x)+y", False), ("sqrt(x)+y", False), ("x/y", False), ("log(-1)+x", False), ("x/(y+20)", True)])
def test_smoothness_requires_structural_domain_evidence(expression, smooth):
    model = AgentProblem.model_validate(problem(expression, bounds=((-10, 10), (-10, 10))))
    result = routing.classify_problem(model)
    assert result["evidence"]["smoothness_established"] is smooth
    assert scipy_solver.compatibility(model, scipy_solver.SLSQP) == (None if smooth else "SMOOTHNESS_NOT_ESTABLISHED")


def test_explicit_global_intent_filters_local_and_unmetered_routes(healthy):
    model = problem("x*y", bounds=((-1, 1), (-1, 1)))
    catalog = [card(DE, version="3.0.3", config_id="a"*64, catalog_hash="c"*64,
                    configuration_status="qualified", is_default=True),
               card(DE, version="3.0.3", config_id="b"*64, catalog_hash="c"*64,
                    configuration_status="qualified", is_default=False)]
    route = routing.route_capabilities(model, standard_cards()+catalog, requirement="global_approximate", hard_fe=500)
    assert route["family"] == "bounded_continuous"
    assert [(row["implementation_id"], row["config_id"], row["catalog_hash"]) for row in route["eligible"]] == [
        (DE, "a"*64, "c"*64), (DE, "b"*64, "c"*64)]
    assert routing.dispatch_option(route, DE, "b"*64)["config_id"] == "b"*64
    with pytest.raises(NumericError, match="پیکربندی") as error:
        routing.dispatch_option(route, DE, "f"*64)
    assert error.value.code == "CATALOG_QUALIFICATION_REQUIRED"
    assert routing.dispatch_option(route, DE)["config_id"] == "a"*64
    exact = routing.route_capabilities(model, standard_cards()+catalog, requirement="global_optimality_required")
    assert exact["eligible"] == [] and exact["recommended"] is None
    assert "GLOBAL_OPTIMALITY_REQUIRED" in [reason for option in exact["excluded"] for reason in option["reason_codes"]]
    budget = routing.route_capabilities(problem(), standard_cards(), hard_fe=1, requirement="global_optimality_required")
    assert budget["eligible"] == []


def test_multiple_objectives_and_invalid_direction_or_bounds_are_not_autosolved(healthy):
    model = problem()
    model["objectives"].append({"name": "second", "sense": "maximize", "expression": "x-y"})
    route = routing.route_capabilities(model, standard_cards())
    assert route["family"] == "multiobjective" and route["recommended"] is None
    assert [row["solver_id"] for row in route["eligible"]] == ["run_python"]
    wrong = problem(bounds=((2, 1), (None, None)))
    missing = problem()
    missing["objectives"][0].pop("sense")
    for invalid in (wrong, missing):
        check = routing.route_capabilities(invalid, standard_cards())
        assert check["family"] == "invalid_model" and not check["eligible"] and check["question_fa"]


def test_assignment_family_requires_bound_generated_model(healthy):
    model, binding = structured_solver.build_assignment_problem(FIXTURES/"assignment_costs.csv", "input_ref", {
        "schema_version": structured_solver.ASSIGNMENT_SCHEMA, "title": "تخصیص", "artifact_ref": "input_1",
        "row_id_column": "worker", "row_entity": "worker", "column_entity": "job", "cost_unit": "unit",
        "sense": "minimize", "one_to_one": True,
    })
    assert routing.classify_problem(model)["family"] == "mixed_integer_linear"
    record = {"problem": model, "assignment_binding": binding}
    route = routing.route_capabilities(record, standard_cards())
    assert route["family"] == "assignment" and route["recommended"]["solver_id"] == scipy_solver.MILP
    assert next(item for item in route["items"] if item["id"] == "run_python")["available"] is False
    capped = routing.route_capabilities(record, standard_cards(), hard_fe=10)
    assert capped["eligible"] == [] and "MILP" in capped["question_fa"] and "FE" in capped["question_fa"]


def test_tsp_route_requires_bound_checker_and_input_file(healthy):
    model = {"schema_version": "agent.executable_problem/1", "title": "مسیر", "statement_markdown": "یک دور بسته",
             "solution_schema": {"type": "object", "properties": {"route": {"type": "array", "maxItems": 20,
                                     "items": {"type": "integer"}}}, "required": ["route"], "additionalProperties": False},
             "objectives": [{"name": "distance", "sense": "minimize", "label_fa": "هزینه"}],
             "checks": [{"name": name, "kind": "predicate", "description_fa": name}
                        for name in ("route_closed", "visits_once", "known_nodes")],
             "data_refs": ["input_ref"], "parameters": {}, "deterministic": True,
             "verification": {"checker_id": ROUTING, "input_alias": "input_1"},
             "evaluator": {"language": "python", "entrypoint": "evaluate", "code": "def evaluate(solution, ctx):\n    raise AssertionError\n"}}
    binding = checker_binding(model)
    cards = [card(structured_solver.ROUTING_SOLVER, accounting="unmetered", version=structured_solver.ORTOOLS_VERSION)]
    path = FIXTURES/"dynamic/D04_tsp.json"
    assert routing.classify_problem(model)["family"] == "executable_general"
    record = {"problem": model, "checker_binding": binding}
    no_file = routing.route_capabilities(record, cards)
    assert no_file["family"] == ROUTING and not no_file["eligible"]
    with_file = routing.route_capabilities(record, cards, structured_input_path=path)
    assert with_file["recommended"]["solver_id"] == structured_solver.ROUTING_SOLVER
    hard_fe = routing.route_capabilities(record, cards, structured_input_path=path, hard_fe=10)
    assert hard_fe["excluded"][0]["reason_codes"] == ["BUDGET_POLICY_INCOMPATIBLE"]
    missing = routing.route_capabilities(record, [{**cards[0], "available": False, "reason_code": "DEPENDENCY_UNAVAILABLE"}],
                                         structured_input_path=path)
    assert "OR-Tools" in missing["question_fa"]


def test_dependency_version_frozen_environment_and_import_health(monkeypatch):
    lp = card(scipy_solver.LP, accounting="unmetered")
    monkeypatch.setattr(capabilities, "version", lambda _: "1.16.3")
    monkeypatch.setattr(capabilities, "import_module", lambda _: SimpleNamespace(linprog=lambda: None))
    assert capabilities.registered_dependency_reason(lp, {"host": {"libraries": {"scipy": "1.16.3"}}}) is None
    assert capabilities.registered_dependency_reason(lp, {"host": {"libraries": {}}}) == "RUNTIME_ENVIRONMENT_CHANGED"
    monkeypatch.setattr(capabilities, "import_module", lambda _: SimpleNamespace())
    assert capabilities.registered_dependency_reason(lp) == "DEPENDENCY_UNHEALTHY"
    monkeypatch.setattr(capabilities, "version", lambda _: "1.0")
    assert capabilities.registered_dependency_reason(lp) == "SOLVER_VERSION_MISMATCH"
    def missing(_):
        raise PackageNotFoundError("ortools")
    monkeypatch.setattr(capabilities, "version", missing)
    assert capabilities.registered_dependency_reason(card(structured_solver.ROUTING_SOLVER,
                       version=structured_solver.ORTOOLS_VERSION)) == "DEPENDENCY_UNAVAILABLE"
