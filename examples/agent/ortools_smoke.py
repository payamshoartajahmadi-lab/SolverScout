"""Run tiny scheduling and routing models after installing the OR-Tools add-on."""
from importlib.metadata import version
from itertools import permutations
import json
import platform

from ortools.constraint_solver import pywrapcp, routing_enums_pb2
from ortools.sat.python import cp_model


def schedule():
    model = cp_model.CpModel()
    first = model.NewIntVar(0, 5, "start_first")
    second = model.NewIntVar(0, 5, "start_second")
    model.AddNoOverlap([
        model.NewFixedSizeIntervalVar(first, 3, "first"),
        model.NewFixedSizeIntervalVar(second, 2, "second"),
    ])
    makespan = model.NewIntVar(0, 7, "makespan")
    model.AddMaxEquality(makespan, [first + 3, second + 2])
    model.Minimize(makespan)
    solver = cp_model.CpSolver()
    solver.parameters.num_search_workers = 1
    solver.parameters.max_time_in_seconds = 2
    status = solver.Solve(model)
    if status != cp_model.OPTIMAL:
        raise RuntimeError(f"Expected an optimal tiny schedule; received {solver.StatusName(status)}")
    starts = (solver.Value(first), solver.Value(second))
    finish = solver.Value(makespan)
    if finish != 5 or not (starts[0] + 3 <= starts[1] or starts[1] + 2 <= starts[0]):
        raise RuntimeError("Schedule failed the independent bound and overlap check")
    return {"starts": starts, "makespan": finish, "independent_lower_bound": 5}


def route():
    costs = ((0, 2, 6, 4), (2, 0, 3, 5), (6, 3, 0, 1), (4, 5, 1, 0))
    manager = pywrapcp.RoutingIndexManager(len(costs), 1, 0)
    model = pywrapcp.RoutingModel(manager)

    def cost_at(from_index, to_index):
        return costs[manager.IndexToNode(from_index)][manager.IndexToNode(to_index)]

    model.SetArcCostEvaluatorOfAllVehicles(model.RegisterTransitCallback(cost_at))
    parameters = pywrapcp.DefaultRoutingSearchParameters()
    parameters.first_solution_strategy = routing_enums_pb2.FirstSolutionStrategy.PATH_CHEAPEST_ARC
    parameters.time_limit.FromSeconds(2)
    result = model.SolveWithParameters(parameters)
    if result is None:
        raise RuntimeError("No tiny tour was returned")
    index = model.Start(0)
    tour = [manager.IndexToNode(index)]
    while not model.IsEnd(index):
        index = result.Value(model.NextVar(index))
        tour.append(manager.IndexToNode(index))

    def cost(cycle):
        return sum(costs[left][right] for left, right in zip(cycle, cycle[1:]))

    optimum = min(cost((0, *order, 0)) for order in permutations(range(1, len(costs))))
    if (sorted(tour[:-1]) != list(range(len(costs))) or tour[-1] != 0
            or result.ObjectiveValue() != cost(tour) or cost(tour) != optimum):
        raise RuntimeError("Tour failed the independent coverage and cost check")
    return {"tour": tour, "cost": cost(tour), "independent_optimum": optimum}


if __name__ == "__main__":
    print(json.dumps({
        "status": "PASS",
        "platform": f"{platform.system()} {platform.machine()}",
        "python": platform.python_version(),
        "versions": {name: version(name) for name in ("ortools", "numpy", "mealpy", "protobuf")},
        "schedule": schedule(),
        "route": route(),
    }, indent=2))
