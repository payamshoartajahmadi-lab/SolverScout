"""Plan P3 paid acceptance offline, then run only a separately approved plan."""

import argparse
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
import json
import os
from pathlib import Path
import secrets
import select
import socket
import sqlite3
import subprocess
import sys
from threading import Lock, Thread
from time import monotonic, sleep
from unittest.mock import patch
from uuid import uuid4

import httpx
import uvicorn

from p_mc_optimizer.agent.compute.settings import ComputeSettings, save_compute_settings
from p_mc_optimizer.agent.problems.expressions import difference
from p_mc_optimizer.agent.problems.models import AgentProblem
from p_mc_optimizer.api import create_app
from p_mc_optimizer.application.errors import ApiError
from p_mc_optimizer.catalog.adapter import resolve_configuration
from p_mc_optimizer.domain.models import strict_json_loads
from p_mc_optimizer.llm.dispatch_deadline import (
    CALLER_DEADLINE_EXTENSION, DEADLINE_EXTENSION, USAGE_EXTENSION, DispatchDeadline, exchange,
)
from p_mc_optimizer.llm.provider import _safe_usage
from p_mc_optimizer.runtime_provenance import canonical_bytes, source_manifest
from p_mc_optimizer.workflow.worker import run_claimed

ROOT = Path(__file__).resolve().parents[1]
A_INPUT = ROOT / "examples/p3_catalog_product.json"
B_INPUT = ROOT / "examples/p3_agent_linear_fa.txt"
DE = "mealpy:evolutionary_based.DE:OriginalDE"
LP = "scipy.linprog.highs"
PROFILE_URL = "https://api.gapgpt.app/v1"
MODEL = "gpt-6-luna"
LIMITS = {"A": {"sends": 2, "body_bytes": 32768}, "B": {"sends": 8, "body_bytes": 65536}}
OUTPUT_TOKENS = 4096
REQUEST_SECONDS = 90
CAMPAIGN_SECONDS = 900
MODEL_OVERHEAD = 1024
A_POLICY = {
    "policy_version": "2.0", "portfolio_id": "continuous_catalog_v2", "selection_policy": "catalog_llm_then_pilot",
    "configuration_policy": "ela_de_v1", "max_objective_evaluations": 5502, "max_compute_seconds": 120,
    "master_seed": 1405, "explain_via_llm": False,
}
B_BUDGET = {
    "model_calls": 8, "tool_invocations": 6, "active_seconds": 180, "compute_seconds": 30,
    "verification_reserve_seconds": 5, "per_tool_seconds": 20, "model_timeout_seconds": REQUEST_SECONDS,
    "context_characters": 24000, "output_tokens": OUTPUT_TOKENS,
}


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


def checksum(value):
    return sha256(canonical_bytes(value)).hexdigest()


def read_profile(source):
    database = source / "state.sqlite3"
    with sqlite3.connect(database.as_uri() + "?mode=ro", uri=True) as conn:
        conn.row_factory = sqlite3.Row
        profile = conn.execute("""SELECT p.* FROM active_provider_profile a JOIN provider_profiles p
                                  USING(profile_id, revision)""").fetchone()
        require(profile is not None, "P3_PROFILE_MISSING")
        credential = conn.execute("SELECT * FROM credential_refs WHERE credential_ref=?",
                                  (profile["credential_ref"],)).fetchone()
        require(credential is not None and credential["storage_mode"] == "os_keyring", "P3_OS_KEYRING_REQUIRED")
        test = conn.execute("""SELECT * FROM llm_calls WHERE purpose='connection_test' AND profile_id=?
                               AND profile_revision=? AND credential_generation=?
                               ORDER BY started_at DESC, rowid DESC LIMIT 1""",
                            (profile["profile_id"], profile["revision"], credential["generation"])).fetchone()
    settings = json.loads(profile["settings"])
    require((settings["base_url"].rstrip("/"), settings["model"], settings["token_limit_field"])
            == (PROFILE_URL, MODEL, "max_completion_tokens")
            and settings["max_output_tokens"] <= OUTPUT_TOKENS, "P3_PROFILE_DIFFERS_FROM_PLAN")
    return dict(profile), dict(credential), dict(test) if test else None, settings


