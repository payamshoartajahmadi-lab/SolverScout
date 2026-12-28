"""Execute the dynamic acceptance cases without opening access to oracle files."""
from __future__ import annotations

import argparse
import ast
from datetime import datetime, timezone
from hashlib import sha256
import json
from math import isclose
from pathlib import Path
import secrets
import sqlite3
import subprocess
from uuid import uuid4

from fastapi.testclient import TestClient
from filelock import FileLock
import httpx

from dynamic_case_inputs import DYNAMIC, INPUTS, PROFESSOR, PRODUCTION, PROMPTS, ROOT, SOLVE_CODE, executable_model
from qa_single_agent import collect_trace, save_document

from p_mc_optimizer import __version__
from p_mc_optimizer.agent.compute.settings import ComputeSettings, save_compute_settings
from p_mc_optimizer.api import create_app
from p_mc_optimizer.application.errors import ApiError
from p_mc_optimizer.runtime_provenance import canonical_bytes, source_manifest

PLAN = json.loads((DYNAMIC / "live_campaign_plan.json").read_text(encoding="utf-8"))
OFFLINE = tuple(PROMPTS)
LIVE = tuple(PLAN["cases"])
TERMINAL = {"PASS", "FAIL", "BLOCKED"}


def _sha(data):
    return sha256(data).hexdigest()


def _time():
    return datetime.now(timezone.utc).isoformat()


def _checked(response, expected=200):
    if response.status_code != expected:
        data = response.json()
        raise ValueError(f"API_{response.status_code}: {data.get('error_code') or data.get('detail')}")
    return response.json()


def _call(name, identity, **arguments):
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def _wire(tool_calls=None, **final):
    message = {"role": "assistant", "content": None if tool_calls else json.dumps(final, ensure_ascii=False)}
    if tool_calls:
        message["tool_calls"] = tool_calls
    return httpx.Response(200, json={"choices": [{"message": message}], "usage": {"prompt_tokens": 42,
                                                                                "completion_tokens": 16}})


class FixtureModel:
    """Substitute only the provider boundary. All downstream tools run normally."""

    def __call__(self, request):
        wire = json.loads(request.content)
        user = next(row["content"] for row in wire["messages"] if row["role"] == "user")
        case = next(key for key, text in PROMPTS.items() if text == user)
        results = {row["tool_call_id"]: json.loads(row["content"])
                   for row in wire["messages"] if row["role"] == "tool"}
        if any(row["status"] != "succeeded" for row in results.values()):
            return _wire(kind="final", answer_type="partial_result",
                         answer_markdown="یکی از مراحل آزمون آفلاین کامل نشد.")
        if "solved" not in results:
            if case in {"D01", "D02"}:
                return _wire([_call("run_solver", "solved", problem=PROFESSOR if case == "D01" else PRODUCTION,
                                    solver_id="scipy.minimize.slsqp" if case == "D01" else "scipy.milp.highs")])
            if "data" not in results:
                calls = [_call("read_data", "data", artifact_ref="input_1", operation="read")]
                if case == "D04":
                    calls.append(_call("read_source", "guide", artifact_ref="input_2"))
                return _wire(calls)
            if case == "D03":
                return _wire([_call("run_python", "solved", purpose="solve", code=SOLVE_CODE[case],
                                    input_artifact_refs=["input_1"])])
            if "model" not in results:
                source = results.get("guide", {}).get("data", {}).get("source_ref")
                return _wire([_call("register_problem", "model", problem=executable_model(case, source_ref=source))])
            return _wire([_call("run_python", "solved", purpose="solve", code=SOLVE_CODE[case],
                                problem_ref=results["model"]["data"]["problem_ref"])])
        solved = results["solved"]["data"]
        if "checked" not in results:
            return _wire([_call("verify_solution", "checked", target_ref=solved["run_ref"],
                                problem_ref=solved["problem_ref"])])
        text = {"D01": r"تابع \((x_1-3)^2+(x_2+2)^2+(x_3-5)^2\) با حل‌گر ثبت‌شده حل و بازحساب شد.",
                "D06": r"هزینهٔ سفارش \(q\) در همهٔ گزینه‌های مجاز محاسبه و با ارزیاب تولیدشده بازحساب شد."}.get(
                    case, "نامزد محاسبه‌شده با کنترل‌های گزارش بررسی شد.")
        return _wire(kind="final", answer_type="computed_result", answer_markdown=text,
                     problem_ref=solved["problem_ref"], result_refs=[solved["run_ref"]],
                     verification_refs=[results["checked"]["data"]["verification_ref"]],
                     source_refs=[results["guide"]["data"]["source_ref"]] if "guide" in results else [])


