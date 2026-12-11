from scripts.run_performance_matrix import (
    _pilot_cases,
    budget_accounting,
    convergence_checkpoints,
    normalized_regret,
)


def test_normalized_regret_and_invalid_reference_gap():
    value, error = normalized_regret(best_raw=10.0, f_star=0.0, f_zero=100.0)
    assert value == 0.1
    assert error is None

    value, error = normalized_regret(best_raw=10.0, f_star=1.0, f_zero=1.0)
    assert value is None
    assert error == "nonpositive_or_invalid_reference_gap"

    valid, charged, limit = budget_accounting({
        "max_objective_evaluations": 10_000,
        "known_started": 9_998,
        "charged_unknown": 0,
        "reserved_active": 0,
    })
    assert (valid, charged, limit) == (True, 9_998, 10_000)
    valid, charged, limit = budget_accounting({
        "max_objective_evaluations": 10_000,
        "known_started": 9_998,
        "charged_unknown": 3,
        "reserved_active": 0,
    })
    assert (valid, charged, limit) == (False, 10_001, 10_000)


def test_convergence_checkpoints_are_best_so_far_at_fixed_budget_fractions():
    progress = [
        {"started_evaluations": 100, "score_for_minimization": 8.0},
        {"started_evaluations": 300, "score_for_minimization": 5.0},
        {"started_evaluations": 700, "score_for_minimization": 3.0},
    ]
    checkpoints = convergence_checkpoints(progress, 1000)
    assert len(checkpoints) == 7
    assert checkpoints[0]["best_objective_raw"] is None
    assert checkpoints[2]["best_objective_raw"] == 8.0
    assert checkpoints[3]["best_objective_raw"] == 8.0
    assert checkpoints[4]["best_objective_raw"] == 5.0
    assert checkpoints[5]["best_objective_raw"] == 3.0


def test_pilot_selects_twenty_runs_balanced_over_all_solvers():
    instances = [
        {"instance_id": f"{family}_{dimension}d_0", "family": family, "dimensions": dimension}
        for family in ("sphere", "rosenbrock", "rastrigin", "ackley")
        for dimension in (5, 10, 20)
    ]
    solvers = ["abc.original", "cma_es.mealpy", "de.original", "pso.original"]
    runs = _pilot_cases(instances, solvers, [1405, 1406, 1407, 1408, 1409, 1410, 1411, 1412, 1413, 1414])
    assert len(runs) == 20
    assert {run[1] for run in runs} == set(solvers)
    assert {run[3] for run in runs} == {1405}
    assert {run[2] for run in runs} == {10_000, 20_000}
