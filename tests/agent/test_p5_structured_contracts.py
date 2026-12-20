"""P5 file-model/adapter contract probes without solving an optimization problem."""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from time import monotonic

import pytest

from p_mc_optimizer.agent.problems import checkers, structured_solver as registered
from p_mc_optimizer.agent.problems.executable import ExecutableProblem
from p_mc_optimizer.agent.problems.expressions import NumericError
from p_mc_optimizer.agent.problems.models import Tolerances


FIXTURES = Path(__file__).parents[1] / "fixtures" / "agent_acceptance"
ASSIGNMENT = {
    "schema_version": registered.ASSIGNMENT_SCHEMA, "title": "Assignment", "artifact_ref": "input_1",
    "row_id_column": "worker", "row_entity": "worker", "column_entity": "job", "cost_unit": "units",
    "sense": "minimize", "one_to_one": True,
}


def assignment_model(path, artifact_ref="ref-1", specification=ASSIGNMENT):
    return registered.build_assignment_problem(path, artifact_ref, specification)


def executable_model(checker=checkers.ROUTING):
    objective, controls, key, _ = checkers.CHECKER_CONTRACTS[checker]
    if checker == checkers.ROUTING:
        items = {"type": "integer"}
    else:
        fields = {"job": {"type": "string", "maxLength": 100}, "machine": {"type": "string", "maxLength": 100},
                  "operation": {"type": "integer"}, "start": {"type": "integer"}, "end": {"type": "integer"}}
        items = {"type": "object", "properties": fields, "required": list(fields), "additionalProperties": False}
    # This evaluator must never run for a registered native adapter.
    return ExecutableProblem.model_validate({
        "schema_version": "agent.executable_problem/1", "title": "File problem", "statement_markdown": "test input",
        "solution_schema": {"type": "object", "properties": {key: {"type": "array", "items": items, "maxItems": 100}},
                            "required": [key], "additionalProperties": False},
        "objectives": [{"name": objective, "label_fa": objective, "sense": "minimize"}],
        "checks": [{"name": name, "kind": "predicate", "description_fa": name} for name in controls],
        "deterministic": True, "data_refs": ["actual-file"],
        "verification": {"checker_id": checker, "input_alias": "input_1"},
        "evaluator": {"language": "python", "entrypoint": "evaluate", "code": "def evaluate(solution, ctx):\n    raise RuntimeError('must not run')"},
    }).model_dump(mode="json")


def input_binding(problem, path):
    return {"path": str(path), "sha256": sha256(path.read_bytes()).hexdigest(),
            "checker_binding": checkers.checker_binding(problem)}


def test_assignment_builds_binary_model_from_exact_same_named_snapshots(tmp_path):
    original = FIXTURES / "assignment_costs.csv"
    first, binding = assignment_model(original)
    assert len(first["variables"]) == 9 and all(item["type"] == "binary" for item in first["variables"])
    assert len(first["constraints"]) == 6 and all(item["relation"] == "eq" for item in first["constraints"])
    assert registered.validate_assignment_binding(first, binding, original) == [[9, 2, 7], [6, 4, 3], [5, 8, 1]]
    alternate = tmp_path / original.name
    alternate.write_text("worker,job1,job2,job3\nA,2,9,7\nB,4,6,3\nC,8,5,1\n")
    second, second_binding = assignment_model(alternate, "ref-2")
    assert binding["artifact_sha256"] != second_binding["artifact_sha256"]
    assert first["parameters"]["costs"] != second["parameters"]["costs"]
    assert second["data_refs"] == ["ref-2"]
    assert second_binding["column_ids"] == binding["column_ids"] == ["job1", "job2", "job3"]
    with pytest.raises(NumericError, match="تخصیص") as error:
        registered.validate_assignment_binding(first, binding, alternate)
    assert error.value.code == "ASSIGNMENT_BINDING_MISMATCH"
    tampered = deepcopy(first)
    tampered["constraints"].pop()
    with pytest.raises(NumericError) as error:
        registered.validate_assignment_binding(tampered, binding, original)
    assert error.value.code == "ASSIGNMENT_BINDING_MISMATCH"


@pytest.mark.parametrize("csv_text,code", [
    ("worker,J,J\nA,1,2\nB,3,4\n", "ASSIGNMENT_HEADER_INVALID"),
    ("worker,J,K\nA,1,2\nA,3,4\n", "ASSIGNMENT_ROW_ID_INVALID"),
    ("worker,J,K\nA,1,2\n", "ASSIGNMENT_MATRIX_INCOMPLETE"),
    ("worker,J,K\nA,1,\nB,2,3\n", "ASSIGNMENT_COST_INVALID"),
    ("worker,J,K\nA,nan,1\nB,2,3\n", "ASSIGNMENT_COST_INVALID"),
    ("worker,J,K\nA,9007199254740993,1\nB,2,3\n", "ASSIGNMENT_COST_INVALID"),
])
def test_assignment_rejects_noncanonical_data(tmp_path, csv_text, code):
    path = tmp_path / "costs.csv"
    path.write_text(csv_text)
    with pytest.raises(NumericError) as error:
        assignment_model(path)
    assert error.value.code == code


