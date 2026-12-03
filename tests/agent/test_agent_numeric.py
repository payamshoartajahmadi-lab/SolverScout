"""Real agent numeric contract tests; no provider or Docker involved."""

import statistics
from pathlib import Path

import pytest
from pydantic import ValidationError

from p_mc_optimizer.agent.problems import AgentProblem
from p_mc_optimizer.agent.problems.numeric import capabilities, execute
from p_mc_optimizer.agent.report import comparisons


LP = "scipy.linprog.highs"
MILP = "scipy.milp.highs"
SLSQP = "scipy.minimize.slsqp"


def var(name, kind="real", lower=None, upper=None):
    return {"name": name, "type": kind, "lower": lower, "upper": upper}


def objective(expression, *, sense="minimize", name="f"):
    return {"name": name, "sense": sense, "expression": expression}


def constraint(name, lhs, relation, rhs):
    return {"name": name, "lhs": lhs, "relation": relation, "rhs": rhs}


def problem(variables, expression, *, sense="minimize", constraints=(), parameters=None):
    return {
        "variables": variables, "objectives": [objective(expression, sense=sense)],
        "constraints": list(constraints), "parameters": parameters or {},
    }


def production(kind):
    return problem(
        [var("A", kind, 0), var("B", kind, 0)], "30*A+50*B", sense="maximize",
        constraints=[constraint("material", "2*A+B", "le", "8"), constraint("capacity", "A+3*B", "le", "8")],
    )


def solve(model, solver, *, parameters=None, seed=1405, limit=None, history_path=None):
    return execute("run_solver", model, {"solver_id": solver, "parameters": parameters or {},
                                        "seed": seed, "evaluation_limit": limit}, 20, history_path=history_path)


def verify(model, candidates, **args):
    return execute("verify_solution", model, {"candidates": candidates, **args}, 10)


def test_real_a1_univariate_slsqp():
    model = problem([var("x", lower=-10, upper=10)], "(x-3)**2+2")
    run = solve(model, SLSQP)
    assert run["status"] == "succeeded", run
    assert run["usage"]["objective_evaluations"] > 0
    evidence = verify(model, run["data"]["candidates"])
    assert evidence["data"]["verification_status"] == "verified_feasible"
    check = evidence["data"]["candidates"][0]
    assert check["values"]["x"] == pytest.approx(3.0, abs=1e-4)
    assert check["objective_values"][0] == pytest.approx(2.0, abs=1e-8)
    assert evidence["usage"]["objective_evaluations"] == 1


@pytest.mark.parametrize(
    ("kind", "solver", "answer", "value"),
    [("real", LP, (3.2, 1.6), 176), ("integer", MILP, (2.0, 2.0), 160)],
)
def test_real_a3_and_lp_relaxation(kind, solver, answer, value):
    model = production(kind)
    run = solve(model, solver, parameters={"presolve": False})
    assert run["status"] == "succeeded", run
    assert run["usage"]["objective_evaluations"] is None
    assert run["usage"]["evaluation_accounting"] == "unmetered"
    assert run["data"]["optimality_status"] == "solver_reported_optimal"
    assert run["data"]["parameters"]["presolve"] is False
    evidence = verify(model, run["data"]["candidates"])
    assert evidence["data"]["verification_status"] == "verified_feasible", evidence
    check = evidence["data"]["candidates"][0]
    assert list(check["values"].values()) == pytest.approx(answer)
    assert check["objective_values"] == pytest.approx([value])
    assert all(v["upper"] is None for v in AgentProblem.model_validate(model).model_dump()["variables"])
    assert all(row["passed"] for row in check["constraints"])


def test_independent_verifier_rejects_invalid_point_and_claim():
    model = production("integer")
    evidence = verify(model, [
        {"values": {"A": 3, "B": 2}, "feasible": True},
        {"values": {"A": 2, "B": 2}, "reported_objective_values": [159]},
        {"values": {"A": 2, "B": 2}},
    ])
    check1, check2, check3 = evidence["data"]["candidates"]
    assert check1["status"] == check2["status"] == "invalid_candidate"
    assert check1["failed_constraint_count"] == 1
    assert check1["constraints"][1]["violation"] == 1
    assert check2["errors"][0]["code"] == "OBJECTIVE_VALUE_MISMATCH"
    assert check3["status"] == "verified_feasible" and check3["objective_values"] == [160]
    assert evidence["data"]["preferred_index"] == 2
    assert evidence["usage"]["objective_evaluations"] == 3


