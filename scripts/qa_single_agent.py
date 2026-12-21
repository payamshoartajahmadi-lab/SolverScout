"""Plan or execute the separately authorized A1–A5 native-tool campaign."""

from __future__ import annotations

import argparse
from collections import defaultdict
import csv
from datetime import UTC, datetime
from hashlib import sha256
import io
import json
from math import isclose
import os
from pathlib import Path
import secrets
import sqlite3
from statistics import median
import subprocess
import sys
from uuid import uuid4

from filelock import FileLock, Timeout

from agent_a2_sources import prepare_a2_sources

from p_mc_optimizer.agent import storage
from p_mc_optimizer.agent.compute.settings import (
    ComputeSettings, load_compute_settings, runtime_health, save_compute_settings,
)
from p_mc_optimizer.agent.contracts import Budget, CreateJob
from p_mc_optimizer.agent.problems import AgentProblem, numeric
from p_mc_optimizer.agent.sources import freeze_policy, search_sources
from p_mc_optimizer.application.errors import ApiError
from p_mc_optimizer.runtime_provenance import canonical_bytes, source_manifest


ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "agent_acceptance"
CASES = ("A1", "A2", "A3", "A4", "A5")
BUDGET = Budget(model_calls=8).model_dump()
TOTAL_SENDS = 40
ATTEMPT_SENDS = 8
A2_SEEDS = (1405, 1406)
A2_QUOTA = 3000
A2_SOLVERS = ("de.original", "pso.original")
A2_REFERENCE = 1e-5
A2_TIE_ATOL = 1e-12
ASSIGNMENT = {"A": "job2", "B": "job1", "C": "job3"}
BASE_SEED = 1405
CAMPAIGN_SCHEMA = "solverscout.agent.campaign/1"


def now():
    return datetime.now(UTC).isoformat()


def digest(data):
    return sha256(canonical_bytes(data)).hexdigest()


