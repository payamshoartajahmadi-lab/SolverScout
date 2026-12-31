"""Descriptive paired comparisons. Only the analyst reads the external reference."""
import csv
import math
from collections import Counter
from statistics import median

from .p9_plan import FIXTURE, KIND, ROUTES, digest, read, require, sha, write


def reference(spec, path):
    require(sha(path) == spec["reference_sha256"], "REFERENCE_CHANGED")
    data = read(path)
    require(data["schema"] == "p9.references.v1" and set(data["entries"]) == set(spec["problems"]),
            "REFERENCE_CHANGED")
    result = {}
    for task, row in data["entries"].items():
        variables = spec["problems"][task]["model"]["variables"]
        require(len(row["point"]) == len(variables) and all(
            type(x) in (float, int) and math.isfinite(x) and var["lower"] <= x <= var["upper"]
            for x, var in zip(row["point"], variables)), "REFERENCE_POINT")
        result[task] = row["value"]
        require(type(row["value"]) in (int, float) and math.isfinite(row["value"]), "REFERENCE_VALUE")
    return result


def gap(value, optimum, metric):
    require(all(type(v) in (int, float) and math.isfinite(v) for v in (value, optimum)), "INVALID_VALUE")
    g = (value - optimum) / max(1, abs(optimum))
    require(math.isfinite(g) and g >= -metric["negative_gap_tolerance"], "REFERENCE_INCONSISTENT")
    return g


def compare(rows, tolerance):
    """Keep an incomplete pair in the coverage denominator, never impute a value."""
    outcomes = Counter()
    complete = []
    for row in rows:
        a, f = row["adaptive_gap"], row["fixed_gap"]
        delta = a-f if a is not None and f is not None else None
        if delta is None:
            result = "incomplete"
        else:
            complete.append(delta)
            result = "tie" if abs(delta) <= tolerance else "win" if delta < 0 else "loss"
        row.update(delta=delta, outcome=result)
        outcomes[result] += 1
    return {"planned": len(rows), "complete": len(complete),
            "median_delta": median(complete) if complete else None,
            **{name: outcomes[name] for name in ("win", "tie", "loss", "incomplete")}}


def costs(rows):
    result = {}
    for col in ("known_fe", "compute_seconds", "active_seconds", "wall_seconds", "profiles",
                "solver_runs", "verifications", "profile_fe", "pilot_fe", "solve_fe", "verify_fe",
                "profile_seconds", "pilot_seconds", "solve_seconds", "verify_seconds"):
        known = [r[col] for r in rows if r.get(col) is not None]
        result[col] = sum(known) if known else None
        result[col + "_rows"] = len(known)
    for phase in ("profile", "pilot"):
        for unit, total in (("fe", "known_fe"), ("seconds", "compute_seconds")):
            key = phase + "_" + unit
            result[key + "_share"] = (result[key]/result[total] if result[total]
                                       and result[key + "_rows"] == result[total + "_rows"] else None)
    return result


def tables(plan, results):
    spec = plan["spec"]
    require(spec["data_kind"] in (KIND, FIXTURE), "UNSUPPORTED_DATA")
    jobs = []
    for row in plan["rows"]:
        key = row["row_id"]
        saved = results.get(key, {"status": "NOT_RUN", "reason": "NOT_DISPATCHED"})
        require(not set(row).intersection(saved), "RESERVED_COLUMN")
        require(saved.get("data_kind", spec["data_kind"]) == spec["data_kind"], "DATA_KIND_CHANGED")
        require((saved["status"] == "PASS") == (saved.get("gap") is not None), "UNVERIFIED_SCORE")
        if saved["status"] == "PASS":
            require(saved.get("verification") == "verified_feasible" and saved.get("verification_ref")
                    and saved.get("candidate_ref") and saved.get("run_ref")
                    and math.isfinite(saved["gap"]) and saved["gap"] >= -spec["metric"]["negative_gap_tolerance"]
                    and type(saved.get("known_fe")) is int and 0 < saved["known_fe"] <= 6000, "UNVERIFIED_SCORE")
        job = {k: v for k, v in row.items() if k != "stage_seeds"}
        job.update(data_kind=spec["data_kind"], **{k: v for k, v in saved.items() if k != "data_kind"})
        jobs.append(job)
    by_key = {(r["task"], r["seed"], r["route"]): r for r in jobs}
    require(len(by_key) == len(jobs) and set(results) <= {r["row_id"] for r in jobs}, "DUPLICATE_OR_UNKNOWN_JOB")
    pairs, stats = [], {}
    for fixed in ROUTES[:2]:
        comparison = []
        for task in sorted(spec["problems"]):
            for seed in spec["base_seeds"]:
                a, f = (by_key[task, seed, route] for route in ("A", fixed))
                pair = dict(data_kind=spec["data_kind"], task=task, seed=seed, baseline=fixed,
                            de_differs_from_fixed=(a["de_effective_config_id"] != f["config_id"]
                              if fixed == "F-DE" and a.get("de_effective_config_id") and f.get("config_id") else None))
                for side, r in (("adaptive", a), ("fixed", f)):
                    for field in ("row_id", "status", "reason", "gap", "known_fe", "compute_seconds",
                                  "profile_fe", "pilot_fe", "solve_fe", "verify_fe", "config_id", "solver_id"):
                        pair[side + "_" + field] = r.get(field)
                comparison.append(pair)
        stats[fixed] = compare(comparison, spec["metric"]["tie_abs"])
        stats[fixed]["by_task"] = {
            task: compare([p for p in comparison if p["task"] == task], spec["metric"]["tie_abs"])
            for task in spec["problems"]}
        pairs.extend(comparison)
    counts = dict(Counter(r["status"] for r in jobs))
    dispatched = [r for r in jobs if r["status"] != "NOT_RUN"]
    accepted = (spec["data_kind"] == KIND and counts.get("PASS") == 63 and len(jobs) == 63
                and all(group["complete"] == 21 for group in stats.values()))
    status = "NOT_RUN" if not dispatched or spec["data_kind"] == FIXTURE else (
        "PASS" if accepted else "BLOCKED" if counts.get("BLOCKED") or counts.get("NOT_RUN") else "FAIL")
    summary = {"data_kind": spec["data_kind"], "spec_sha256": plan["spec_sha256"],
               "planned": len(jobs), "counts": counts, "p9_10": status, "comparators": stats,
               "p4_observed": "BLOCKED", "selector_activated": False,
               "costs": {r: costs([j for j in dispatched if j["route"] == r]) for r in ROUTES},
               "live_api_calls": None if counts.get("BLOCKED") else 0, "new_qualification_fe": 0,
               "total_by_phase": costs(dispatched),
               "known_fe": sum(r["known_fe"] for r in dispatched if r.get("known_fe") is not None),
               "unknown_cost_rows": sum(r.get("known_fe") is None for r in dispatched),
               "failures": dict(Counter(r["reason"] for r in dispatched if r["status"] != "PASS"))}
    return jobs, pairs, summary


def export(plan, results, folder):
    jobs, pairs, summary = tables(plan, results)
    folder.mkdir(parents=True, exist_ok=True)
    for name, rows in (("jobs.csv", jobs), ("paired.csv", pairs)):
        with (folder / name).open("w", newline="", encoding="utf-8") as file:
            fields = sorted(set().union(*(row.keys() for row in rows)))
            writer = csv.DictWriter(file, fieldnames=fields, lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    write(folder / "summary.json", summary)
    hashes = {k: sha(folder / k) for k in ("jobs.csv", "paired.csv", "summary.json")}
    write(folder / "analysis-hashes.json", hashes)
    return digest(hashes)