def test_constrained_nonlinear_slsqp():
    model = problem(
        [var("x", lower=0), var("y", lower=0)], "(x-2)**2+(y-2)**2",
        constraints=[constraint("capacity", "x+y", "le", "1")],
    )
    run = solve(model, SLSQP)
    assert run["status"] == "succeeded", run
    evidence = verify(model, run["data"]["candidates"])
    assert evidence["data"]["verification_status"] == "verified_feasible", evidence
    check = evidence["data"]["candidates"][0]
    assert check["objective_values"][0] == pytest.approx(4.5, abs=1e-5)
    assert list(check["values"].values()) == pytest.approx([0.5, 0.5])
    by_id = {row["id"]: row for row in capabilities(model)}
    assert by_id[LP]["reason_code"] == "UNSUPPORTED_PROBLEM_CAPABILITY"
    assert by_id[SLSQP]["available"] is True


def test_free_and_fixed_variables_and_affine_parameter_arrays():
    model = problem([var("x"), var("y", lower=3, upper=3)], "cost[0][0]*x+cost[0][1]*y",
                    parameters={"cost": [[1, 3]]},
                    constraints=[constraint("target", "x+y", "eq", "-2")])
    for solver in [LP, SLSQP]:
        run = solve(model, solver)
        assert run["status"] == "succeeded", run
        point = run["data"]["candidates"][0]["values"]
        assert point == pytest.approx({"x": -5, "y": 3})
        evidence = verify(model, run["data"]["candidates"])
        assert evidence["data"]["verification_status"] == "verified_feasible"
        assert evidence["data"]["candidates"][0]["objective_values"] == pytest.approx([4])


def test_highs_infeasible_unbounded_and_untrusted_status():
    for constraints, expected in [
        ([constraint("left", "x", "ge", "1"), constraint("right", "x", "le", "0")], "infeasible"),
        ([], "unbounded"),
    ]:
        model = problem([var("x")], "x", constraints=constraints)
        run = solve(model, LP)
        assert run["status"] == "succeeded" and run["data"]["backend_status"] == expected, run
        assert run["data"]["candidates"] == []
        evidence = verify(model, [], trusted=True, backend_status=expected)
        assert evidence["data"]["verification_status"] == f"solver_reported_{expected}"
    assert verify(model, [], trusted=False, backend_status="unbounded")["data"]["verification_status"] == "verification_unavailable"
    assert verify(model, [], trusted=True)["data"]["verification_status"] == "no_feasible_found"


def test_finite_integrality_and_binary_model_contracts():
    model = production("integer")
    model["variables"][0].update(lower=2.1, upper=2.9)
    with pytest.raises(ValidationError) as error:
        AgentProblem.model_validate(model)
    assert error.value.errors()[0]["type"] == "EMPTY_INTEGER_DOMAIN"
    normalized = AgentProblem.model_validate(problem([var("b", "binary")], "b")).model_dump()
    assert normalized["variables"][0]["lower"] == 0
    assert normalized["variables"][0]["upper"] == 1
    model["variables"][0].update(lower=0, upper=None)
    nonintegral = verify(model, [{"values": {"A": 1.999, "B": 2}}])["data"]["candidates"][0]
    assert nonintegral["status"] == "invalid_candidate"
    integrality = next(row for row in nonintegral["domains"] if row["kind"] == "integrality")
    assert integrality["value"] == 1.999 and integrality["nearest_integer"] == 2


def test_expression_resource_grammar_and_domain_limits():
    for expression, code in [
        ("M+N+x", "UNRESOLVED_SYMBOL"), ("x.real", "INVALID_EXPRESSION"),
        ("_hidden(x)", "INVALID_EXPRESSION"), ("9_007_199_254_740_992+x", "NUMERIC_RANGE_UNSUPPORTED"),
        ("cost[1][0]+x", "PARAMETER_INDEX_OUT_OF_RANGE"), ("x**2" + "+x" * 70, "INVALID_EXPRESSION"),
    ]:
        with pytest.raises(ValidationError) as error:
            AgentProblem.model_validate(problem([var("x")], expression, parameters={"cost": [[2]]}))
        assert error.value.errors()[0]["type"] == code
        if code == "UNRESOLVED_SYMBOL":
            assert error.value.errors()[0]["ctx"]["symbols"] == ["M", "N"]
    runtime_error = verify(problem([var("x")], "9**(9**9)+x"), [{"values": {"x": 0}}])
    check = runtime_error["data"]["candidates"][0]
    assert check["errors"][0]["code"] == "EXPRESSION_DOMAIN_ERROR"
    assert check["errors"][0]["details"]["point"] == {"x": 0}
    assert check["status"] == "invalid_candidate"