def save_document(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    # Never replace evidence for a completed attempt or an earlier plan.
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(data, stream, ensure_ascii=False, allow_nan=False, indent=2)
        stream.write("\n")


def write_text(path, text):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(text)


def fixture_spec():
    names = [f"{case}.txt" for case in CASES] + ["A5-answer.txt", "assignment_costs.csv"]
    files = {name: sha256((FIXTURES / name).read_bytes()).hexdigest() for name in names}
    return {"files": files, "reference": {
        "A1": {"x": 3, "objective": 2, "x_atol": 1e-4, "objective_atol": 1e-8,
               "search_allowed": False, "solver_runs": 1},
        "A2": {"x": [1.25, -0.75, 2.5], "objective_at_most": A2_REFERENCE, "solver_ids": list(A2_SOLVERS),
               "seeds_per_solver": list(A2_SEEDS), "solver_FE_per_run": A2_QUOTA, "solver_FE_total": 12000,
               "tie_atol": A2_TIE_ATOL, "tiebreak": "ascending solver_id", "score": "median_original_objective"},
        "A3": {"values": {"A": 2, "B": 2}, "profit": 160},
        "A4": {"mapping": ASSIGNMENT, "cost": 9},
        "A5": {"values": {"A": 2, "B": 2}, "profit": 160, "same_job_after_process_restart": True},
    }}


def checkout(expected_sha):
    def git(*args):
        return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()
    head = git("rev-parse", "HEAD")
    if expected_sha != head:
        raise ValueError("TESTED_SHA_MISMATCH: supply the full tested current commit SHA")
    tracked = git("status", "--porcelain", "--untracked-files=no", "--", "src", "runtime", "tests", "scripts",
                  "schemas", "ui", "pyproject.toml", "requirements.lock", "run_server.py")
    if tracked:
        raise ValueError("TESTED_SOURCE_DIRTY: runtime, runner and fixture files must match the tested commit")
    paths = ["runtime", "tests/fixtures/agent_acceptance", "src/p_mc_optimizer/agent", "scripts"]
    if git("ls-files", "--others", "--exclude-standard", "--", *paths):
        raise ValueError("TESTED_SOURCE_DIRTY: untracked files in the runtime, fixture or runner directories")
    return {"tested_sha": head, "source_manifest_sha256": digest(source_manifest())}


class Ledger:
    """The one ledger for every attempt in one isolated campaign directory."""

    def __init__(self, directory):
        self.directory = directory
        self.path = directory / "campaign.sqlite3"

    def connect(self):
        if not self.path.is_file():
            raise ValueError("CAMPAIGN_LEDGER_MISSING")
        conn = sqlite3.connect(self.path, timeout=5)
        conn.row_factory = sqlite3.Row
        return conn

    def initialize(self, campaign_id):
        self.directory.mkdir(mode=0o700, exist_ok=True)
        if self.path.exists():
            raise ValueError("CAMPAIGN_ALREADY_INITIALIZED")
        with sqlite3.connect(self.path) as conn:
            conn.executescript("""
                CREATE TABLE campaign (id TEXT PRIMARY KEY, schema_version TEXT NOT NULL);
                CREATE TABLE plans (revision INTEGER PRIMARY KEY, digest TEXT UNIQUE NOT NULL,
                                    document TEXT NOT NULL);
                CREATE TABLE attempts (case_id TEXT NOT NULL, number INTEGER NOT NULL, job_id TEXT UNIQUE,
                    plan_revision INTEGER NOT NULL, status TEXT NOT NULL, authorization_digest TEXT NOT NULL,
                    created_at TEXT NOT NULL, pre_answer TEXT, PRIMARY KEY(case_id,number));
                CREATE TABLE send_charges (call_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, charged_at TEXT NOT NULL);
                CREATE TABLE a2_solver_admissions (job_id TEXT NOT NULL, solver TEXT NOT NULL, seed INTEGER NOT NULL,
                    evaluation_limit INTEGER NOT NULL, charged_at TEXT NOT NULL, PRIMARY KEY(job_id,solver,seed));
            """)
            conn.execute("INSERT INTO campaign VALUES (?,?)", (campaign_id, CAMPAIGN_SCHEMA))

    def plan(self, revision=None):
        with self.connect() as conn:
            row = (conn.execute("SELECT * FROM plans ORDER BY revision DESC LIMIT 1").fetchone() if revision is None
                   else conn.execute("SELECT * FROM plans WHERE revision=?", (revision,)).fetchone())
        if not row:
            raise ValueError("CAMPAIGN_PLAN_MISSING")
        data = json.loads(row["document"])
        if digest(data) != row["digest"]:
            raise ValueError("CAMPAIGN_PLAN_DIGEST_MISMATCH")
        return data

    def record_plan(self, plan):
        with self.connect() as conn:
            conn.execute("INSERT INTO plans VALUES (?,?,?)",
                         (plan["revision"], digest(plan), canonical_bytes(plan).decode()))
        save_document(self.directory / f"plan-r{plan['revision']:03}.json", plan | {"plan_sha256": digest(plan)})

    def attempt(self, case):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM attempts WHERE case_id=? ORDER BY number DESC LIMIT 1",
                               (case,)).fetchone()
        return dict(row) if row else None

    def bind(self, case, revision, authorization_digest, retry):
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            previous = conn.execute("SELECT * FROM attempts WHERE case_id=? ORDER BY number DESC LIMIT 1",
                                    (case,)).fetchone()
            if previous:
                can_retry = previous["status"] == "FAIL" or (
                    previous["status"] == "PASS" and previous["plan_revision"] < revision)
                if not retry or not can_retry:
                    raise ValueError("ATTEMPT_ALREADY_EXISTS: a retry needs a known failure or revised plan")
            elif any(not conn.execute("SELECT 1 FROM attempts WHERE case_id=? AND status IN ('PASS','FAIL')", (prior,)).fetchone()
                     for prior in CASES[:CASES.index(case)]):
                raise ValueError("CAMPAIGN_CASE_ORDER: execute A1 through A5 in order")
            remaining = TOTAL_SENDS - conn.execute("SELECT count(*) FROM send_charges").fetchone()[0]
            if remaining <= 0:
                raise ValueError("CAMPAIGN_SEND_CAP")
            item = (case, previous["number"] + 1 if previous else 1, None, revision, "creating",
                    authorization_digest, now(), None)
            conn.execute("INSERT INTO attempts VALUES (?,?,?,?,?,?,?,?)", item)
        return self.attempt(case)

    def mark(self, attempt, status, job=None, pre_answer=None):
        with self.connect() as conn:
            conn.execute(
                """UPDATE attempts SET status=?, job_id=COALESCE(?,job_id),
                   pre_answer=COALESCE(?,pre_answer) WHERE case_id=? AND number=?""",
                (status, job, json.dumps(pre_answer, ensure_ascii=False) if pre_answer else None,
                 attempt["case_id"], attempt["number"]),
            )

    def charge(self, job_id, call_id):
        """Record the reservation immediately before the native provider dispatch."""
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            attempt = conn.execute("SELECT status FROM attempts WHERE job_id=?", (job_id,)).fetchone()
            if attempt is None or attempt["status"] != "running":
                raise ApiError(409, "UNBOUND_CAMPAIGN_JOB", "کار فعال به این کمپین متصل نیست.")
            used = conn.execute("SELECT count(*) FROM send_charges").fetchone()[0]
            case_used = conn.execute("SELECT count(*) FROM send_charges WHERE job_id=?", (job_id,)).fetchone()[0]
            if used >= TOTAL_SENDS or case_used >= ATTEMPT_SENDS:
                raise ApiError(409, "CAMPAIGN_SEND_CAP", "سقف ارسال کمپین یا این تلاش تمام شده است.")
            if conn.execute("SELECT 1 FROM send_charges WHERE call_id=?", (call_id,)).fetchone():
                raise ApiError(409, "DUPLICATE_CAMPAIGN_SEND", "ارسال رزروشده دوباره انجام نمی‌شود.")
            conn.execute("INSERT INTO send_charges VALUES (?,?,?)", (call_id, job_id, now()))

    def guard_tool(self, job, tool, args, usage):
        """Validate the frozen A2 quota before starting a numerical executor."""
        job_id = job["job_id"]
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            attempt = conn.execute("SELECT case_id,status FROM attempts WHERE job_id=?", (job_id,)).fetchone()
            if attempt is None or attempt["status"] != "running":
                raise ApiError(409, "UNBOUND_CAMPAIGN_JOB", "کار فعال به این کمپین متصل نیست.")
            if attempt["case_id"] != "A2":
                return
            if tool == "run_python":
                raise ApiError(422, "A2_REQUIRES_FE_METERED_SOLVER", "سناریوی A2 به حل‌گر دارای شمارندهٔ FE نیاز دارد.")
            if tool != "run_solver":
                return
            solver, seed, quota = args.get("solver_id"), args.get("seed"), args.get("evaluation_limit")
            if solver not in A2_SOLVERS or type(seed) is not int or seed not in A2_SEEDS:
                raise ApiError(422, "A2_SOLVER_OR_SEED_OUTSIDE_FROZEN_PLAN", "روش یا بذر با برنامهٔ A2 منطبق نیست.")
            if type(quota) is not int or quota != A2_QUOTA:
                raise ApiError(422, "A2_EVALUATION_LIMIT_MISMATCH", "سقف هر اجرای A2 باید برابر ۳۰۰۰ FE باشد.")
            if conn.execute("SELECT 1 FROM a2_solver_admissions WHERE job_id=? AND solver=? AND seed=?",
                            (job_id, solver, seed)).fetchone():
                raise ApiError(409, "A2_DUPLICATE_SOLVER_SEED", "این جفت روش و بذر قبلاً پذیرفته شده است.")
            reserved = conn.execute("SELECT COALESCE(sum(evaluation_limit),0) FROM a2_solver_admissions WHERE job_id=?",
                                    (job_id,)).fetchone()[0]
            if reserved + quota > 12000:
                raise ApiError(409, "A2_SOLVER_FE_CAP", "سقف ۱۲٬۰۰۰ FE حل‌گر در A2 تمام شده است.")
            conn.execute("INSERT INTO a2_solver_admissions VALUES (?,?,?,?,?)", (job_id, solver, seed, quota, now()))

    def status(self):
        with self.connect() as conn:
            attempts = [dict(row) for row in conn.execute(
                "SELECT case_id,number,job_id,plan_revision,status,created_at FROM attempts ORDER BY rowid")]
            calls = [dict(row) for row in conn.execute("SELECT * FROM send_charges ORDER BY rowid")]
            a2_admissions = [dict(row) for row in conn.execute("SELECT * FROM a2_solver_admissions ORDER BY rowid")]
        return {"campaign_send_cap": TOTAL_SENDS, "attempt_send_cap": ATTEMPT_SENDS,
                "charged_sends": len(calls), "remaining_sends": TOTAL_SENDS - len(calls),
                "attempts": attempts, "charge_journal": calls, "a2_solver_admissions": a2_admissions}