def plan_for(root_sha, profile, credential, test, settings, rates):
    input_max = sum(item["sends"] * (item["body_bytes"] + MODEL_OVERHEAD) for item in LIMITS.values())
    output_max = sum(item["sends"] for item in LIMITS.values()) * OUTPUT_TOKENS
    cost = None
    if rates is not None:
        rate_in, rate_out, ceiling = rates
        cost = (input_max * rate_in + output_max * rate_out) / 1_000_000
        require(cost <= ceiling, "P3_PLAN_EXCEEDS_COST_LIMIT")
    return {
        "code_sha": root_sha, "source_manifest_sha256": checksum(source_manifest()),
        "runner_sha256": sha256(Path(__file__).read_bytes()).hexdigest(),
        "inputs_sha256": {path.name: sha256(path.read_bytes()).hexdigest() for path in (A_INPUT, B_INPUT)},
        "profile": {"host": httpx.URL(settings["base_url"]).host, "model": settings["model"],
                    "revision": profile["revision"], "generation": credential["generation"],
                    "settings_sha256": checksum(settings), "catalog_readiness": test["status"] if test else "not_tested"},
        "sends": LIMITS, "max_request_seconds": REQUEST_SECONDS, "campaign_seconds": CAMPAIGN_SECONDS,
        "stop_policy": {"unknown_usage": "block_further_dispatch", "deadline": "earliest_request_or_campaign",
                        "deadline_scope": "dispatch_receive_and_validate_response"},
        "max_input_planning_units": input_max, "max_requested_output_tokens": output_max,
        "cost_at_operator_rates_usd": str(cost) if cost is not None else None,
        "rates_and_ceiling_usd": [str(rate) for rate in rates] if rates is not None else None,
        "catalog_policy": A_POLICY, "catalog_qualification": {"max_fe": 12000, "max_seconds": 120, "batches": 1},
        "agent_budget": B_BUDGET, "agent_tools": {"native_lp": 1, "verify": 1, "search": 0, "python": 0, "profile": 0},
    }