class Campaign:
    """One fixed set of jobs and conservative reservations in an isolated private directory."""

    def __init__(self, path):
        self.path = path
        with sqlite3.connect(path) as conn:
            conn.executescript("""
                CREATE TABLE IF NOT EXISTS plan (id INTEGER PRIMARY KEY CHECK(id=1), payload TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS cases (case_id TEXT PRIMARY KEY, job_id TEXT UNIQUE, status TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS charges (call_id TEXT PRIMARY KEY, job_id TEXT NOT NULL, at TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS integrity_stop (id INTEGER PRIMARY KEY CHECK(id=1), reason TEXT NOT NULL);
            """)

    def freeze(self, plan):
        value = canonical_bytes(plan).decode()
        with sqlite3.connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            old = conn.execute("SELECT payload FROM plan WHERE id=1").fetchone()
            if old and old[0] != value:
                raise ValueError("DYNAMIC_PLAN_CHANGED")
            conn.execute("INSERT OR IGNORE INTO plan VALUES (1,?)", (value,))

    def case(self, name):
        with sqlite3.connect(self.path) as conn:
            return conn.execute("SELECT job_id, status FROM cases WHERE case_id=?", (name,)).fetchone()

    def mark(self, name, status, job=None):
        with sqlite3.connect(self.path) as conn:
            conn.execute("""INSERT INTO cases VALUES (?,?,?) ON CONFLICT(case_id) DO UPDATE SET
                status=excluded.status, job_id=COALESCE(excluded.job_id,cases.job_id)""", (name, job, status))

    def integrity_stop(self, reason=None):
        with sqlite3.connect(self.path) as conn:
            if reason is not None:
                conn.execute("INSERT OR IGNORE INTO integrity_stop VALUES (1,?)", (reason,))
            row = conn.execute("SELECT reason FROM integrity_stop WHERE id=1").fetchone()
            return row[0] if row else None

    def usage(self, repo):
        from p_mc_optimizer.agent.model_usage import model_counts

        with sqlite3.connect(self.path) as conn:
            charged = conn.execute("SELECT count(*) FROM charges").fetchone()[0]
            jobs = conn.execute("SELECT job_id FROM cases WHERE job_id IS NOT NULL").fetchall()
        with repo.connect() as conn:
            calls = [dict(row) for (job,) in jobs for row in conn.execute(
                "SELECT status,metadata FROM agent_model_calls WHERE job=?", (job,))]
        return model_counts(calls) | {"campaign_reservations": charged}

    def charge(self, job, call):
        with sqlite3.connect(self.path) as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT reason FROM integrity_stop WHERE id=1").fetchone():
                raise ApiError(409, "CAMPAIGN_INTEGRITY_STOP", "کمپین در پی خطای یکپارچگی متوقف شده است.")
            plan = json.loads(conn.execute("SELECT payload FROM plan WHERE id=1").fetchone()[0])
            case = conn.execute("SELECT case_id,status FROM cases WHERE job_id=?", (job,)).fetchone()
            if not case or case[1] != "RUNNING":
                raise ApiError(409, "UNBOUND_CAMPAIGN_JOB", "کار مجاز این کمپین فعال نیست.")
            used = conn.execute("SELECT count(*) FROM charges").fetchone()[0]
            case_used = conn.execute("SELECT count(*) FROM charges WHERE job_id=?", (job,)).fetchone()[0]
            if used >= plan["ceiling"] or case_used >= plan["job_caps"][case[0]]:
                raise ApiError(409, "CAMPAIGN_SEND_CAP", "سقف محافظه‌کارانهٔ ارسال تمام شد.")
            if conn.execute("SELECT 1 FROM charges WHERE call_id=?", (call,)).fetchone():
                raise ApiError(409, "DUPLICATE_CAMPAIGN_SEND", "شناسهٔ ارسال قبلاً مصرف شده است.")
            conn.execute("INSERT INTO charges VALUES (?,?,?)", (call, job, _time()))