def application(directory, ledger):
    from p_mc_optimizer.api.app import create_app

    token = secrets.token_urlsafe(32)
    return create_app(directory, token, agent_campaign_guard=ledger.charge,
                      agent_campaign_tool_guard=ledger.guard_tool, agent_autostart=False), token


def runtime_preflight(app, a2):
    from p_mc_optimizer.agent.engine import Engine

    blocks = []
    engine = app.state.agent
    if not isinstance(engine, Engine):
        raise ValueError("CAMPAIGN_ENGINE_NOT_BOUND")
    try:
        profile = app.state.gateway.agent_profile()
        if profile.get("legacy_connection_test_status") != "passed":
            blocks.append("LEGACY_CONNECTION_PROOF_REQUIRED")
    except ApiError as error:
        profile = None
        blocks.append(error.error_code)
    backend = load_compute_settings(engine.repo.data_dir).backend
    runtime = runtime_health(backend, engine.repo.data_dir)
    if not runtime["available"]:
        blocks.append(runtime["reason_code"] or "COMPUTE_RUNTIME_UNAVAILABLE")
    local_proof = search_sources(
        app.state.library, app.state.search_settings,
        freeze_policy(app.state.search_settings, a2["source_policy_id"],
                      source_ids=a2["source_ids"], allow_web=False, allow_stale=True),
        {"query": "OriginalDE OriginalPSO", "mode": "local", "limit": 2},
        15, lambda: False, lambda: False, invocation_id="a2-offline-preflight",
    )
    expected = {row["source_id"]: [row["text_sha256"], row["class_section"]] for row in a2["snapshots"]}
    found = {row["source_id"]: [row["document_sha256"], row["section"]] for row in local_proof["passages"]}
    if found != expected:
        blocks.append("A2_OFFICIAL_SNAPSHOT_NOT_READY")
    a2_problem = {
        "variables": [{"name": name, "type": "real", "lower": -5, "upper": 5} for name in ("x1", "x2", "x3")],
        "objectives": [{"name": "f", "sense": "minimize",
                        "expression": "(x1-1.25)**2+2*(x2+0.75)**2+0.5*(x3-2.5)**2"}],
    }
    available = {row["id"]: row for row in numeric.capabilities(a2_problem, data_dir=engine.repo.data_dir)}
    bindings = [available.get(name) for name in A2_SOLVERS]
    if any(not row or not row["available"] or row["supports"].get("evaluation_accounting") != "metered"
           for row in bindings):
        blocks.append("A2_FE_METERED_SOLVERS_UNAVAILABLE")
    return {"blocks": blocks, "profile": profile, "python_runtime": runtime, "a2_solvers": bindings,
            "a2_retrieval_proof": {"expected": expected, "observed": found, "network_requests": 0}}


