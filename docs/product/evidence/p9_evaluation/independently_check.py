"""Offline cross-check of P9-10 archives. Run with the campaign Python and PLAN ROOT.
Only reads files. Gaps are taken from the ledger, without evaluating any objective.
Exit 0 means consistent evidence, regardless of observed numerical job failures.
"""
import csv
import hashlib
import json
import math
import sys
from collections import Counter
from pathlib import Path
from statistics import median

CHECKOUT = "2987e2e7854595c45bcfe2d38efdf33e41ddf90e"
ROUTES = ("F-DE", "F-ABC", "A")
LIMITS = dict(jobs=63, objective_evaluations=378000, solver_runs=105, profiles=21,
              verifications=63, qualification_fe=0, live_api_calls=0)
COSTS = "known_fe compute_seconds active_seconds wall_seconds profiles solver_runs verifications".split()
COSTS += [p + "_" + u for p in ("profile", "pilot", "solve", "verify") for u in ("fe", "seconds")]
SIDES = ("row_id status reason gap known_fe compute_seconds profile_fe pilot_fe "
         "solve_fe verify_fe config_id solver_id").split()
flags, observed = Counter(), {}


def check(condition, label):
    if not condition:
        flags[label] += 1


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def digest(obj):
    return sha(json.dumps(obj, sort_keys=True, ensure_ascii=False, allow_nan=False,
                          separators=(",", ":")).encode())


def table(path, expected):
    with path.open(encoding="utf-8", newline="") as stream:
        reader = csv.DictReader(stream)
        fields = sorted(set().union(*(row.keys() for row in expected)))
        check(sorted(reader.fieldnames) == fields, path.stem + "_columns")
        actual = list(reader)
    check(len(actual) == len(expected), path.stem + "_length")
    for record, row in zip(actual, expected):
        wanted = {k: "" if row.get(k) is None else str(row[k]) for k in fields}
        check(record == wanted, path.stem + "_row")
    return len(actual)


def read_ledger(root, plan_sha, rows, budget):
    previous, pending = plan_sha, None
    reserved, results = Counter(), []
    with (root / "usage.jsonl").open("rb") as stream:
        for line in stream:
            entry = json.loads(line)
            event = entry["event"]
            check(line.endswith(b"\n") and entry["sha256"] == digest(event)
                  and event["previous"] == previous, "ledger_chain")
            previous = entry["sha256"]
            if event["kind"] == "resume":
                check(pending is None and event["decision"].strip(), "resume_order")
                continue
            row = rows[len(results)]
            check(event["row_id"] == row["row_id"], "ledger_row")
            if event["kind"] == "reserve":
                adaptive = row["route"] == "A"
                cap = dict(jobs=1, objective_evaluations=budget["objective_evaluations"],
                           solver_runs=3 if adaptive else 1, profiles=int(adaptive),
                           verifications=1, qualification_fe=0, live_api_calls=0)
                check(pending is None and event["checkout"] == CHECKOUT and event["cap"] == cap,
                      "reservation")
                pending = event["row_id"]
                reserved.update(event["cap"])
            else:
                check(event["kind"] == "settle" and pending == event["row_id"], "settlement_order")
                pending = None
                results.append(event["result"])
    check(all(reserved[k] <= v for k, v in LIMITS.items()), "reserved_limit")
    check(pending is None and len(results) == len(rows), "unfinished_ledger")
    check(len({j["job_id"] for j in results}) == len(results), "duplicate_job")
    observed["reserved_fe"] = reserved["objective_evaluations"]
    observed["settled"] = len(results)
    observed["failed_jobs"] = sum(j["status"] == "FAIL" for j in results)
    return results