def _copy_profile(source, target_repo, profile):
    path = source.resolve() / "state.sqlite3"
    if not path.is_file():
        raise ValueError("PROFILE_SOURCE_DB_MISSING")
    with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as source_db, target_repo.transaction() as dest:
        row = source_db.execute("""SELECT profile_id,revision,credential_ref,settings,created_at
                                FROM provider_profiles WHERE profile_id=? ORDER BY revision DESC LIMIT 1""",
                                (profile,)).fetchone()
        if row is None:
            raise ValueError("PROFILE_ID_NOT_FOUND")
        credential = source_db.execute("""SELECT credential_ref,origin,generation,storage_mode
                                          FROM credential_refs WHERE credential_ref=?""", (row[2],)).fetchone()
        if not credential or credential[-1] != "os_keyring":
            raise ValueError("PERSISTED_OS_KEYRING_CREDENTIAL_REQUIRED")
        dest.execute("INSERT OR IGNORE INTO credential_refs VALUES (?,?,?,?)", credential)
        dest.execute("INSERT OR IGNORE INTO provider_profiles VALUES (?,?,?,?,?)", row)
        stored = dest.execute("SELECT generation FROM credential_refs WHERE credential_ref=?", (row[2],)).fetchone()
        if stored is None or stored[0] != credential[2]:
            raise ValueError("FROZEN_PROFILE_GENERATION_CHANGED")


def _offline_profile(client):
    state = _checked(client.put("/settings/llm/profile", json={
        "expected_revision": None, "preset": "custom_openai_compatible", "base_url": "https://offline.example.test/v1",
        "model": "dynamic-offline-fixture", "protocol": "chat_completions_v1", "response_mode": "json_schema",
        "token_limit_field": "max_completion_tokens", "max_output_tokens": 4096,
        "connection_test_max_output_tokens": 256, "request_timeout_seconds": 90,
    }))
    profile = state["profile"]
    _checked(client.put("/settings/llm/credential", json={
        "profile_id": profile["profile_id"], "profile_revision": profile["revision"],
        "expected_credential_generation": state["credential_status"]["credential_generation"],
        "api_key": "offline-dynamic-fixture-key-no-network", "storage_mode": "session", "target_job_id": None,
    }))
    return profile["profile_id"]


def _case_number(case):
    return PLAN["cases"][case]["case"] if case in LIVE else case


def _frozen_plan(mode, cap, gateway, profile):
    is_live = mode == "live"
    runtime = gateway.agent_profile(profile)
    settings = gateway.profile_snapshot(runtime["profile_id"], runtime["revision"], require_ready=False)
    with subprocess.Popen(["git", "rev-parse", "HEAD"], cwd=ROOT,
                          stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True) as process:
        code_sha = process.communicate()[0].strip() or None
    if code_sha is None and (ROOT / "MANIFEST.json").is_file():
        code_sha = json.loads((ROOT / "MANIFEST.json").read_text(encoding="utf-8"))["commit"]
    if is_live and not code_sha:
        raise ValueError("LIVE_CODE_SHA_UNAVAILABLE")
    return {
        "suite": mode, "code_sha": code_sha, "package_version": __version__,
        "source_sha256": _sha(canonical_bytes(source_manifest())), "policy_sha256": _sha(canonical_bytes(PLAN)),
        "profile": {**runtime, "provider": settings["preset"],
                    "effective_model_timeout_seconds": min(settings["request_timeout_seconds"],
                                                           PLAN["budget"]["model_timeout_seconds"])},
        "ceiling": cap, "job_caps": {name: PLAN["cases"][name]["model_calls"] if is_live else 12
                                    for name in (LIVE if is_live else OFFLINE)},
        "cases": {name: {"prompt": PROMPTS[_case_number(name)], "files": {
            item.name: _sha(item.read_bytes()) for item in INPUTS.get(_case_number(name), ())
        }} for name in (LIVE if is_live else OFFLINE)}, "seed": PLAN["seed"], "budget": PLAN["budget"],
    }