def test_multicandidate_multiobjective_and_stochastic():
    model = problem([var("x")], "x**2")
    model["objectives"].append(objective("(x-2)**2", name="second"))
    candidates = [{"values": {"x": x}} for x in range(4)]
    evidence = verify(model, candidates)
    assert evidence["data"]["nondominated_indices"] == [0, 1, 2]
    assert evidence["data"]["dominance_scope"] == "submitted_candidates"
    assert evidence["data"]["preferred_index"] is None
    assert evidence["usage"]["objective_evaluations"] == 8
    rejected = solve(model, SLSQP)
    assert rejected["error"]["code"] == "UNSUPPORTED_PROBLEM_CAPABILITY"
    model["deterministic"] = False
    unavailable = verify(model, candidates)
    assert unavailable["data"]["code"] == "STOCHASTIC_VERIFICATION_UNSUPPORTED"
    assert unavailable["usage"]["objective_evaluations"] == 0


def test_fe_policy_deadline_and_cancellation():
    model = production("real")
    rejected = solve(model, LP, limit=2)
    assert rejected["status"] == "rejected" and rejected["error"]["code"] == "BUDGET_POLICY_INCOMPATIBLE"
    capped = solve(model, SLSQP, limit=2)
    assert capped["data"]["termination_reason"] == "evaluation_budget", capped
    assert capped["usage"]["objective_evaluations"] == 2
    interrupted = execute("run_solver", model, {"solver_id": SLSQP}, 0.01)
    assert interrupted["status"] == "timed_out"
    cancelled = execute("run_solver", model, {"solver_id": SLSQP}, 10, lambda: True)
    assert cancelled["status"] == "cancelled" and cancelled["usage"]["objective_evaluations"] == 0


def test_real_a2_four_trials_with_existing_mealpy_supervisor(tmp_path: Path):
    model = problem([var(name, lower=-5, upper=5) for name in ("x1", "x2", "x3")],
                    "(x1-1.25)**2+2*(x2+0.75)**2+0.5*(x3-2.5)**2")
    scores = {}
    all_candidates = []
    records = []
    for method in ["de.original", "pso.original"]:
        scores[method] = []
        for seed in [1405, 1406]:
            run = solve(model, method, seed=seed, limit=3000, history_path=tmp_path / f"{method}-{seed}.jsonl")
            assert run["status"] == "succeeded", run
            assert run["data"]["seed"] == seed
            assert run["data"]["history_complete"]
            assert run["data"]["termination_reason"] in {"solver_stop", "evaluation_budget"}
            assert run["usage"]["objective_evaluations"] == 3000
            scores[method].append(run["data"]["candidates"][0]["reported_objective_values"][0])
            all_candidates.extend(run["data"]["candidates"])
            records.append(run["data"] | {
                "problem_ref": "revision-1", "trusted": True, "ref": f"{method}:{seed}",
                "candidate_refs": [f"candidate:{method}:{seed}"], "usage": run["usage"], "status": run["status"],
                "reported_objective_values": run["data"]["candidates"][0]["reported_objective_values"],
            })
    medians = {method: statistics.median(values) for method, values in scores.items()}
    best = min(medians.values())
    selected = min(method for method, value in medians.items() if abs(value - best) <= 1e-12)
    comparison, = comparisons(records, model)
    assert comparison["status"] == "complete"
    assert comparison["scores"] == medians and comparison["winner"] == selected
    # A failed attempt counts in the comparison rather than silently dropping
    # out and leaving a one-observation median.
    records[-1].update(status="timed_out", candidate_refs=[], reported_objective_values=None)
    incomplete, = comparisons(records, model)
    assert incomplete["status"] == "partial" and "winner" not in incomplete
    assert incomplete["nonrankable_run_refs"] == [records[-1]["ref"]]
    changed_revision = [row | {"problem_ref": "revision-2"} if row["solver_id"] == "pso.original" else row
                        for row in records]
    assert comparisons(changed_revision, model) == []
    evidence = verify(model, all_candidates)
    index = evidence["data"]["preferred_index"]
    assert index is not None
    assert evidence["data"]["candidates"][index]["objective_values"][0] <= 1e-5