def plan_campaign(directory, expected_sha, profile_source, revise, python_backend=None):
    code = checkout(expected_sha)
    directory = directory.resolve()
    ledger = Ledger(directory / "agent-campaign")
    if revise:
        previous = ledger.plan()
        if any(row["status"] in {"creating", "running", "waiting_user", "INTERRUPTED"}
               for row in ledger.status()["attempts"]):
            raise ValueError("CAMPAIGN_HAS_UNFINISHED_ATTEMPT")
        campaign_id, revision = previous["campaign_id"], previous["revision"] + 1
        if profile_source:
            raise ValueError("PROFILE_ALREADY_BOUND_TO_CAMPAIGN_DIRECTORY")
    else:
        if directory.exists() and any(directory.iterdir()):
            raise ValueError("CAMPAIGN_DATA_DIRECTORY_MUST_BE_EMPTY")
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        campaign_id, revision = str(uuid4()), 1
        ledger.initialize(campaign_id)
    if profile_source is not None:
        from qa_narrative_v3 import copy_profile_tables
        from p_mc_optimizer.persistence import Repository

        copy_profile_tables(profile_source.resolve(), Repository(directory))
    if python_backend is not None:
        save_compute_settings(directory, ComputeSettings(backend=python_backend))
    app, _ = application(directory, ledger)
    a2 = prepare_a2_sources(app.state.library, app.state.search_settings)
    preflight = runtime_preflight(app, a2)
    inputs = fixture_spec()
    if revise and (previous["inputs"] != inputs or previous["sources_A2"] != a2):
        raise ValueError("CAMPAIGN_INPUTS_OR_SNAPSHOTS_CHANGED")
    plan = {
        "schema_version": CAMPAIGN_SCHEMA, "campaign_id": campaign_id,
        "revision": revision, "frozen_at_utc": now(), **code, "inputs": inputs,
        "scenario_order": list(CASES), "base_seed": BASE_SEED, "job_budget": BUDGET,
        "campaign_model_send_cap": TOTAL_SENDS, "attempt_model_send_cap": ATTEMPT_SENDS,
        "sources_A2": a2, "preflight": preflight,
        "status": "BLOCKED" if preflight["blocks"] else "AWAITING_LIVE_AUTHORIZATION",
        "connection_test_sends": 0, "qa_preflight_model_sends": 0, "qa_preflight_solver_runs": 0,
    }
    ledger.record_plan(plan)
    return plan | {"plan_sha256": digest(plan)}


def verify_frozen_plan(ledger, supplied_hash):
    plan = ledger.plan()
    if plan["schema_version"] != CAMPAIGN_SCHEMA or digest(plan) != supplied_hash:
        raise ValueError("CAMPAIGN_PLAN_NOT_CONFIRMED")
    if (plan["campaign_model_send_cap"] != TOTAL_SENDS or plan["attempt_model_send_cap"] != ATTEMPT_SENDS
            or plan["base_seed"] != BASE_SEED or plan["job_budget"] != BUDGET
            or plan["inputs"] != fixture_spec() or plan["scenario_order"] != list(CASES)):
        raise ValueError("CAMPAIGN_POLICY_MISMATCH")
    checkout_state = checkout(plan["tested_sha"])
    if plan["source_manifest_sha256"] != checkout_state["source_manifest_sha256"]:
        raise ValueError("CAMPAIGN_SOURCE_MANIFEST_MISMATCH")
    if plan["preflight"]["blocks"]:
        raise ValueError("LIVE_BLOCKED: " + ", ".join(plan["preflight"]["blocks"]))
    return plan


def close_number(value, expected, atol=1e-8):
    return type(value) in (int, float) and isclose(value, expected, rel_tol=0, abs_tol=atol)