def _new_job(client, case, profile):
    base = _case_number(case)
    uploads = [_checked(client.post("/agent/artifacts", files={"file": (item.name, item.read_bytes())}), 201)
               for item in INPUTS.get(base, ())]
    review = base == "D01"
    budget = {key: value for key, value in PLAN["budget"].items() if value is not None}
    budget["model_calls"] = PLAN["cases"][case]["model_calls"] if case in LIVE else 12
    return _checked(client.post("/agent/jobs", json={
        "message": PROMPTS[base], "provider_profile_id": profile, "base_seed": PLAN["seed"],
        "upload_refs": [row["artifact_ref"] for row in uploads], "review_formulation": review,
        "search_allowed": False, "web_allowed": False, "budget_overrides": budget,
    }), 202)["job_id"]


def _drive(client, engine, identity, live):
    before_review = None
    state = _checked(client.get(f"/agent/jobs/{identity}"))
    if state["status"] == "queued":
        engine.run_one()
        state = _checked(client.get(f"/agent/jobs/{identity}"))
    if state["status"] == "waiting_review":
        before_review = state
        pending = state["review"]["pending"]
        if live:
            print(json.dumps({"job_id": identity, "pending": pending, "formulations": state["workspace"]["formulations"]},
                             ensure_ascii=False, indent=2), flush=True)
            try:
                approval = input("Enter the exact pending problem SHA to approve this revision: ").strip()
            except EOFError:
                return state, before_review
            if approval != pending["problem_sha256"]:
                return state, before_review
        _checked(client.post(f"/agent/jobs/{identity}/review", json={
            **{key: pending[key] for key in ("review_id", "problem_ref", "problem_sha256", "revision") if key in pending},
            "decision": "approve",
        }), 202)
        engine.run_one()
        state = _checked(client.get(f"/agent/jobs/{identity}"))
    return state, before_review