def report_costs(root, row, result, spec):
    folder = root / digest(["isolated", row["row_id"]])
    raw = (folder / "report.json").read_bytes()
    check(result["report_path"] == folder.name + "/report.json" and
          result["report_sha256"] == sha(raw), "report_file")
    err = folder / "adapter-error.json"
    check(result.get("error_sha256") == (sha(err.read_bytes()) if err.exists() else None), "adapter_file")
    report = json.loads(raw)
    facts, usage = report["facts"], report["usage"]
    identity = facts["identity"]
    check(identity["code_sha"] == result["checkout"] == CHECKOUT and
          report["job_id"] == identity["job_id"] == result["job_id"] and
          identity["execution_mode"] == "offline_fixture", "report_identity")
    check(all(d["mode"] in ("off", "observe") and d["applied"] is False
              for d in facts["selector_decision"]["decisions"]), "selector")
    check(usage["live_api_attempts"] == usage["search_invocations"] == usage["python_invocations"] == 0
          and usage["model_calls"] == usage["offline_model_calls"], "offline_calls")
    check(usage["evaluation_coverage"] == "complete" and all(usage[k] == 0 for k in (
        "reserved_compute_seconds", "unknown_compute_calls", "unmetered_compute_calls",
        "unknown_active_seconds_charged", "unknown_compute_seconds_charged", "unknown_model_calls")),
        "unknown_cost")
    for key in ("compute_seconds", "active_seconds", "model_calls", "tool_invocations"):
        check(0 <= usage[key] <= spec["per_job"][key], "job_limit_" + key)
    adaptive = row["route"] == "A"
    steps = facts["steps"]
    runs = [s for s in steps if s["tool"] == "run_solver"]
    split = 2 if adaptive else 0
    phases = dict(profile=[s for s in steps if s["tool"] == "profile_problem"],
                  pilot=runs[:split], solve=runs[split:],
                  verify=[s for s in steps if s["tool"] == "verify_solution"])
    check(len(runs) <= split + 1 and len(phases["profile"]) <= int(adaptive)
          and len(phases["verify"]) <= 1, "job_step_limit")
    if phases["profile"] or "unknown_profile_objective_evaluations" in usage:
        check(usage.get("unknown_profile_objective_evaluations") == 0, "unknown_profile")
    cost = dict(profiles=len(phases["profile"]), solver_runs=len(runs), verifications=len(phases["verify"]),
                compute_seconds=usage["compute_seconds"], active_seconds=usage["active_seconds"])
    for phase, group in phases.items():
        limit = dict(profile=500, pilot=500, solve=4499 if adaptive else 5999, verify=1)[phase]
        fe = [s["usage"]["objective_evaluations"] for s in group]
        times = [s["usage"]["compute_seconds"] for s in group]
        check(all(type(n) is int and 0 <= n <= limit for n in fe)
              and all(math.isfinite(t) and t >= 0 for t in times), "stage_cost")
        cost[phase + "_fe"], cost[phase + "_seconds"] = sum(fe), sum(times)
    cost["known_fe"] = sum(cost[k + "_fe"] for k in phases)
    check(cost["known_fe"] == usage["known_objective_evaluations"] <= spec["per_job"]["objective_evaluations"]
          and all(result[k] == v for k, v in cost.items()), "report_cost")
    check(result["data_kind"] == spec["data_kind"] and result["status"] in ("PASS", "FAIL"), "result_kind")
    if result["status"] == "PASS":
        sel = facts["selected"]
        run = sel["run"]
        check(report["status"] == "completed" and report["termination_reason"] == "final_answer"
              and result["verification"] == sel["check"]["status"] == "verified_feasible"
              and result["verification_ref"] == sel["verification_ref"]
              and result["run_ref"] == run["ref"] and result["candidate_ref"] == sel["candidate"]["ref"]
              and result["verified_objective"] == sel["check"]["objective_values"][0]
              and result["config_id"] == run["config_id"] and result["solver_id"] == run["solver_id"]
              and run["seed"] == row["seed"], "reported_result")
        check(math.isfinite(result["gap"]) and result["gap"] >= -spec["metric"]["negative_gap_tolerance"],
              "recorded_gap")
    else:
        check(result.get("gap") is None, "failed_score")
    return cost, usage["live_api_attempts"]


def costs(group):
    totals = {key: sum(row[key] for row in group) if group else None for key in COSTS}
    totals.update({key + "_rows": len(group) for key in COSTS})
    for phase in ("profile", "pilot"):
        for suffix, total in (("_fe", "known_fe"), ("_seconds", "compute_seconds")):
            key = phase + suffix
            totals[key + "_share"] = totals[key] / totals[total] if totals[total] else None
    return totals


def compare(rows):
    counts = Counter(p["outcome"] for p in rows)
    d = [p["delta"] for p in rows if p["delta"] is not None]
    return dict(planned=len(rows), complete=len(d), median_delta=median(d) if d else None,
                **{k: counts[k] for k in ("win", "tie", "loss", "incomplete")})