class DispatchBudget:
    """Reserve each real HTTP send durably before forwarding it."""

    def __init__(self, directory, *, clock=monotonic):
        self.ledger = directory / "dispatches.jsonl"
        self.clock = clock
        self.deadline = clock() + CAMPAIGN_SECONDS
        self.case = "A"
        self.counts = dict.fromkeys(LIMITS, 0)
        self.tool_counts = {"run_solver": 0, "verify_solution": 0}
        self.blocked = None
        self._send_lock = Lock()
        self._state_lock = Lock()

    def block(self, reason):
        with self._state_lock:
            if self.blocked is None:
                self.blocked = reason
            return self.blocked

    def stop(self, reason):
        raise httpx.RequestError(self.block(reason))

    def admit_agent_send(self, _job_id, _call_id):
        reason = self.blocked
        if self.clock() >= self.deadline:
            reason = self.block("P3_CAMPAIGN_DEADLINE")
        if reason:
            raise ApiError(409, reason, "ارسال تازه با پایان مهلت یا توقف قبلی کمپین مسدود شد.")

    def admit_catalog_send(self, job_id, call_id):
        self.admit_agent_send(job_id, call_id)
        if job_id is None or self.case != "A":
            raise ApiError(409, "P3_CATALOG_ONLY_ADVISOR", "این مرحله از کمپین برای ارسال درخواست Catalog آماده نیست.")

    def record(self, event, **fields):
        with self.ledger.open("a", encoding="utf-8") as journal:
            journal.write(json.dumps({"event": event, **fields}) + "\n")
            journal.flush()
            os.fsync(journal.fileno())

    def send(self, exchange_response, request):
        with self._send_lock:
            return self._send(exchange_response, request)

    def _send(self, exchange_response, request):
        if str(request.url) != PROFILE_URL + "/chat/completions" or request.method != "POST":
            self.stop("P3_UNEXPECTED_REMOTE_REQUEST")
        if self.blocked or self.clock() >= self.deadline:
            self.stop(self.blocked or "P3_CAMPAIGN_DEADLINE")
        per_request = min(self.clock() + REQUEST_SECONDS, request.extensions.get(CALLER_DEADLINE_EXTENSION, float("inf")))
        deadline = DispatchDeadline(
            min(per_request, self.deadline), clock=self.clock, on_expired=self.block,
            reason="P3_CAMPAIGN_DEADLINE" if self.deadline <= per_request else "P3_REQUEST_DEADLINE",
        )
        raw = request.read()
        limit = LIMITS[self.case]
        if len(raw) > limit["body_bytes"] or self.counts[self.case] >= limit["sends"]:
            self.stop("P3_REQUEST_BUDGET")
        payload = json.loads(raw)
        output = payload.get("max_completion_tokens")
        if payload.get("model") != MODEL or type(output) is not int or not 1 <= output <= OUTPUT_TOKENS:
            self.stop("P3_UNEXPECTED_MODEL_OR_OUTPUT_CAP")
        if self.case == "A" and (payload.get("response_format") or {}).get("json_schema", {}).get("name") != "advisor_v2":
            self.stop("P3_CATALOG_ONLY_ADVISOR")
        if self.case == "B" and not payload.get("tools"):
            self.stop("P3_AGENT_NATIVE_TOOLS_REQUIRED")
        deadline.check()
        case, ordinal = self.case, self.counts[self.case] + 1
        identity = {"case": case, "send": ordinal}
        self.record("reserved", **identity, request_bytes=len(raw), max_output_tokens=output)
        self.counts[case] = ordinal
        try:
            response = exchange_response(request, deadline)
            deadline.check()
            try:
                body = deadline.run(lambda: strict_json_loads(response.content, limit=2 * 1024 * 1024))
            except (ValueError, RecursionError, UnicodeError):
                body = None
            usage = _safe_usage(body.get("usage")) if isinstance(body, dict) else None
            known = usage is not None and {"prompt_tokens", "completion_tokens"} <= usage.keys()
            self.record("body_received", **identity, http_status=response.status_code, usage=usage,
                        usage_status="reported" if known else "unknown")
            response.extensions[DEADLINE_EXTENSION] = deadline
            response.extensions[USAGE_EXTENSION] = usage
        except httpx.HTTPError:
            reason = self.block("P3_PROVIDER_OUTCOME_UNKNOWN")
            self.record("outcome_unknown", **identity, reason=reason, usage=None, usage_status="unknown")
            raise
        if not response.is_success:
            self.block(f"P3_PROVIDER_HTTP_{response.status_code}")
        elif not known:
            self.block("P3_PROVIDER_USAGE_UNKNOWN")
        return response

    def tool(self, _job, name, args, _usage):
        if self.blocked or self.clock() >= self.deadline:
            raise ValueError("P3_CAMPAIGN_STOPPED")
        if name in {"register_problem", "list_capabilities"}:
            return
        require(name in self.tool_counts and self.tool_counts[name] == 0, "P3_TOOL_NOT_ALLOWED")
        if name == "run_solver":
            require(args.get("solver_id") == LP and args.get("problem_ref") and not args.get("parameters")
                    and args.get("seed") in (None, 1405) and args.get("evaluation_limit") is None,
                    "P3_ONLY_ONE_REGISTERED_HIGHS_LP")
        self.tool_counts[name] += 1


def write_json(path, data):
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def write_summary(directory, summary, budget):
    """Keep the last complete summary, including IDs of unsuccessful jobs."""
    path = directory / "summary.json"
    temporary = path.with_suffix(".json.tmp")
    with temporary.open("w", encoding="utf-8") as file:
        json.dump(summary | {"sends": budget.counts, "stopped_by": budget.blocked},
                  file, ensure_ascii=False, indent=2, allow_nan=False)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)