def acceptance(case, report, ledger, before_review):
    """Independent acceptance, never read by FixtureModel or staged as input."""
    reference = json.loads((DYNAMIC / "oracles.json").read_text(encoding="utf-8"))[case]
    facts = report["facts"]
    presentation = facts["presentation"]
    values = presentation.get("solution") or {}
    objective = presentation.get("objective_values") or []
    model_record = facts.get("problem") or {}
    model = model_record.get("problem") or {}
    tools = [row["tool"] for row in ledger["tool_invocations"] if row["status"] == "succeeded"]
    levels = {"D04": "registered_checker", "D05": "registered_checker", "D06": "generated_evaluator"}
    selected = facts.get("selected") or {}
    checks = {
        "computed_final": (report.get("final") or {}).get("answer_type") == "computed_result",
        "verification_passed": presentation["validation_status"] == "passed" and
                               presentation["verification_level"] == levels.get(case, "registered_expression"),
        "selected_same_model": bool(presentation["presented_candidate_ref"] and
                                    (selected.get("candidate") or {}).get("problem_ref") == model_record.get("ref")),
        "objective_oracle": len(objective) == 1 and isclose(objective[0], reference["objective"], rel_tol=0,
                                                            abs_tol=reference.get("objective_atol", 1e-8)),
    }
    if case in {"D01", "D02"}:
        from p_mc_optimizer.agent.problems import AgentProblem
        expected = AgentProblem.model_validate(PROFESSOR if case == "D01" else PRODUCTION).model_dump(mode="json")
        same_variables = [(row["name"], row["type"], row["lower"], row["upper"]) for row in model.get("variables", [])]
        def syntax(expression):
            return ast.dump(ast.parse(expression, mode="eval"))

        checks["model"] = sorted(same_variables) == sorted(
            (row["name"], row["type"], row["lower"], row["upper"]) for row in expected["variables"]
        ) and model.get("deterministic") is True and [
            (row["sense"], syntax(row["expression"])) for row in model.get("objectives", [])
        ] == [(row["sense"], syntax(row["expression"])) for row in expected["objectives"]] and sorted(
            (syntax(row["lhs"]), row["relation"], syntax(row["rhs"])) for row in model.get("constraints", [])
        ) == sorted((syntax(row["lhs"]), row["relation"], syntax(row["rhs"])) for row in expected["constraints"])
        checks["point_oracle"] = values.keys() == reference["values"].keys() and all(
            isclose(values[key], value, abs_tol=reference["point_atol"], rel_tol=0)
            for key, value in reference["values"].items())
        checks["solver_and_verifier"] = "run_solver" in tools and "verify_solution" in tools
        if case == "D01":
            reviews = facts["workspace"]["review"]["history"]
            approved = next((row for row in reviews if row["decision"] == "approve"), {})
            checks["review_gate"] = bool(before_review and before_review["usage"]["compute_seconds"] == 0 and
                                         approved.get("problem_ref") == model_record["ref"])
            events = ledger["events"]
            approval_seq = next((row["seq"] for row in events
                                 if row["payload"]["type"] == "formulation_review_approved"), None)
            operation_seq = next((row["seq"] for row in events if row["payload"].get("tool") == "run_solver"
                                  and row["payload"]["type"] == "tool_started"), None)
            checks["pending_call_continued"] = bool(approval_seq and operation_seq and approval_seq < operation_seq and
                not any(approval_seq < row["seq"] < operation_seq and row["payload"]["type"] == "model_sending"
                        for row in events))
    elif case == "D03":
        import csv
        from itertools import permutations
        with INPUTS[case][0].open(newline="") as stream:
            csv_reader = csv.DictReader(stream)
            jobs = csv_reader.fieldnames[1:]
            rows = list(csv_reader)
        best = min((sum(int(row[job]) for row, job in zip(rows, order, strict=True)), order) for order in permutations(jobs))
        checks["assignment_oracle"] = best[0] == reference["objective"] and dict(
            zip((row["worker"] for row in rows), best[1], strict=True)) == reference["assignment"]
        checks["local_python"] = report["facts"]["python_backend"] == "local_process" and "read_data" in tools and             "run_python" in tools and "verify_solution" in tools
        # The verified model binds one binary to each worker/job pair. Compare names from the fixture model.
        checks["binary_assignment"] = {name for name, value in values.items() if value == 1} == {
            f"x_{wi}_{jobs.index(job)}" for wi, job in enumerate(best[1])}
    elif case == "D04":
        checks["route_oracle"] = values.get("route") in reference["routes"]
        checks["guide_read"] = "read_source" in tools and any(
            row.get("source_kind") == "uploaded_document" and row.get("text")
            for row in (inv.get("result", {}).get("data") or {} for inv in ledger["tool_invocations"] if inv.get("result")))
    elif case == "D05":
        checks["schedule_oracle"] = bool(values.get("tasks") and max(row["end"] for row in values["tasks"]) == 5)
    else:
        data = json.loads(INPUTS[case][0].read_text(encoding="utf-8"))
        from itertools import accumulate
        totals = list(accumulate(data["demands"]))
        costs = [(q * data["purchase_cost"]
                  + sum(max(q - previous, 0) * data["holding_cost"] for previous in totals)
                  + sum((d - min(d, max(0, q - preceding))) * data["lost_sale_penalty"]
                        for d, preceding in zip(data["demands"], [0, *totals[:-1]], strict=True)))
                 for q in range(data["order_lower"], data["order_upper"] + 1)]
        checks["inventory_oracle"] = costs == reference["all_costs"] and values == {"q": reference["q"]} and             (selected.get("check") or {}).get("metrics", {}).get("ending_stock") == reference["ending_stock"]
        checks["actual_callback"] = any(
            (r.get("usage") or {}).get("evaluation_accounting") != "metered" and
            ((r.get("usage") or {}).get("observed_evaluator_calls") or 0) > 0
            for r in facts["records"] if r["kind"] == "run")
    checks["api_count_consistent"] = report["usage"]["live_api_attempts"] == sum(
        row["metadata"].get("execution_mode") == "live_api" and row["metadata"].get("dispatch_started") is True
        for row in ledger["model_calls"])
    return checks


