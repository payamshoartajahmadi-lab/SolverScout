"""Read-only P11 replay over a settled run's metered, per-evaluation history."""

from . import adaptive_execution as ae, storage as db
from .adaptive_binding import _finite


_FIELDS = {"run_ref", "fe", "feasible", "objective_value", "best_feasible"}


def _refuse(reason):
    return {"status": "NOT_EVALUABLE", "relative_improvement": None, "switch_considerable": False,
            "reason_code": reason, "window": []}


def evaluate_history(run, usage, *, sense, policy):
    """Validate all FE, including those between checkpoints, before scoring the last window.

    The caller binds the run to its settlement, problem and frozen replay policy.
    A callback count or a final incumbent cannot substitute for any missing FE.
    """
    if not isinstance(policy, dict) or sense not in ("minimize", "maximize"):
        return _refuse("P11_PROGRESS_POLICY_INVALID")
    step = policy.get("sample_every_fe")
    width = policy.get("window_observations")
    minimum = policy.get("minimum_observations")
    threshold = policy.get("threshold")
    if (not all(type(n) is int and n > 0 for n in (step, width, minimum))
            or min(width, minimum) < 2 or not _finite(threshold) or threshold < 0):
        return _refuse("P11_PROGRESS_POLICY_INVALID")

    if not isinstance(run, dict) or not isinstance(run.get("ref"), str) or not run["ref"]:
        return _refuse("P11_HISTORY_INVALID")
    rows = run.get("progress_history")
    count = usage.get("objective_evaluations") if isinstance(usage, dict) else None
    if (type(count) is not int or count < 1 or usage.get("evaluation_accounting") != "metered"
            or run.get("history_complete") is not True or type(run.get("successful_evaluations")) is not int
            or run["successful_evaluations"] != count or not isinstance(rows, list) or len(rows) != count):
        return _refuse("P11_FE_INCOMPLETE")
    if count % step or count // step < max(width, minimum):
        return _refuse("P11_INCOMPLETE_WINDOW")

    best = None
    select = min if sense == "minimize" else max
    observations = 0
    window = []
    for fe, row in enumerate(rows, 1):
        if not isinstance(row, dict) or row.keys() != _FIELDS or type(row["feasible"]) is not bool:
            return _refuse("P11_HISTORY_INVALID")
        if row["run_ref"] != run["ref"]:
            return _refuse("P11_HISTORY_RUN_MISMATCH")
        if type(row["fe"]) is not int or row["fe"] != fe:
            return _refuse("P11_HISTORY_ORDER_INVALID")
        value, stored = row["objective_value"], row["best_feasible"]
        if not _finite(value) or (stored is not None and not _finite(stored)):
            return _refuse("P11_HISTORY_NONFINITE")
        if row["feasible"]:
            best = value if best is None else select(best, value)
        if stored != best:
            return _refuse("P11_BEST_VALUE_MISMATCH")
        if fe % step == 0 and best is not None:
            observations += 1
            if fe > count - width * step:
                window.append({"fe": fe, "best_feasible": best})
    if observations < minimum or len(window) != width:
        return _refuse("P11_INCOMPLETE_WINDOW")

    final = run.get("reported_objective_values")
    if not isinstance(final, list) or len(final) != 1 or not _finite(final[0]) or final[0] != best:
        return _refuse("P11_FINAL_VALUE_MISMATCH")
    if run.get("progress_history_sha256") != db.digest(rows):
        return _refuse("P11_HISTORY_HASH_MISMATCH")

    metric = ae.progress([point["best_feasible"] for point in window], sense=sense,
                         expected_count=width, threshold=threshold)
    if metric["status"] != "EVALUATED":
        return _refuse("P11_HISTORY_INVALID")
    return {**metric, "reason_code": None, "window": window}