def pair_table(jobs, spec):
    by_key = {(j["task"], j["seed"], j["route"]): j for j in jobs}
    check(len(by_key) == len(jobs), "duplicate_route")
    stats, pairs = {}, []
    for route in ROUTES[:2]:
        section = []
        for task in sorted(spec["problems"]):
            for seed in spec["base_seeds"]:
                a, f = by_key[task, seed, "A"], by_key[task, seed, route]
                p = dict(data_kind=spec["data_kind"], task=task, seed=seed, baseline=route,
                         de_differs_from_fixed=None, delta=None, outcome="incomplete")
                if route == "F-DE" and a.get("de_effective_config_id") and f.get("config_id"):
                    p["de_differs_from_fixed"] = a["de_effective_config_id"] != f["config_id"]
                for name, job in (("fixed", f), ("adaptive", a)):
                    p.update({name + "_" + k: job.get(k) for k in SIDES})
                if a.get("gap") is not None and f.get("gap") is not None:
                    d = a["gap"] - f["gap"]
                    p.update(delta=d, outcome="tie" if abs(d) <= spec["metric"]["tie_abs"]
                             else "win" if d < 0 else "loss")
                section.append(p)
        stats[route] = compare(section)
        stats[route]["by_task"] = {t: compare([p for p in section if p["task"] == t])
                                   for t in spec["problems"]}
        pairs.extend(section)
    return pairs, stats


def audit(plan_path, root):
    raw = plan_path.read_bytes()
    plan = json.loads(raw)
    spec, rows = plan["spec"], plan["rows"]
    check(spec["data_kind"] == "local_synthetic_functions" and spec["limits"] == LIMITS
          and len(rows) == LIMITS["jobs"] and digest(spec) == plan["spec_sha256"], "plan")
    for index, row in enumerate(rows, 1):
        check(row["ordinal"] == index and row["row_id"] == digest(
            [plan["spec_sha256"], row["task"], row["seed"], row["route"]])
            and row["model_hash"] == digest(spec["problems"][row["task"]]["model"]), "plan_row")
    if (root / "authorized.json").exists():
        check(json.loads((root / "authorized.json").read_bytes()) ==
              dict(plan_sha256=sha(raw), limits=LIMITS, checkout=CHECKOUT), "authorization")
    results = read_ledger(root, sha(raw), rows, spec["per_job"])
    jobs, dispatched, live = [], [], 0
    for i, row in enumerate(rows):
        job = {k: v for k, v in row.items() if k != "stage_seeds"}
        job["data_kind"] = spec["data_kind"]
        if i < len(results):
            result = results[i]
            cost, attempts = report_costs(root, row, result, spec)
            live += attempts
            check(not set(row).intersection(result), "reserved_columns")
            job.update(result)
            dispatched.append({**job, **cost})
        else:
            job.update(status="NOT_RUN", reason="NOT_DISPATCHED")
        jobs.append(job)
    totals = costs(dispatched)
    observed.update(reports=len(dispatched), live_api_attempts=live,
                    **{k: totals[k] for k in ("known_fe", "solver_runs", "verifications", "profiles")})
    check(live == 0 and all((totals[k] or 0) <= LIMITS[k] for k in ("profiles", "solver_runs", "verifications"))
          and (totals["known_fe"] or 0) <= LIMITS["objective_evaluations"], "campaign_limits")
    observed["jobs_csv"] = table(root / "jobs.csv", jobs)
    pairs, stats = pair_table(jobs, spec)
    observed["paired_csv"] = table(root / "paired.csv", pairs)
    observed["incomplete_pairs"] = sum(p["outcome"] == "incomplete" for p in pairs)
    counts = Counter(j["status"] for j in jobs)
    status = ("NOT_RUN" if not dispatched else "BLOCKED" if counts["NOT_RUN"] else "PASS"
              if counts["PASS"] == 63 and all(s["complete"] == 21 for s in stats.values()) else "FAIL")
    expected = dict(planned=len(rows), counts=dict(counts), data_kind=spec["data_kind"],
                    spec_sha256=plan["spec_sha256"], p9_10=status, comparators=stats,
                    failures=dict(Counter(r["reason"] for r in results if r["status"] == "FAIL")),
                    costs={r: costs([j for j in dispatched if j["route"] == r]) for r in ROUTES},
                    total_by_phase=totals, known_fe=totals["known_fe"] or 0, unknown_cost_rows=0,
                    live_api_calls=live, new_qualification_fe=0, selector_activated=False, p4_observed="BLOCKED")
    summary = json.loads((root / "summary.json").read_bytes())
    for k, value in expected.items():
        check(k in summary and summary[k] == value, "summary_" + k)
    if (root / "analysis-hashes.json").exists():
        check(json.loads((root / "analysis-hashes.json").read_bytes()) ==
              {k: sha((root / k).read_bytes()) for k in ("jobs.csv", "paired.csv", "summary.json")}, "analysis_files")


if __name__ == "__main__":
    try:
        audit(Path(sys.argv[1]), Path(sys.argv[2]))
    except Exception as exc:
        flags["check_interrupted_" + type(exc).__name__] += 1
    print(json.dumps(dict(observed=observed, inconsistencies=dict(flags),
                          consistent=not flags, oracle_used=False), sort_keys=True))
    sys.exit(int(bool(flags)))
