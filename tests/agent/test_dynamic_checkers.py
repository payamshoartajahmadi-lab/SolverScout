from copy import deepcopy
from pathlib import Path

import pytest

from p_mc_optimizer.agent.problems.checkers import (
    ROUTING, SCHEDULING, CheckerError, checker_binding, evaluate_registered_checker,
)
from p_mc_optimizer.agent.problems.models import AgentProblem
from p_mc_optimizer.agent.problems.verification import verify

from test_engine import PRODUCTION


FIXTURES = Path(__file__).parents[1] / "fixtures/agent_acceptance/dynamic"
ROUTE = [0, 1, 3, 2, 0]
TASKS = [
    {"job": "J1", "operation": 1, "machine": "M1", "start": 0, "end": 3},
    {"job": "J1", "operation": 2, "machine": "M2", "start": 3, "end": 5},
    {"job": "J2", "operation": 1, "machine": "M2", "start": 0, "end": 2},
    {"job": "J2", "operation": 2, "machine": "M1", "start": 3, "end": 4},
]


def test_tsp_exact_visited_once_closed_and_directed(tmp_path):
    data = FIXTURES / "D04_tsp.json"
    result = evaluate_registered_checker(ROUTING, {"route": ROUTE}, data)
    assert result["objective_values"] == {"distance": 80}
    assert all(row["satisfied"] for row in result["checks"].values())
    for route in ([0, 1, 1, 2, 0], [0, 1, 0, 2, 3, 0], [0, 1, 3, 2]):
        rejected = evaluate_registered_checker(ROUTING, {"route": route}, data)
        assert not all(row["satisfied"] for row in rejected["checks"].values())
    with pytest.raises(CheckerError, match="هزینه"):
        evaluate_registered_checker(ROUTING, {"route": [0, 1, 7, 2, 0]}, data)

    directed = tmp_path / "directed.json"
    directed.write_text('{"nodes":[8,-1,55],"depot":8,"distance_matrix":[[0,1,7],[6,0,2],[3,5,0]]}')
    assert evaluate_registered_checker(ROUTING, {"route": [8, -1, 55, 8]}, directed)["objective_values"] == {"distance": 6}
    assert evaluate_registered_checker(ROUTING, {"route": [8, 55, -1, 8]}, directed)["objective_values"] == {"distance": 18}


def test_job_shop_rejects_bad_precedence_overlap_duplicate_and_missing(tmp_path):
    data = FIXTURES / "D05_job_shop.csv"
    result = evaluate_registered_checker(SCHEDULING, {"tasks": TASKS[::-1]}, data)
    assert result["objective_values"] == {"makespan": 5}
    assert all(row["satisfied"] for row in result["checks"].values())
    for index, bad_row, expected in ((1, {"start": 2, "end": 4}, "precedence"),
                                      (3, {"start": 2, "end": 3}, "machine_no_overlap"),
                                      (0, {"end": 2}, "durations")):
        tasks = deepcopy(TASKS)
        tasks[index].update(bad_row)
        check = evaluate_registered_checker(SCHEDULING, {"tasks": tasks}, data)
        assert not check["checks"][expected]["satisfied"]
    for tasks in (TASKS[:3], [*TASKS, TASKS[0]]):
        check = evaluate_registered_checker(SCHEDULING, {"tasks": tasks}, data)
        assert not check["checks"]["all_operations"]["satisfied"]
    empty = tmp_path / "empty.csv"
    empty.write_text("job,operation,machine,duration\n")
    with pytest.raises(CheckerError) as error:
        evaluate_registered_checker(SCHEDULING, {"tasks": TASKS}, empty)
    assert error.value.code == "CHECKER_MODEL_INCOMPATIBLE"


def test_checker_cannot_drop_extra_controls_or_change_sense():
    route = {"type": "array", "items": {"type": "integer"}, "maxItems": 100}
    model = {"verification": {"checker_id": ROUTING}, "objectives": [{"name": "distance", "sense": "minimize"}],
             "checks": [{"name": name, "kind": "predicate"} for name in ("route_closed", "visits_once", "known_nodes")],
             "solution_schema": {"type": "object", "properties": {"route": route},
                                 "required": ["route"], "additionalProperties": False}}
    assert checker_binding(model)["id"] == ROUTING
    for changes in ({"checks": [*model["checks"], {"name": "extra", "kind": "predicate"}]},
                    {"objectives": [{"name": "distance", "sense": "maximize"}]}):
        with pytest.raises(CheckerError) as error:
            checker_binding(model | changes)
        assert error.value.code == "CHECKER_MODEL_INCOMPATIBLE"


@pytest.mark.parametrize("values,reported", [({"A": 3.2, "B": 1.6}, 176),
                                             ({"A": 3, "B": 2}, 190), ({"A": 2, "B": 2}, 159)])
def test_d02_invalid_relaxation_constraints_or_reported_value(values, reported):
    result = verify(AgentProblem.model_validate(PRODUCTION),
                    {"candidates": [{"values": values, "reported_objective_values": [reported]}]}, lambda: None)
    assert result["verification_status"] == "invalid_candidate"