def execute(suite, data, output, cases, *, profile_id=None, profile_source=None, limit=None, plan_only=False,
            resume_interrupted=False):
    live = suite == "live"
    if live and (not profile_id or limit is None or not 1 <= limit <= PLAN["aggregate_api_attempts"]):
        raise ValueError("LIVE_PROFILE_SOURCE_AND_EXPLICIT_CAP_REQUIRED")
    if live and profile_source is None:
        from p_mc_optimizer.config import data_directory
        profile_source = data_directory(None)
    if not live and any(x is not None for x in (profile_id, profile_source, limit)):
        raise ValueError("OFFLINE_DISALLOWS_LIVE_PROFILE_OR_CAP")
    allowed = LIVE if live else OFFLINE
    if not cases or any(case not in allowed for case in cases):
        raise ValueError("INVALID_CAMPAIGN_CASE")
    if data.resolve().is_relative_to(output.resolve()) or output.resolve().is_relative_to(data.resolve()):
        raise ValueError("KEEP_PRIVATE_DATA_AND_EXPORTED_EVIDENCE_SEPARATE")
    if profile_source and profile_source.resolve() == data.resolve():
        raise ValueError("LIVE_REQUIRES_ISOLATED_DATA")
    if data.exists() and any(data.iterdir()) and not (data / "dynamic-campaign.sqlite3").is_file():
        raise ValueError("CAMPAIGN_REQUIRES_EMPTY_DATA_DIRECTORY")
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    output.mkdir(parents=True, exist_ok=True)
    with FileLock(str(data / "dynamic-runner.lock"), timeout=0):
        runner = Campaign(data / "dynamic-campaign.sqlite3")
        token = secrets.token_urlsafe(32)
        save_compute_settings(data, ComputeSettings(backend="local_process"))
        app = create_app(data, token, transport=None if live else httpx.MockTransport(FixtureModel()),
                         agent_campaign_guard=runner.charge if live else None, agent_autostart=False)
        gateway, engine = app.state.gateway, app.state.agent
        client = TestClient(app, headers={"X-PMC-Internal-Token": token, "X-PMC-Agent-Session": uuid4().hex})
        if live:
            _copy_profile(profile_source, engine.repo, profile_id)
        else:
            state = gateway.get_profile()
            profile_id = state["profile"]["profile_id"] if state.get("profile") else _offline_profile(client)
            if state.get("profile"):
                # The offline key is process-local. Rebind it only for a new case, never for a queued job.
                if any(runner.case(case) and runner.case(case)[1] not in TERMINAL for case in cases):
                    raise ValueError("OFFLINE_INTERRUPTED_FIXTURE_REQUIRES_ORIGINAL_PROCESS")
                _checked(client.put("/settings/llm/credential", json={
                    "profile_id": profile_id, "profile_revision": state["profile"]["revision"],
                    "expected_credential_generation": state["credential_status"]["credential_generation"],
                    "api_key": "offline-dynamic-fixture-key-no-network", "storage_mode": "session", "target_job_id": None,
                }))
        frozen = _frozen_plan(suite, limit or 0, gateway, profile_id)
        if not live:
            frozen["profile"].pop("credential_generation")
        runner.freeze(frozen)
        plan_path = output / f"{suite}_frozen_plan.json"
        if not plan_path.exists():
            save_document(plan_path, frozen)
        if plan_only or runner.integrity_stop():
            used = runner.usage(engine.repo)
            return {"suite": suite, "status": "BLOCKED" if runner.integrity_stop() else "NOT_RUN",
                    "reason": runner.integrity_stop(), "actual_live_api_attempts": used["live_api_attempts"],
                    "campaign_usage": used}
        engine.recover()
        results = {}
        for case in (name for name in allowed if name in cases):
            previous = runner.case(case)
            if previous and previous[1] in TERMINAL:
                results[case] = {"status": previous[1], "job_id": previous[0], "reused": True}
                continue
            if previous and not previous[0]:
                raise ValueError("CASE_CREATION_OUTCOME_UNKNOWN")
            if previous:
                identity = previous[0]
            else:
                runner.mark(case, "CREATING")
                identity = _new_job(client, case, profile_id)
            runner.mark(case, "RUNNING", identity)
            if engine.get(identity)["status"] == "interrupted" and resume_interrupted:
                previous_report = _checked(client.get(f"/agent/jobs/{identity}/report"))
                save_document(output / f"{case}-interrupted-{uuid4().hex[:8]}.json", previous_report)
                _checked(client.post(f"/agent/jobs/{identity}/resume"), 202)
            state, before_review = _drive(client, engine, identity, live)
            if state["status"] in {"waiting_review", "waiting_user", "queued", "running", "interrupted"}:
                status = "BLOCKED" if state["status"] in {"waiting_user", "interrupted"} else "NOT_RUN"
                runner.mark(case, state["status"], identity)
                results[case] = {"status": status, "job_id": identity, "reason": state["status"]}
                pending_path = output / f"{case}-pending-{uuid4().hex[:8]}.json"
                save_document(pending_path, {"state": state, "ledger": collect_trace(engine, identity)})
                break
            destination = output / case
            destination.mkdir(exist_ok=False)
            ledger = collect_trace(engine, identity)
            report = _checked(client.get(f"/agent/jobs/{identity}/report"))
            checks = acceptance(_case_number(case), report, ledger, before_review)
            before = state["usage"]
            html = client.get(f"/agent/jobs/{identity}/report?format=html")
            reopened = _checked(client.get(f"/agent/jobs/{identity}/report"))
            after = _checked(client.get(f"/agent/jobs/{identity}"))["usage"]
            checks["reopen_download_zero_usage"] = html.status_code == 200 and report == reopened and before == after
            if not live:
                checks["zero_real_api"] = before["live_api_attempts"] == 0 and before["offline_model_calls"] > 0
            if state["termination_reason"] == "provider_error":
                status = "BLOCKED"
            else:
                status = "PASS" if all(checks.values()) else "FAIL"
            results[case] = {"job_id": identity, "status": status, "checks": checks, "usage": report["usage"]}
            save_document(destination / "report.json", report)
            save_document(destination / "ledger.json", ledger)
            if before_review:
                save_document(destination / "before_review.json", before_review)
            (destination / "report.html").write_bytes(html.content)
            save_document(destination / "outcome.json", results[case])
            runner.mark(case, status, identity)
            integrity = {"INVALID_REFERENCE", "RUNTIME_ENVIRONMENT_CHANGED", "SOURCE_SNAPSHOT_CHANGED",
                         "INPUT_SNAPSHOT_MISMATCH", "PROBLEM_BINDING_CHANGED"}
            if live and any((row.get("result", {}).get("error") or {}).get("code") in integrity
                            for row in ledger["tool_invocations"] if row.get("result")):
                runner.integrity_stop(f"{case}: shared job, source or runtime integrity failure")
                break
        consumption = runner.usage(engine.repo)
        summary = {"suite": suite, "results": results, "campaign_usage": consumption,
                   "actual_live_api_attempts": consumption["live_api_attempts"]}
        filename = "suite_summary.json" if not (output / "suite_summary.json").exists() else f"suite_summary-{uuid4().hex[:8]}.json"
        save_document(output / filename, summary)
        return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", choices=("offline", "live"), default="offline")
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--artifacts-dir", type=Path, required=True)
    parser.add_argument("--cases")
    parser.add_argument("--profile-id")
    parser.add_argument("--profile-source-dir", type=Path)
    parser.add_argument("--max-api-attempts", type=int)
    parser.add_argument("--plan-only", action="store_true")
    parser.add_argument("--resume-interrupted", action="store_true")
    args = parser.parse_args(argv)
    selected = args.cases.split(",") if args.cases else (LIVE if args.suite == "live" else OFFLINE)
    result = execute(args.suite, args.data_dir, args.artifacts_dir, selected, profile_id=args.profile_id,
                     profile_source=args.profile_source_dir, limit=args.max_api_attempts, plan_only=args.plan_only,
                     resume_interrupted=args.resume_interrupted)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 1 if any(row["status"] == "FAIL" for row in result.get("results", {}).values()) else 0


if __name__ == "__main__":
    raise SystemExit(main())
