"""P11-02/03. Synthetic rows only, with no numerical worker or objective evaluation."""

from decimal import Decimal

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.progress_history import evaluate_history


POLICY = {"sample_every_fe": 100, "window_observations": 3, "minimum_observations": 3, "threshold": 0.01}


def _history(sense="minimize", final=99.1, count=300):
    sign = 1 if sense == "minimize" else -1
    rows = []
    for fe in range(1, count + 1):
        best = sign * (100 if fe <= 100 else 99.5 if fe <= 200 else final)
        rows.append({"run_ref": "fixture-main", "fe": fe, "feasible": True,
                     "objective_value": best, "best_feasible": best})
    run = {"ref": "fixture-main", "progress_history": rows, "progress_history_sha256": db.digest(rows),
           "history_complete": True, "successful_evaluations": count,
           "reported_objective_values": [rows[-1]["best_feasible"]]}
    return run, {"objective_evaluations": count, "evaluation_accounting": "metered"}


def _reject(run, usage, reason, policy=POLICY):
    result = evaluate_history(run, usage, sense="minimize", policy=policy)
    assert result == {"status": "NOT_EVALUABLE", "relative_improvement": None, "switch_considerable": False,
                      "window": [], "reason_code": reason}


@pytest.mark.parametrize("final,expected,can_consider", [
    (99.1, "0.009", True), (99, "0.010", False), (98.9, "0.011", False),
])
def test_p11_02_strict_cutoff_in_both_directions(final, expected, can_consider):
    for sense, sign in (("minimize", 1), ("maximize", -1)):
        run, usage = _history(sense, final)
        before = db.digest([run, usage])
        result = evaluate_history(run, usage, sense=sense, policy=POLICY)
        assert result["status"] == "EVALUATED" and result["reason_code"] is None
        assert Decimal(result["relative_improvement"]) == Decimal(expected)
        assert result["switch_considerable"] is can_consider
        assert result["window"] == [{"fe": fe, "best_feasible": sign * value}
                                    for fe, value in [(100, 100), (200, 99.5), (300, final)]]
        assert db.digest([run, usage]) == before


def test_p11_02_latest_complete_window_ignores_infeasible_improvement_and_raw_regression():
    run, usage = _history(count=400)
    rows = run["progress_history"]
    rows[220].update(feasible=False, objective_value=-1000)
    rows[221].update(objective_value=998)
    run["progress_history_sha256"] = db.digest(rows)
    result = evaluate_history(run, usage, sense="minimize", policy=POLICY)
    assert result["window"] == [{"fe": 200, "best_feasible": 99.5}, {"fe": 300, "best_feasible": 99.1},
                                {"fe": 400, "best_feasible": 99.1}]
    assert result["switch_considerable"] is True


@pytest.mark.parametrize("count", [1, 200, 299, 301, 399])
def test_p11_03_short_or_off_grid_end_never_reuses_a_stale_window(count):
    _reject(*_history(count=count), "P11_INCOMPLETE_WINDOW")


@pytest.mark.parametrize("patch,reason", [
    ({"run_ref": "another-run"}, "P11_HISTORY_RUN_MISMATCH"),
    ({"fe": 117}, "P11_HISTORY_ORDER_INVALID"),
    ({"fe": 118.0}, "P11_HISTORY_ORDER_INVALID"),
    ({"objective_value": float("inf")}, "P11_HISTORY_NONFINITE"),
    ({"best_feasible": float("nan")}, "P11_HISTORY_NONFINITE"),
    ({"best_feasible": 100}, "P11_BEST_VALUE_MISMATCH"),
    ({"best_feasible": 99.4}, "P11_BEST_VALUE_MISMATCH"),
    ({"feasible": False, "objective_value": 1, "best_feasible": 1}, "P11_BEST_VALUE_MISMATCH"),
    ({"feasible": 1}, "P11_HISTORY_INVALID"),
])
def test_p11_03_corruption_between_checkpoints_is_not_silently_skipped(patch, reason):
    run, usage = _history()
    rows = run["progress_history"]
    rows[117].update(patch)
    if reason != "P11_HISTORY_NONFINITE":
        run["progress_history_sha256"] = db.digest(rows)
    _reject(run, usage, reason)


@pytest.mark.parametrize("patch", [
    {"objective_evaluations": None}, {"objective_evaluations": 300.0}, {"objective_evaluations": 299},
    {"evaluation_accounting": "partial"}, {"evaluation_accounting": "unmetered"},
])
def test_p11_03_callbacks_cannot_repair_absent_or_incomplete_accounting(patch):
    run, usage = _history()
    usage.update(patch, observed_evaluator_calls=300)
    _reject(run, usage, "P11_FE_INCOMPLETE")


def test_p11_03_integrity_terminal_value_and_full_count_are_independent():
    run, usage = _history()
    _reject(dict(run, progress_history_sha256="b" * 64), usage, "P11_HISTORY_HASH_MISMATCH")
    _reject(dict(run, reported_objective_values=[99]), usage, "P11_FINAL_VALUE_MISMATCH")
    _reject(dict(run, history_complete=False), usage, "P11_FE_INCOMPLETE")
    _reject(dict(run, successful_evaluations=299), usage, "P11_FE_INCOMPLETE")
    _reject(dict(run, progress_history=run["progress_history"][-1:]), usage, "P11_FE_INCOMPLETE")
    for row in run["progress_history"][:100]:
        row.update(feasible=False, best_feasible=None)
    run["progress_history_sha256"] = db.digest(run["progress_history"])
    _reject(run, usage, "P11_INCOMPLETE_WINDOW")


@pytest.mark.parametrize("change", [{"sample_every_fe": 0}, {"minimum_observations": True},
                                    {"window_observations": 1}, {"threshold": float("nan")}])
def test_p11_03_invalid_window_policy(change):
    _reject(*_history(), "P11_PROGRESS_POLICY_INVALID", POLICY | change)