@contextmanager
def local_server(data, budget):
    token = secrets.token_urlsafe(32)
    app = create_app(data, token, agent_autostart=False, llm_campaign_guard=budget.admit_catalog_send,
                     agent_campaign_guard=budget.admit_agent_send,
                     agent_campaign_tool_guard=budget.tool)
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, lifespan="on", access_log=False, log_level="warning"))
        thread = Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            timeout = monotonic() + 10
            while not server.started and thread.is_alive() and monotonic() < timeout:
                sleep(0.05)
            require(server.started, "P3_LOCAL_API_NOT_READY")
            with httpx.Client(base_url=address, timeout=180, trust_env=False,
                              headers={"X-PMC-Internal-Token": token, "X-PMC-Agent-Session": uuid4().hex}) as client:
                yield app.state, client, address, token
        finally:
            server.should_exit = True
            thread.join(timeout=10)


def bind_profile(repo, profile, credential, test):
    require(test and test["status"] == "succeeded", "P3_CATALOG_NEEDS_EXISTING_PASSED_CONNECTION_TEST")
    test = {**test, "input": "{}", "output": None, "previous_output": None, "metadata": None}
    with repo.transaction() as conn:
        for table, row in (("credential_refs", credential), ("provider_profiles", profile), ("llm_calls", test)):
            placeholders = ",".join("?" for _ in row)
            conn.execute(f"INSERT INTO {table} ({','.join(row)}) VALUES ({placeholders})", tuple(row.values()))
        conn.execute("INSERT INTO active_provider_profile VALUES (1,?,?)", (profile["profile_id"], profile["revision"]))


def posted(client, path, body=None):
    return client.post(path, json=body, headers={"Idempotency-Key": str(uuid4())}).raise_for_status().json()


def values_get(client, path):
    return client.get(path).raise_for_status().json()