def test_assignment_declared_extra_constraints_are_not_discarded():
    with pytest.raises(NumericError) as error:
        assignment_model(FIXTURES / "assignment_costs.csv", specification=ASSIGNMENT | {"additional_constraints": ["A cannot do job2"]})
    assert error.value.code == "ASSIGNMENT_EXTRA_CONSTRAINTS_UNSUPPORTED"


@pytest.mark.parametrize("checker,solver,file", [
    (checkers.ROUTING, registered.ROUTING_SOLVER, "D04_tsp.json"),
    (checkers.SCHEDULING, registered.SCHEDULING_SOLVER, "D05_job_shop.csv"),
])
def test_native_adapter_requires_actual_binding_and_exact_contract(checker, solver, file):
    problem = executable_model(checker)
    path = FIXTURES / "dynamic" / file
    binding = checkers.checker_binding(problem)
    assert registered.compatibility(problem, solver, checker_binding=binding, input_path=path) is None
    assert registered.compatibility(problem, solver, checker_binding=binding) == "REGISTERED_INPUT_REQUIRED"
    assert registered.compatibility(problem, solver, checker_binding=binding | {"sha256": "0" * 64}, input_path=path) == "CHECKER_MODEL_INCOMPATIBLE"
    altered = deepcopy(problem)
    altered["checks"].append({"name": "extra", "kind": "predicate"})
    assert registered.compatibility(altered, solver, checker_binding=binding, input_path=path) == "CHECKER_MODEL_INCOMPATIBLE"


def test_native_tsp_rejects_fractional_and_unsafe_total_cost(tmp_path):
    problem = executable_model()
    path = tmp_path / "graph.json"
    binding = checkers.checker_binding(problem)
    for cost in ("1.5", str(2**53 - 1)):
        path.write_text(f'{{"nodes":[8,17],"depot":8,"distance_matrix":[[0,{cost}],[1,0]]}}')
        assert registered.compatibility(problem, registered.ROUTING_SOLVER, checker_binding=binding,
                                        input_path=path) == "TSP_COST_RANGE_UNSUPPORTED"


def test_native_adapter_does_not_dispatch_wrong_hash_or_hard_budget(monkeypatch, tmp_path):
    problem = executable_model()
    path = tmp_path / "graph.json"
    path.write_bytes((FIXTURES / "dynamic" / "D04_tsp.json").read_bytes())
    binding = input_binding(problem, path)
    monkeypatch.setattr(registered, "version", lambda _: registered.ORTOOLS_VERSION)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("Unexpected solver dispatch")

    monkeypatch.setattr(registered, "_routing", forbidden)
    args = {"solver_id": registered.ROUTING_SOLVER, "registered_input": binding, "seed": 1405}
    with pytest.raises(NumericError) as error:
        registered.solve(problem, args | {"evaluation_limit": 100}, monotonic() + 10)
    assert error.value.code == "BUDGET_POLICY_INCOMPATIBLE"
    path.write_bytes(path.read_bytes() + b"\n")
    with pytest.raises(NumericError) as error:
        registered.solve(problem, args, monotonic() + 10)
    assert error.value.code == "ARTIFACT_SNAPSHOT_CHANGED"


def test_native_adapter_independent_check_ignores_generated_evaluator(monkeypatch):
    problem = executable_model()
    path = FIXTURES / "dynamic" / "D04_tsp.json"
    binding = input_binding(problem, path)
    seen = []

    def checker(checker_id, solution, snapshot):
        assert checker_id == checkers.ROUTING
        assert snapshot.read_bytes() == path.read_bytes()
        seen.append(solution)
        # Contract-only mock; numerical acceptance has a separate checker/solver run.
        return {"objective_values": {"distance": 4}, "checks": {name: {"satisfied": True}
                for name in checkers.CHECKER_CONTRACTS[checker_id][1]}}

    monkeypatch.setattr(checkers, "evaluate_registered_checker", checker)
    candidate = {"ref": "candidate", "sha256": "candidate-hash", "solution": {"route": [0, 1, 3, 2, 0]},
                 "reported_objective_values": [4], "optimality_evidence": "none"}
    args = {"registered_input": binding, "candidates": [candidate], "problem_ref": "problem",
            "problem_sha256": "problem-hash", "tolerances": Tolerances().model_dump(), "input_bindings": []}
    result = registered.verify(problem, args)
    assert seen == [candidate["solution"]]
    assert result["validation_status"] == "passed" and result["verification_level"] == "registered_checker"
    assert result["evaluator_sha256"] is None and result["optimality_evidence"] == "none"


def test_cp_sat_worker_count_is_strict_integer():
    from pydantic import ValidationError
    from p_mc_optimizer.agent.problems.structured_solver import SchedulingParameters

    assert SchedulingParameters.model_validate({"num_search_workers": 1}).num_search_workers == 1
    for invalid in (True, 1.0, 0, 2):
        with pytest.raises(ValidationError):
            SchedulingParameters.model_validate({"num_search_workers": invalid})