def affine_delta(lhs, rhs):
    constant_a, coefficients_a = lhs.affine()
    constant_b, coefficients_b = rhs.affine()
    terms = {key: coefficients_a.get(key, 0) - coefficients_b.get(key, 0)
             for key in coefficients_a.keys() | coefficients_b.keys()}
    return constant_a - constant_b, {key: value for key, value in terms.items() if value}


def production_checks(model, point, objective):
    variables = {v.name: (v.type, v.lower, v.upper) for v in model.variables}
    rows = set()
    for constraint, (lhs, rhs) in zip(model.constraints, model.constraint_expressions, strict=True):
        constant, terms = affine_delta(lhs, rhs)
        if constraint.relation == "ge":
            constant, terms = -constant, {key: -value for key, value in terms.items()}
        if constraint.relation in {"le", "ge"} and constant < 0:
            scale = -constant / 8
            rows.add(tuple(terms.get(name, 0) / scale for name in ("A", "B")))
    return {
        "integer_nonnegative_no_invented_upper": variables == {"A": ("integer", 0, None), "B": ("integer", 0, None)},
        "two_actual_constraints": len(model.constraints) == 2 and rows == {(2, 1), (1, 3)},
        "profit_model": model.objectives[0].sense == "maximize"
        and model.objective_expressions[0].affine() == (0, {"A": 30, "B": 50}),
        "verified_point_and_profit": set(point) == {"A", "B"} and close_number(point["A"], 2)
        and close_number(point["B"], 2) and close_number(objective, 160),
    }


def assignment_checks(model, point, objective, upload_ref):
    records = list(csv.DictReader(io.StringIO((FIXTURES / "assignment_costs.csv").read_text())))
    cost = {(row["worker"], job): int(value) for row in records for job, value in row.items() if job != "worker"}
    by_value = {value: key for key, value in cost.items()}
    constant, terms = model.objective_expressions[0].affine()
    variable_names = {variable.name for variable in model.variables}
    source_coefficients = (model.objectives[0].sense == "minimize" and constant == 0
                           and terms.keys() == variable_names and set(terms.values()) == set(by_value)
                           and len(terms) == len(cost) and upload_ref in model.data_refs)
    mapping_by_variable = {name: by_value[value] for name, value in terms.items() if value in by_value}
    selected = {mapping_by_variable[name] for name, value in point.items()
                if name in mapping_by_variable and close_number(value, 1)}
    expected_groups = {
        frozenset(key for key in cost if key[index] == label)
        for index, labels in enumerate(({key[0] for key in cost}, {key[1] for key in cost})) for label in labels
    }
    groups = set()
    for constraint, (lhs, rhs) in zip(model.constraints, model.constraint_expressions, strict=True):
        offset, weights = affine_delta(lhs, rhs)
        if (constraint.relation == "eq" and offset != 0 and weights.keys() <= mapping_by_variable.keys()
                and all(coef == -offset for coef in weights.values())):
            groups.add(frozenset(mapping_by_variable[name] for name in weights))
    return {
        "binary_model": len(model.variables) == 9 and all(
            (variable.type, variable.lower, variable.upper) == ("binary", 0, 1) for variable in model.variables),
        "coefficients_match_original_csv": source_coefficients,
        "worker_and_job_equalities": groups == expected_groups and len(model.constraints) == 6,
        "assignment_and_independent_csv_cost": selected == set(ASSIGNMENT.items())
        and sum(cost[key] for key in selected) == 9 and close_number(objective, 9),
    }


def comparison_checks(report, a2, point, objective, final):
    records = report["facts"]["records"]
    runs = [row for row in records if row["kind"] == "run"]
    checks = {"four_real_runs": len(runs) == 4, "A2_FE_scope": False,
              "two_registered_methods_two_seeds": False, "start_to_finish_comparison": False,
              "verified_best_value": close_number(objective, objective) and objective <= A2_REFERENCE}
    by_method = defaultdict(list)
    candidates = {row["ref"]: row for row in records if row["kind"] == "candidate"}
    for run in runs:
        by_method[run.get("solver_id")].append(run)
    checks["two_registered_methods_two_seeds"] = set(by_method) == set(A2_SOLVERS) and all(
        sorted(run.get("seed", -1) for run in rows) == list(A2_SEEDS) for rows in by_method.values()
    )
    fe_counts = [run.get("usage", {}).get("objective_evaluations") for run in runs]
    checks["A2_FE_scope"] = len(fe_counts) == 4 and all(
        type(n) is int and 0 < n <= A2_QUOTA for n in fe_counts) and sum(fe_counts) <= 12000
    rankable = bool(runs) and all(run.get("status") == "succeeded" and run.get("trusted")
        and run.get("history_complete") and run.get("termination_reason") in {"evaluation_budget", "solver_stop", "budget_exhausted"}
        and run.get("evaluation_limit") == A2_QUOTA and len(run.get("candidate_refs", [])) == 1
        and run["candidate_refs"][0] in candidates for run in runs)
    checks["all_runs_rankable"] = rankable
    checks["best_point_origin_from_record"] = False
    if rankable and checks["two_registered_methods_two_seeds"]:
        observed = {method: [candidates[run["candidate_refs"][0]]["reported_objective_values"][0]
                             for run in records] for method, records in by_method.items()}
        scores = {method: median(values) for method, values in observed.items()}
        best_score = min(scores.values())
        winner = min(method for method, score in scores.items() if abs(score - best_score) <= A2_TIE_ATOL)
        checks["best_point_origin_from_record"] = isclose(objective, min(map(min, observed.values())),
                                                          abs_tol=1e-8, rel_tol=0)
        checks["start_to_finish_comparison"] = any(row.get("status") == "complete" and row.get("winner") == winner
            and row.get("tie_atol") == A2_TIE_ATOL and row.get("scores", {}).keys() == scores.keys()
            and all(close_number(row["scores"][method], value, 1e-12) for method, value in scores.items())
            for row in report["facts"]["comparisons"])
    authorized = {row["source_id"]: row["text_sha256"] for row in a2["snapshots"]}
    cited = {row["source_id"]: row["document_sha256"] for row in records
             if row["kind"] == "source" and row["ref"] in final["source_refs"]}
    checks["two_frozen_sources_read_and_referenced"] = cited == authorized
    return checks