def catalog_case(state, client, address, token, profile, budget, directory, summary):
    posted(client, "/catalog/discover")
    methods = ((DE, {"pop_size": 30}), (DE, {"pop_size": 40}),
               ("mealpy:swarm_based.PSO:OriginalPSO", {}), ("mealpy:swarm_based.ABC:OriginalABC", {}))
    cards = [resolve_configuration(method, parameters) for method, parameters in methods]
    require(all(cards), "P3_CATALOG_CONFIGURATION_UNAVAILABLE")
    posted(client, "/catalog/configurations", {"implementation_id": DE, "overrides": {"pop_size": 40}})
    batch = posted(client, "/catalog/qualifications", {"config_ids": sorted(card.config_id for card in cards),
                                                       "max_seconds": 120, "scope": "base"})
    require(batch["max_evaluations"] == 12000, "P3_QUALIFICATION_BUDGET_MISMATCH")
    while batch["status"] == "running" and monotonic() < budget.deadline:
        sleep(0.25)
        batch = values_get(client, f"/catalog/qualifications/{batch['qualification_id']}")
    write_json(directory / "A-qualification.json", batch)
    require(batch["status"] == "completed" and len(batch["reports"]) == 4
            and all(row["status"] == "qualified" and row["pilot_500_compatible"] for row in batch["reports"]),
            "P3_CATALOG_NOT_QUALIFIED")
    items = values_get(client, "/catalog/configurations?status=qualified&limit=250")
    started = posted(client, "/jobs", {
        "schema_version": "2.0", "catalog_hash": items["catalog_hash"],
        "llm_profile": {key: profile[key] for key in ("profile_id", "revision")},
        "input": {"kind": "structured_problem", "problem": json.loads(A_INPUT.read_bytes())}, "policy": A_POLICY,
    })
    identity = started["job_id"]
    summary["A_job_id"] = identity
    write_summary(directory, summary, budget)
    owner = str(uuid4())
    job = state.repo.claim_job(owner, job_id=identity, lease_seconds=600)
    require(job is not None, "P3_CATALOG_JOB_NOT_CLAIMED")
    run_claimed(state.repo, job, owner, api_url=address, token=token, stopped=lambda: monotonic() >= budget.deadline)
    archive = values_get(client, f"/jobs/{identity}/report")
    report = archive["report"]
    write_json(directory / "A-report.json", report)
    summary["A_job_status"] = report["job_status"]
    summary["A_error"] = report.get("error")
    write_summary(directory, summary, budget)
    for artifact in archive["artifacts"]:
        if artifact["kind"] == "report_html":
            result = client.get(f"/artifacts/{artifact['artifact_id']}").raise_for_status()
            (directory / "A-report.html").write_bytes(result.content)
    if report["job_status"] != "completed":
        code = (report.get("error") or {}).get("error_code")
        raise ValueError(f"P3_CATALOG_JOB_NOT_COMPLETED: {code}" if code else "P3_CATALOG_JOB_NOT_COMPLETED")
    candidate_plan = report.get("candidate_plan")
    require(isinstance(candidate_plan, dict) and isinstance(candidate_plan.get("candidates"), list),
            "P3_CATALOG_CANDIDATE_PLAN_MISSING")
    main = [row for row in report["trials"] if row["phase"] == "main" and row["execution_status"] == "completed"]
    pilots = [row for row in report["trials"] if row["phase"] == "pilot"]
    plan = {row["algorithm_id"]: row["config_id"] for row in candidate_plan["candidates"]}
    pilot_keys = {(row["implementation_id"], row["config_id"], row["replicate_index"]) for row in pilots}
    decision = report.get("configuration_decision") or {}
    profile_record = report.get("configuration_profile") or {}
    calls = report["llm_calls"]
    selected = (report.get("selected_algorithm_id"), report.get("selected_config_id"))
    x = report.get("best_x") or []
    require(not budget.blocked and budget.counts["A"] > 0 and report["job_status"] == "completed"
            and report["selection_status"] == "selected" and len(main) == 1
            and (main[0]["implementation_id"], main[0]["config_id"]) == selected
            and len(plan) == 3 and plan.get(DE) == cards[1].config_id
            and len(pilots) == 9 and pilot_keys == {(method, config, repeat)
                                                    for method, config in plan.items() for repeat in range(3)}
            and report["budget"]["known_started"] <= A_POLICY["max_objective_evaluations"]
            and decision.get("mapping") == plan and decision.get("profile_sha256") == profile_record.get("sha256")
            and profile_record.get("source", {}).get("job_id") == identity
            and len(calls) == budget.counts["A"] and all(row.get("usage_status") == "reported" for row in calls)
            and (report.get("verification") or {}).get("validation_status") == "passed"
            and len(x) == 2 and all(-1 <= value <= 1 for value in x)
            and abs(x[0] * x[1] + 1) <= 1e-6 and abs(x[0] * x[1] - report["objective_raw"]) <= 1.01e-10,
            "P3_CATALOG_ACCEPTANCE_FAILED")
    return identity


def check_agent_model(model):
    problem = AgentProblem.model_validate(model)
    variables = {var.name: (var.type, var.lower, var.upper) for var in problem.variables}
    require(variables == {"x1": ("real", 0, 2), "x2": ("real", 0, 3)}
            and problem.deterministic and not problem.parameters and not problem.data_refs
            and len(problem.objectives) == len(problem.constraints) == 1
            and problem.objectives[0].sense == "maximize"
            and problem.objective_expressions[0].affine() == (0, {"x1": 3, "x2": 2}),
            "P3_WRONG_AGENT_FORMULATION")
    lhs, rhs = problem.constraint_expressions[0]
    bound, coefficients = difference(lhs.affine(), rhs.affine())
    relation = problem.constraints[0].relation
    scale = coefficients.get("x1", 0)
    require(set(coefficients) == {"x1", "x2"} and scale != 0 and coefficients["x2"] == scale
            and bound == -4 * scale and relation == ("le" if scale > 0 else "ge"), "P3_WRONG_AGENT_CONSTRAINT")


