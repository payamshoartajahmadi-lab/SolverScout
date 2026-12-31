"""P9 append-only reservations and report-only adjudication. No numerical worker imports."""
import json
import math
import os

from .p9_analysis import gap, reference
from .p9_binding import bind
from .p9_plan import digest, read, require, sha


def inputs(spec, row):
    model = spec["problems"][row["task"]]["model"]
    require(digest(model) == row["model_hash"], "MODEL_CHANGED")
    return dict(problem=model, seed=row["seed"], route=row["route"], cards=spec["cards"])


def allocation(row):
    adaptive = row["route"] == "A"
    return dict(objective_evaluations=6000, solver_runs=3 if adaptive else 1, profiles=int(adaptive),
                verifications=1, qualification_fe=0, live_api_calls=0, jobs=1)


def usage(report, row, budget):
    u = report["usage"]
    fe = u["known_objective_evaluations"]
    require(type(fe) is int and fe >= 0 and u["evaluation_coverage"] == "complete"
            and all(u[k] == 0 for k in ("reserved_compute_seconds", "unknown_compute_calls",
                "unmetered_compute_calls", "unknown_active_seconds_charged", "unknown_compute_seconds_charged",
                "unknown_model_calls")), "UNKNOWN_SETTLEMENT")
    require(u["live_api_attempts"] == u["search_invocations"] == u["python_invocations"] == 0
            and u["model_calls"] == u["offline_model_calls"], "NON_FIXTURE_CALL")
    for field in ("compute_seconds", "active_seconds", "model_calls", "tool_invocations"):
        require(type(u[field]) in (int, float) and math.isfinite(u[field]) and 0 <= u[field] <= budget[field],
                "LIMIT_EXCEEDED")
    steps = report["facts"]["steps"]
    runs = [s for s in steps if s["tool"] == "run_solver"]
    profiles = [s for s in steps if s["tool"] == "profile_problem"]
    checks = [s for s in steps if s["tool"] == "verify_solution"]
    # Fixed routes do not emit a profile counter. A dispatched profile must have one.
    if profiles or "unknown_profile_objective_evaluations" in u:
        require(u.get("unknown_profile_objective_evaluations") == 0, "UNKNOWN_PROFILE_USAGE")
    cap = allocation(row)
    require(len(runs) <= cap["solver_runs"] and len(profiles) <= cap["profiles"]
            and len(checks) <= cap["verifications"] and fe <= cap["objective_evaluations"], "LIMIT_EXCEEDED")
    n = 2 if row["route"] == "A" else 0
    phases = dict(profile=profiles, pilot=runs[:n], solve=runs[n:], verify=checks)
    costs = {}
    for phase, group in phases.items():
        limit = {"profile": 500, "pilot": 500, "solve": 4499 if n else 5999, "verify": 1}[phase]
        amounts = [s["usage"]["objective_evaluations"] for s in group]
        times = [s["usage"]["compute_seconds"] for s in group]
        require(all(type(v) is int and 0 <= v <= limit for v in amounts)
                and all(math.isfinite(v) and v >= 0 for v in times), "INVALID_STAGE_USAGE")
        costs[phase + "_fe"] = sum(amounts)
        costs[phase + "_seconds"] = sum(times)
    require(sum(costs[p + "_fe"] for p in phases) == fe, "UNKNOWN_SETTLEMENT")
    return dict(known_fe=fe, compute_seconds=u["compute_seconds"], active_seconds=u["active_seconds"],
                profiles=len(profiles), solver_runs=len(runs), verifications=len(checks), **costs)