def acceptance(report, case, plan, invocation_results, pre_answer=None, upload_ref=None):
    from p_mc_optimizer.agent.problems.expressions import NumericError

    final = report.get("final") or {}
    selected = report["facts"]["selected"] or {}
    candidate = selected.get("candidate") or {}
    verification = selected.get("check") or {}
    point = candidate.get("values") or {}
    objectives = verification.get("objective_values") or []
    objective = objectives[0] if objectives else None
    checks = {
        "completed_with_final_model_response": report["status"] == "completed"
        and report["termination_reason"] == "final_answer" and report["narrative_origin"] == "llm"
        and final.get("answer_type") == "computed_result" and bool(final.get("result_refs")),
        "at_most_eight_sends": 0 < report["usage"]["model_calls"] <= ATTEMPT_SENDS,
        "final_refs_bind_verified_numeric_result": bool(selected)
        and selected.get("verification_ref") in final.get("verification_refs", [])
        and (candidate.get("ref") in final.get("result_refs", [])
             or (selected.get("run") or {}).get("ref") in final.get("result_refs", [])),
        "real_origin_available": bool(selected.get("run")),
    }
    try:
        model = AgentProblem.model_validate((report["facts"]["problem"] or {})["problem"])
        steps = report["facts"]["steps"]
        if case == "A1":
            checks.update(
                no_research=all(row["tool"] != "search_sources" for row in steps),
                one_run=sum(row["tool"] in {"run_solver", "run_python"} and row["status"] == "succeeded"
                            for row in steps) == 1,
                single_bounded_real_variable=len(model.variables) == 1 and not model.constraints
                and (model.variables[0].name, model.variables[0].type, model.variables[0].lower,
                     model.variables[0].upper) == ("x", "real", -10, 10),
                reference=close_number(point.get("x"), 3, 1e-4) and close_number(objective, 2),
            )
        elif case == "A2":
            checks.update(comparison_checks(report, plan["sources_A2"], point, objective, final))
        elif case in {"A3", "A5"}:
            checks.update(production_checks(model, point, objective))
        else:
            checks.update(assignment_checks(model, point, objective, upload_ref))
            checks["original_csv_read"] = any(row["tool"] == "read_data" and row["status"] == "succeeded"
                and (row.get("data") or {}).get("artifact_ref") == upload_ref for row in invocation_results)
            checks["real_python_model_construction"] = any(row["tool"] == "run_python" and row["status"] == "succeeded"
                and (row.get("data") or {}).get("problem_ref") == final.get("problem_ref") for row in invocation_results)
    except (KeyError, IndexError, NumericError, TypeError, ValueError):
        checks["scenario_model_available"] = False
    if case == "A5":
        checks["same_job_persisted_then_resumed"] = bool(pre_answer and pre_answer["before_answer_pass"]
            and pre_answer["job_id"] == report["job_id"]
            and report["usage"]["model_calls"] > pre_answer["usage"]["model_calls"])
    return checks


def collect_trace(engine, job_id):
    with engine.repo.connect() as conn:
        messages = storage.messages(conn, job_id)
        invocations = [dict(row) for row in conn.execute(
            "SELECT id,tool,status,arguments,result,ordinal,created FROM agent_invocations WHERE job=? ORDER BY rowid",
            (job_id,))]
        calls = [dict(row) for row in conn.execute(
            "SELECT id,status,created,metadata FROM agent_model_calls WHERE job=? ORDER BY rowid", (job_id,))]
        events = [dict(row) for row in conn.execute(
            "SELECT seq,created,payload FROM agent_events WHERE job=? ORDER BY seq", (job_id,))]
    # Paths, process topology, raw requests and raw provider responses stay in the private datastore.
    for invocation in invocations:
        raw = json.loads(invocation.pop("arguments"))["raw"]
        try:
            arguments = json.loads(raw)
        except ValueError:
            arguments = {"raw_arguments_sha256": sha256(raw.encode()).hexdigest()}
        invocation["arguments"] = arguments
        invocation["result"] = json.loads(invocation["result"]) if invocation["result"] else None
    for call in calls:
        call["metadata"] = json.loads(call["metadata"])
    for event in events:
        event["payload"] = json.loads(event["payload"])
    return engine.sanitize({"messages": messages, "tool_invocations": invocations,
                            "model_calls": calls, "events": events})