def agent_case(state, client, profile, budget, directory, summary):
    budget.case = "B"
    identity = posted(client, "/agent/jobs", {
        "message": B_INPUT.read_text(encoding="utf-8").strip(), "provider_profile_id": profile["profile_id"],
        "review_formulation": True, "search_allowed": False, "web_allowed": False, "base_seed": 1405,
        "configuration_policy": "off", "budget_overrides": B_BUDGET,
    })["job_id"]
    summary["B_job_id"] = identity
    write_summary(directory, summary, budget)
    engine = state.agent
    endpoint = f"/agent/jobs/{identity}"
    approved = False
    while monotonic() < budget.deadline:
        engine.run_one()
        job = values_get(client, endpoint)
        if job["status"] == "waiting_review" and not approved:
            require(job["usage"]["known_objective_evaluations"] == 0 and budget.tool_counts["run_solver"] == 0,
                    "P3_BEFORE_REVIEW_COMPUTE")
            pending = job["review"]["pending"]
            write_json(directory / "B-before-review.json", {
                "job_id": identity, "problem_ref": pending["problem_ref"], "sha256": pending["problem_sha256"],
                "usage": job["usage"], "formulations": job["workspace"]["formulations"],
            })
            print(json.dumps(job["workspace"]["formulations"], ensure_ascii=False, indent=2), flush=True)
            formulation = next((row for row in job["workspace"]["formulations"]
                                if row["ref"] == pending["problem_ref"] and row["sha256"] == pending["problem_sha256"]), None)
            try:
                require(formulation is not None, "P3_FORMULATION_BINDING_MISSING")
                check_agent_model(formulation["problem"])
            except ValueError:
                posted(client, endpoint + "/cancel")
                raise
            print("Approve this model by typing its exact SHA-256:", pending["problem_sha256"], flush=True)
            ready, _, _ = select.select([sys.stdin], [], [], max(0, budget.deadline - monotonic()))
            if not ready or sys.stdin.readline().strip() != pending["problem_sha256"]:
                posted(client, endpoint + "/cancel")
                raise ValueError("P3_FORMULATION_APPROVAL_REQUIRED")
            posted(client, endpoint + "/review", {key: pending[key] for key in
                   ("review_id", "problem_ref", "problem_sha256", "revision")} | {"decision": "approve"})
            approved = pending
        elif job["status"] in {"completed", "failed", "cancelled"}:
            break
        elif job["status"] not in {"queued", "running"} or budget.blocked:
            posted(client, endpoint + "/cancel")
            raise ValueError("P3_AGENT_STOPPED_BEFORE_COMPLETION")
    else:
        posted(client, endpoint + "/cancel")
        raise ValueError("P3_CAMPAIGN_DEADLINE")
    report = values_get(client, endpoint + "/report")
    write_json(directory / "B-report.json", report)
    summary["B_job_status"] = report["status"]
    summary["B_termination_reason"] = report.get("termination_reason")
    write_summary(directory, summary, budget)
    (directory / "B-report.html").write_bytes(client.get(endpoint + "/report?format=html").raise_for_status().content)
    facts = report["facts"]
    selected = facts.get("selected") or {}
    run, candidate, check = tuple(selected.get(key) or {} for key in ("run", "candidate", "check"))
    x = candidate.get("values") or {}
    reply = report.get("final") or {}
    require(not budget.blocked and approved and report["status"] == "completed"
            and budget.counts["B"] == report["usage"]["live_api_attempts"] > 0
            and report["usage"]["unknown_token_calls"] == 0
            and budget.tool_counts == {"run_solver": 1, "verify_solution": 1}
            and facts["problem_ref"] == run.get("problem_ref") == approved["problem_ref"]
            and facts["problem"]["sha256"] == approved["problem_sha256"]
            and run.get("solver_id") == LP and check.get("status") == "verified_feasible"
            and reply.get("result_refs") == [run.get("ref")] and reply.get("verification_refs") == [selected.get("verification_ref")]
            and set(x) == {"x1", "x2"} and all(abs(x[key] - 2) <= 1e-8 for key in x)
            and x["x1"] + x["x2"] <= 4 + 1e-8
            and abs(3 * x["x1"] + 2 * x["x2"] - 10) <= 1e-8
            and abs(check["objective_values"][0] - 10) <= 1e-8, "P3_AGENT_ACCEPTANCE_FAILED")
    return identity


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile-source", required=True, type=Path)
    parser.add_argument("--campaign-dir", required=True, type=Path)
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--tested-sha")
    parser.add_argument("--approved-plan-sha256")
    parser.add_argument("--input-rate", type=Decimal)
    parser.add_argument("--output-rate", type=Decimal)
    parser.add_argument("--cost-limit", type=Decimal)
    args = parser.parse_args()
    root_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    require(not subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip(), "P3_CLEAN_CHECKOUT_REQUIRED")
    source = args.profile_source.expanduser().resolve()
    directory = args.campaign_dir.expanduser().resolve()
    require(not directory.is_relative_to(source) and not source.is_relative_to(directory), "P3_ISOLATED_DATA_REQUIRED")
    profile, credential, test, settings = read_profile(source)
    numbers = (args.input_rate, args.output_rate, args.cost_limit)
    rates = None if all(value is None for value in numbers) else numbers
    require(rates is None or all(value is not None and value.is_finite() and value > 0 for value in rates),
            "P3_RATES_AND_COST_LIMIT_REQUIRED")
    plan = plan_for(root_sha, profile, credential, test, settings, rates)
    plan_hash = checksum(plan)
    if not args.run:
        print(json.dumps({"plan_sha256": plan_hash, "status": "NOT_RUN", **plan}, ensure_ascii=False, indent=2))
        return 0
    require(root_sha == args.tested_sha and plan_hash == args.approved_plan_sha256 and rates is not None,
            "P3_EXACT_TESTED_SHA_APPROVED_PLAN_AND_RATES_REQUIRED")
    require(test and test["status"] == "succeeded", "P3_CATALOG_NEEDS_EXISTING_PASSED_CONNECTION_TEST")
    directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    write_json(directory / "frozen-plan.json", {"plan_sha256": plan_hash, **plan})
    data = directory / "private-data"
    save_compute_settings(data, ComputeSettings(backend="local_process"))
    budget = DispatchBudget(directory)
    handle_request = httpx.HTTPTransport.handle_request
    summary = {"status": "RUNNING", "A_job_id": None, "B_job_id": None, "failure": None}

    def guarded_request(transport, request):
        if request.url.host in {"127.0.0.1", "::1"}:
            return handle_request(transport, request)
        return budget.send(exchange, request)

    try:
        with patch.object(httpx.HTTPTransport, "handle_request", guarded_request):
            with local_server(data, budget) as (state, client, address, token):
                bind_profile(state.repo, profile, credential, test)
                state.gateway.profile_snapshot(profile["profile_id"], profile["revision"])
                catalog_case(state, client, address, token, profile, budget, directory, summary)
                agent_case(state, client, profile, budget, directory, summary)
        summary["status"] = "A_B_PASSED_C_PENDING"
    except (ValueError, OSError, sqlite3.Error, httpx.HTTPError, subprocess.SubprocessError) as error:
        summary["failure"] = {"case": budget.case, "reason": str(error)}
        raise
    finally:
        if summary["status"] != "A_B_PASSED_C_PENDING":
            summary["status"] = "FAIL"
        write_summary(directory, summary, budget)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ValueError, OSError, sqlite3.Error, httpx.HTTPError, subprocess.SubprocessError) as error:
        print(str(error), file=sys.stderr)
        sys.exit(1)