def adjudicate(spec, row, folder, oracle, checkout, seconds):
    """No analyst values are read until the worker has exited and left a report."""
    report_file = folder / "report.json"
    failure = folder / "adapter-error.json"
    info = dict(data_kind=spec["data_kind"], checkout=checkout, wall_seconds=seconds,
                report_sha256=sha(report_file), report_path=folder.name + "/report.json",
                error_sha256=sha(failure) if failure.exists() else None)
    report = read(report_file)
    facts = report["facts"]
    info["job_id"] = report["job_id"]
    info.update(usage(report, row, spec["per_job"]))
    identity = facts["identity"]
    require(identity["code_sha"] == checkout and identity["job_id"] == info["job_id"]
            and identity["execution_mode"] == "offline_fixture", "JOB_VERSION_DRIFT")
    require(all(d["mode"] in ("off", "observe") and d["applied"] is False
                for d in facts["selector_decision"]["decisions"]), "SELECTOR_ACTIVE")
    values = reference(spec, oracle)
    if report["status"] != "completed":
        code = read(failure)["code"] if failure.exists() else report["termination_reason"]
        require(code not in ("P2_CONFIG_OUTSIDE_FROZEN_PLAN", "FROZEN_PAIR_UNAVAILABLE"), "CONFIG_DRIFT")
        return dict(info, status="FAIL", reason=code)
    try:
        bound = bind(report, **inputs(spec, row))
    except ValueError as exc:
        # A detached output can never be scored. Version / settlement errors must halt.
        require(str(exc) not in {"USAGE_MISMATCH", "FIXED_CONFIGURATION", "PROFILE_RECOMMENDATION",
                                "PROBLEM_MISMATCH", "ADAPTIVE_SETTLEMENT"}, str(exc))
        return dict(info, status="FAIL", reason=str(exc))
    score = gap(bound["verified_objective"], values[row["task"]], spec["metric"])
    return info | bound | dict(status="PASS", reason=None, gap=score, verification="verified_feasible")


class Ledger:
    """Each reservation consumes its full allowance permanently, even on failure."""

    def __init__(self, plan, plan_sha, root):
        self.plan, self.path, self.root = plan, root / "usage.jsonl", root
        self.last = plan_sha
        self.results = {}
        self.pending = None
        self.spent = {k: 0 for k in plan["spec"]["limits"]}
        self.jobs = set()
        for line in self.path.read_bytes().splitlines(keepends=True):
            require(line.endswith(b"\n"), "TRUNCATED_LEDGER")
            entry = json.loads(line)
            self._apply(entry)

    def _apply(self, entry):
        require(digest(entry["event"]) == entry["sha256"]
                and entry["event"]["previous"] == self.last, "CHAIN_BROKEN")
        event = entry["event"]
        kind = event["kind"]
        if kind == "resume":
            require(self.pending is None and event["decision"].strip(), "RESUME_NOT_ALLOWED")
        elif kind == "reserve":
            require(self.pending is None and len(self.results) < len(self.plan["rows"]),
                    "RESERVATION_UNAVAILABLE")
            row = self.plan["rows"][len(self.results)]
            require(event["row_id"] == row["row_id"] and event["cap"] == allocation(row), "ROW_OR_CAP_CHANGED")
            for k, limit in self.plan["spec"]["limits"].items():
                require(self.spent[k] + event["cap"][k] <= limit, "LIMIT_EXCEEDED")
            for k in self.spent:
                self.spent[k] += event["cap"][k]
            self.pending = event
        else:
            require(kind == "settle" and self.pending and event["row_id"] == self.pending["row_id"],
                    "NO_MATCHING_RESERVATION")
            row_id = event["row_id"]
            result = event["result"]
            require(type(result.get("known_fe")) is int and 0 <= result["known_fe"] <= self.pending["cap"]["objective_evaluations"],
                    "UNKNOWN_SETTLEMENT")
            require(result["checkout"] == self.pending["checkout"] and result["job_id"] not in self.jobs
                    and result["status"] in ("PASS", "FAIL"), "DUPLICATE_OR_INVALID_RESULT")
            self.jobs.add(result["job_id"])
            self.results[row_id] = result
            self.pending = None
        self.last = entry["sha256"]

    def append(self, kind, **metadata):
        event = dict(kind=kind, previous=self.last, **metadata)
        entry = dict(event=event, sha256=digest(event))
        data = json.dumps(entry, sort_keys=True, allow_nan=False).encode() + b"\n"
        self._apply(entry)
        with self.path.open("ab") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())

    def reserve(self, row, checkout):
        self.append("reserve", row_id=row["row_id"], checkout=checkout, cap=allocation(row))

    def folder(self, row):
        return self.root / digest(["isolated", row["row_id"]])

    def display(self):
        records = self.results.copy()
        if self.pending:
            records[self.pending["row_id"]] = dict(status="BLOCKED", reason="UNSETTLED_RESERVATION", known_fe=None)
        return records

    def audit(self, oracle):
        for row in self.plan["rows"][:len(self.results)]:
            saved = self.results[row["row_id"]]
            folder = self.folder(row)
            require(saved["report_sha256"] == sha(folder / "report.json"), "REPORT_CHANGED")
            rebuilt = adjudicate(self.plan["spec"], row, folder, oracle, saved["checkout"], saved["wall_seconds"])
            require(digest(rebuilt) == digest(saved), "REPLAY_MISMATCH")
        return self.display()