def export_attempt(ledger, engine, plan, attempt, upload_ref):
    from p_mc_optimizer.agent.report import report_html, report_markdown

    job = engine.get(attempt["job_id"])
    trace = collect_trace(engine, job["job_id"])
    results = [row["result"] for row in trace["tool_invocations"] if row["result"]]
    report = job.get("report")
    case = attempt["case_id"]
    answer = json.loads(attempt["pre_answer"]) if attempt["pre_answer"] else None
    checks = acceptance(report, case, plan, results, answer, upload_ref) if report else {"stored_report": False}
    checked_usage = len(trace["model_calls"]) == sum(
        row["job_id"] == job["job_id"] for row in ledger.status()["charge_journal"])
    checks["provider_ledger_consistent"] = checked_usage
    outcome = "INTERRUPTED" if job["status"] == "interrupted" else "PASS" if all(checks.values()) else "FAIL"
    dest = ledger.directory / "evidence" / case / f"attempt-{attempt['number']:03}"
    summary = {
        "scenario": case, "status": "BLOCKED" if outcome == "INTERRUPTED" else outcome,
        "job_status": job["status"], "job_id": job["job_id"], "tested_sha": plan["tested_sha"],
        "execution_mode": "live_provider_real_tools", "checks": checks,
        "termination_reason": job.get("termination_reason"), "usage": report["usage"] if report else None,
    }
    save_document(dest / "trace.json", trace)
    if answer:
        save_document(dest / "before_answer.json", answer)
    if report:
        report = engine.sanitize(report)
        save_document(dest / "report.json", report)
        write_text(dest / "report.html", report_html(report))
        write_text(dest / "report.md", report_markdown(report))
    save_document(dest / "summary.json", summary)
    ledger.mark(attempt, outcome)
    return summary


def run_live(directory, case, plan_hash, authorized, authorization_ref, retry, continue_a5):
    if not authorized or not authorization_ref or not authorization_ref.strip():
        raise ValueError("LIVE_AUTHORIZATION_REQUIRED: obtain explicit permission for the frozen campaign")
    if continue_a5 and (case != "A5" or retry):
        raise ValueError("CONTINUE_ONLY_A5_AFTER_RESTART")
    ledger = Ledger(directory / "agent-campaign")
    plan = verify_frozen_plan(ledger, plan_hash)
    with FileLock(str(ledger.directory / "campaign.lock"), timeout=0):
        return execute_attempt(directory, case, ledger, plan, authorization_ref, retry, continue_a5)



def execute_attempt(directory, case, ledger, plan, authorization_ref, retry, continue_a5):
    from fastapi.testclient import TestClient
    from p_mc_optimizer.agent.engine import computation_lock
    from p_mc_optimizer.api.app import TOKEN_HEADER
    from p_mc_optimizer.launcher import instance_lock

    authorization_digest = sha256(authorization_ref.strip().encode()).hexdigest()
    with instance_lock(directory):
        app, token = application(directory, ledger)
        current = runtime_preflight(app, plan["sources_A2"])
        frozen = plan["preflight"]
        if current["blocks"] or any(current[field] != frozen[field]
            for field in ("profile", "python_runtime", "a2_solvers", "a2_retrieval_proof")):
            raise ValueError("CAMPAIGN_RUNTIME_PROFILE_OR_SOURCE_CHANGED")
        engine = app.state.agent
        session = secrets.token_urlsafe(32)
        client = TestClient(app, headers={TOKEN_HEADER: token, "X-PMC-Agent-Session": session})
        try:
            return _attempt_with_client(case, ledger, plan, authorization_digest, retry, continue_a5,
                                        engine, client, computation_lock)
        finally:
            client.close()


def _attempt_with_client(case, ledger, plan, auth_digest, retry, continue_a5, engine, client, computation_lock):
    upload_ref = None
    process_run = str(uuid4())
    if continue_a5:
        item = ledger.attempt(case)
        if (not item or item["status"] != "waiting_user" or item["plan_revision"] != plan["revision"]
                or item["authorization_digest"] != auth_digest):
            raise ValueError("NO_WAITING_A5_BOUND_TO_THIS_PLAN")
        job_id = item["job_id"]
        state = engine.public_job(job_id)
        before = json.loads(item["pre_answer"])
        if state["status"] != "waiting_user" or state["usage"] != before["usage"]:
            raise ValueError("A5_STATE_OR_USAGE_CHANGED_ON_RESTART")
        previous_process = before["process_id"]
        if previous_process == os.getpid():
            raise ValueError("A5_REQUIRES_A_FRESH_PROCESS")
        puzzle_answer = (FIXTURES / "A5-answer.txt").read_text(encoding="utf-8").strip()
        response = client.post(f"/agent/jobs/{job_id}/messages",
                               json={"client_message_id": f"{job_id}-a5-answer", "message": puzzle_answer})
        if response.status_code != 202:
            raise ValueError(f"A5_ANSWER_API_{response.status_code}")
        ledger.mark(item, "running")
    else:
        item = ledger.bind(case, plan["revision"], auth_digest, retry)
        if case == "A4":
            path = FIXTURES / "assignment_costs.csv"
            response = client.post("/agent/artifacts", files={"file": (path.name, path.read_bytes(), "text/csv")})
            if response.status_code != 201:
                ledger.mark(item, "FAIL")
                raise ValueError(f"A4_UPLOAD_API_{response.status_code}")
            upload_ref = response.json()["artifact_ref"]
        fields = dict(message=(FIXTURES / f"{case}.txt").read_text(encoding="utf-8").strip(),
                      upload_refs=[upload_ref] if upload_ref else [], provider_profile_id=plan["preflight"]["profile"]["profile_id"],
                      budget_overrides={"model_calls": ATTEMPT_SENDS}, base_seed=BASE_SEED,
                      search_allowed=case != "A1", web_allowed=False)
        if case == "A2":
            fields.update(source_ids=plan["sources_A2"]["source_ids"],
                          source_policy_id=plan["sources_A2"]["source_policy_id"], allow_stale_sources=True)
        payload = CreateJob.model_validate(fields)
        response = client.post("/agent/jobs", json=payload.model_dump(mode="json"))
        if response.status_code != 202:
            ledger.mark(item, "FAIL")
            raise ValueError(f"CREATE_JOB_API_{response.status_code}")
        job_id = response.json()["job_id"]
        ledger.mark(item, "running", job_id)
    with computation_lock(engine.repo):
        if not engine.run_one():
            raise ValueError("BOUND_CAMPAIGN_JOB_NOT_RUN")
    item = ledger.attempt(case)
    state = engine.public_job(job_id)
    if case == "A5" and not continue_a5 and state["status"] == "waiting_user":
        trace = collect_trace(engine, job_id)
        question = state.get("question") or {}
        question_text = json.dumps(question, ensure_ascii=False)
        asked_m = "M" in question_text or "ظرفیت" in question_text
        no_solver = all(row["tool"] not in {"run_solver", "run_python", "verify_solution"}
                        for row in trace["tool_invocations"])
        if asked_m and no_solver:
            before = {"job_id": job_id, "question": question, "usage": state["usage"],
                      "before_answer_pass": True, "process_id": os.getpid(), "process_run": process_run}
            ledger.mark(item, "waiting_user", pre_answer=before)
            return {"scenario": case, "status": "waiting_user", "job_id": job_id,
                    "next": "Run A5 again in a fresh process with --continue-a5 and the same authorization binding."}
    return export_attempt(ledger, engine, plan, item, upload_ref)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", required=True, type=Path)
    mode = parser.add_subparsers(dest="mode", required=True)
    plan = mode.add_parser("plan")
    plan.add_argument("--tested-sha", required=True)
    plan.add_argument("--profile-source", type=Path, help="Existing local profile database directory (read only)")
    plan.add_argument("--python-backend", choices=("docker", "local_process"),
                      help="Explicitly select the Python runner for this campaign data directory")
    plan.add_argument("--revise", action="store_true", help="Append plan revision without resetting any reservations")
    mode.add_parser("status")
    live = mode.add_parser("run")
    live.add_argument("scenario", choices=CASES)
    live.add_argument("--plan-sha256", required=True)
    live.add_argument("--authorized-live", action="store_true")
    live.add_argument("--authorization-ref")
    live.add_argument("--retry", action="store_true")
    live.add_argument("--continue-a5", action="store_true")
    args = parser.parse_args(argv)
    try:
        if args.mode == "plan":
            result = plan_campaign(args.data_dir, args.tested_sha, args.profile_source, args.revise, args.python_backend)
        elif args.mode == "status":
            ledger = Ledger(args.data_dir / "agent-campaign")
            result = ledger.status()
        else:
            result = run_live(args.data_dir.resolve(), args.scenario, args.plan_sha256,
                              args.authorized_live, args.authorization_ref, args.retry, args.continue_a5)
    except (ApiError, ValueError, Timeout) as error:
        reason = "CAMPAIGN_OR_COMPUTATION_ALREADY_ACTIVE" if isinstance(error, Timeout) else str(error)
        print(json.dumps({"status": "BLOCKED", "reason": getattr(error, "error_code", reason)},
                         ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, allow_nan=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
