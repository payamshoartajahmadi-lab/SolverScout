"""Opt-in P3 A/C with real local numerics and a controlled, in-process provider.

Run explicitly with SOLVERSCOUT_P3_CATALOG_EVIDENCE and SOLVERSCOUT_P3_CATALOG_DATA
set to new directories. The regular regression suite does not collect this file.
"""

import hashlib
import json
import os
import platform
import socket
import subprocess
from contextlib import contextmanager
from importlib.metadata import version
from ipaddress import ip_address
from math import isclose
from multiprocessing import get_context
from pathlib import Path
from statistics import median
from time import monotonic, sleep
from uuid import uuid4

import httpx
import numpy as np
import pytest

from p_mc_optimizer.catalog.adapter import resolve_configuration
from p_mc_optimizer.catalog.qualification import QUALIFICATION_FE_PER_CONFIG
from p_mc_optimizer.domain.models import (
    NUMERIC_ATOL, NUMERIC_RTOL, PILOT_EVALUATIONS, PILOT_REPEATS, PREFLIGHT_EVALUATIONS,
    PROFILE_EVALUATIONS, VERIFICATION_EVALUATIONS,
)
from p_mc_optimizer.llm.gateway import LLMGateway
from p_mc_optimizer.persistence.repository import Repository
from p_mc_optimizer.research.contracts import ExecutionPolicyInputV2
from p_mc_optimizer.workflow import graph
from p_mc_optimizer.workflow.worker import run_claimed

from test_llm_gateway import checked, completion, save_profile, set_key
from test_llm_workflow import local_api


DE = "mealpy:evolutionary_based.DE:OriginalDE"
PSO = "mealpy:swarm_based.PSO:OriginalPSO"
ABC = "mealpy:swarm_based.ABC:OriginalABC"
MASTER_SEED = 1405
REFERENCE_ATOL = 1e-6
JOB_FE = 5502
JOB_SECONDS = 120
QUALIFICATION_SECONDS = 120
METHODS = {"DE30": (DE, {"pop_size": 30}), "DE40": (DE, {"pop_size": 40}), "PSO": (PSO, {}), "ABC": (ABC, {})}
PROBLEM_PATH = Path(__file__).resolve().parents[1] / "examples" / "p3_catalog_product.json"
PROBLEM = json.loads(PROBLEM_PATH.read_text(encoding="utf-8"))
POLICY = {
    "policy_version": "2.0", "portfolio_id": "continuous_catalog_v2", "selection_policy": "catalog_llm_then_pilot",
    "configuration_policy": "ela_de_v1", "max_objective_evaluations": JOB_FE, "max_compute_seconds": JOB_SECONDS,
    "master_seed": MASTER_SEED, "explain_via_llm": False,
}


def _write_json(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def _post(client, path, payload, status=202):
    return checked(client.post(path, json=payload, headers={"Idempotency-Key": str(uuid4())}), status)


def _plan():
    policy = ExecutionPolicyInputV2.model_validate(POLICY)
    budget = {
        "preflight": PREFLIGHT_EVALUATIONS, "profile": PROFILE_EVALUATIONS,
        "pilot": policy.candidate_count * PILOT_REPEATS * PILOT_EVALUATIONS, "main": policy.main_evaluations,
        "verification": VERIFICATION_EVALUATIONS,
    }
    assert sum(budget.values()) == JOB_FE
    qualification = len(METHODS) * QUALIFICATION_FE_PER_CONFIG
    return {
        "job_limit_fe": JOB_FE, "job_limit_seconds": JOB_SECONDS, "stages": budget,
        "qualification_limit_fe": qualification, "qualification_limit_seconds": QUALIFICATION_SECONDS,
        "total_limit_fe": qualification + JOB_FE, "master_seed": MASTER_SEED, "reference_absolute_tolerance": REFERENCE_ATOL,
        "problem_input_sha256": hashlib.sha256(PROBLEM_PATH.read_bytes()).hexdigest(),
        "control": {"provider": "httpx.MockTransport", "real_llm_contacts": 0, "numeric_rounds": 1},
    }


def _isolate_network(monkeypatch):
    resolve = socket.getaddrinfo
    connect = socket.socket.connect

    def local(host):
        return host in (None, "localhost", b"localhost") or ip_address(host).is_loopback

    def guarded_resolve(host, *args, **kwargs):
        assert local(host), "P3 scenario A only permits loopback sockets"
        return resolve(host, *args, **kwargs)

    def guarded_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            assert local(address[0]), "P3 scenario A only permits loopback sockets"
        return connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_resolve)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)
    monkeypatch.setattr(LLMGateway, "_latest_test", staticmethod(
        lambda *_: {"status": "succeeded", "finished_at": "2026-01-01T00:00:00Z"}
    ))


def _capture_dispatch(monkeypatch):
    records = []
    real_dispatch = graph.run_execution

    def capture(request, **kwargs):
        result = real_dispatch(request, **kwargs)
        records.append({
            "job_id": request.job_id, "execution_id": request.execution_id, "phase": request.phase,
            "seed": request.seed, "evaluation_quota": request.evaluation_quota,
            "started": result.started_evaluations, "successful": result.successful_evaluations,
            "history_sha256": result.history_sha256,
            "trial": request.trial.model_dump(mode="json") if request.trial is not None else None,
        })
        return result

    monkeypatch.setattr(graph, "run_execution", capture)
    return records


def _advisor(calls):
    def reply(request):
        body = json.loads(request.content)
        assert body["response_format"]["json_schema"]["name"] == "advisor_v2"
        assert not calls, "Scenario A's controlled provider allows one advisor response."
        context = json.loads(body["messages"][-1]["content"])
        cards = context["solver_cards"]
        assert not context["require_web"] and not context["evidence"]
        assert len(cards) == 3 and {row["implementation_id"] for row in cards} == {DE, PSO, ABC}
        calls.append(context)
        return completion({
            "schema_version": "2.0", "status": "ready", "reason_codes": [], "research_findings": [],
            "uncertainty_notes": None, "candidates": [{
                "implementation_id": card["implementation_id"], "config_id": card["config_id"],
                "card_ref": card["implementation_id"], "rationale_fa": "پیکربندی مجاز از کارت ثابت همین کار",
                "evidence_refs": [], "evidence_scope": None,
            } for card in cards],
        }, usage={"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}, model="p3-controlled-advisor")

    return reply


def _qualify(client, plan, evidence, output):
    _post(client, "/catalog/discover", None, 200)
    configs = {label: resolve_configuration(method, overrides) for label, (method, overrides) in METHODS.items()}
    assert all(configs.values())
    registered = _post(client, "/catalog/configurations", {"implementation_id": DE, "overrides": {"pop_size": 40}}, 200)
    identities = {label: config.config_id for label, config in configs.items()}
    assert registered["config_id"] == identities["DE40"] != identities["DE30"]
    batch = _post(client, "/catalog/qualifications", {
        "config_ids": sorted(identities.values()), "max_seconds": QUALIFICATION_SECONDS, "scope": "base",
    })
    evidence.update({"config_ids": identities, "qualification": batch})
    assert batch["max_evaluations"] == plan["qualification_limit_fe"]
    deadline = monotonic() + QUALIFICATION_SECONDS + 5
    while batch["status"] == "running" and monotonic() < deadline:
        sleep(0.2)
        batch = checked(client.get(f"/catalog/qualifications/{batch['qualification_id']}"))
    evidence["qualification"] = batch
    _write_json(output / "A-evidence.json", evidence)
    assert batch["status"] == "completed", batch
    assert len(batch["reports"]) == len(METHODS)
    assert all(row["status"] == "qualified" and row["pilot_500_compatible"] for row in batch["reports"])
    assert 0 < batch["started_evaluations"] <= plan["qualification_limit_fe"] and batch["charged_unknown"] == 0
    qualified = checked(client.get("/catalog/configurations?status=qualified&limit=250"))
    assert set(identities.values()) <= {row["config_id"] for row in qualified["items"]}
    return qualified["catalog_hash"]


def _saved_job(client, job_id):
    archive = checked(client.get(f"/jobs/{job_id}/report"))
    artifacts = {artifact["kind"]: artifact for artifact in archive["artifacts"]}
    saved = {}
    for kind in ("report_json", "report_html"):
        artifact = artifacts[kind]
        content = client.get(f"/artifacts/{artifact['artifact_id']}").raise_for_status().content
        assert artifact["job_id"] == job_id and artifact["size"] == len(content)
        assert hashlib.sha256(content).hexdigest() == artifact["sha256"]
        saved[kind] = content
    assert json.loads(saved["report_json"]) == archive["report"]
    return archive, saved


def _serve_reopened(listener, data, token, calls):
    import uvicorn

    from p_mc_optimizer.api import create_app

    def unexpected_provider(_):
        with calls.get_lock():
            calls[0] += 1
        raise RuntimeError("The reopened instance accepts only saved report and history reads")

    def unexpected_execution(*_args, **_kwargs):
        with calls.get_lock():
            calls[1] += 1
        raise RuntimeError("The reopened instance accepts only saved report and history reads")

    graph.run_execution = unexpected_execution
    app = create_app(data, token, transport=httpx.MockTransport(unexpected_provider), agent_autostart=False)
    uvicorn.Server(uvicorn.Config(app, access_log=False, log_config=None, lifespan="off")).run(sockets=[listener])


@contextmanager
def _fresh_api(data):
    token = str(uuid4())
    context = get_context("spawn")
    calls = context.Array("i", [0, 0])
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.setblocking(False)
        address = f"http://127.0.0.1:{listener.getsockname()[1]}"
        process = context.Process(target=_serve_reopened, args=(listener, data, token, calls))
        process.start()
        try:
            with httpx.Client(base_url=address, headers={"X-PMC-Internal-Token": token}, timeout=15, trust_env=False) as client:
                deadline = monotonic() + 15
                while process.is_alive() and monotonic() < deadline:
                    try:
                        if client.get("/jobs", timeout=0.25).is_success:
                            break
                    except (httpx.ConnectError, httpx.TimeoutException):
                        sleep(0.1)
                else:
                    pytest.fail("The fresh application process did not reopen saved scenario A state")
                yield client, process.pid, calls
        finally:
            if process.is_alive():
                process.terminate()
                process.join(timeout=8)
            if process.is_alive():
                process.kill()
                process.join(timeout=5)


def _check_a(report, ledger, dispatches, identities, advisor, plan):
    observations = {row["execution_id"]: row for row in dispatches}
    assert len(observations) == len(dispatches) == len(ledger)
    assert {row["execution_id"] for row in ledger} == observations.keys()
    phases = {name: 0 for name in plan["stages"]}
    for row in ledger:
        dispatch = observations[row["execution_id"]]
        assert row["job_id"] == dispatch["job_id"] == report["job_id"]
        assert row["known_started"] == dispatch["started"] and row["charged_unknown"] == row["reserved_active"] == 0
        assert row["request"] == dispatch["trial"] and row["outcome"]["history_sha256"] == dispatch["history_sha256"]
        phases[row["phase"]] += row["known_started"]
    assert phases == plan["stages"]
    assert sum(phases.values()) == report["budget"]["known_started"] == JOB_FE
    assert report["policy"]["master_seed"] == MASTER_SEED and report["policy"]["configuration_policy"] == "ela_de_v1"
    assert report["job_status"] == "completed" and report["solution_status"] == "valid_best_found"
    assert report["effective_selection_policy"] == "catalog_llm_then_pilot"
    assert report["input"]["kind"] == "structured_problem"
    spec = report["problem_revision"]["spec"]
    assert [(row["name"], row["type"], row["lower"], row["upper"]) for row in spec["variables"]] == [
        ("x1", "real", -1.0, 1.0), ("x2", "real", -1.0, 1.0),
    ]
    assert spec["objective"]["source"] == PROBLEM["objective"]["source"] and spec["objective"]["sense"] == "minimize"
    assert not spec["constraints"] and not spec["parameters"] and spec["deterministic"]

    profile = report["configuration_profile"]
    decision = report["configuration_decision"]
    profile_stage, = [row for row in ledger if row["phase"] == "profile"]
    source = profile["source"]
    assert profile["sample_evaluations"] == PROFILE_EVALUATIONS
    assert source["job_id"] == report["job_id"] and source["execution_id"] == profile_stage["execution_id"]
    assert source["history_artifact_id"] == profile_stage["history_artifact_id"]
    assert source["history_sha256"] == profile_stage["outcome"]["history_sha256"]
    assert source["sampling_seed"] == observations[profile_stage["execution_id"]]["seed"]
    assert profile["profile_ref"] == decision["profile_ref"] and profile["sha256"] == decision["profile_sha256"]
    assert advisor["configuration_profile"]["landscape_features"] == profile["landscape_features"]
    recommendation, = (row for row in decision["recommendations"] if row["implementation_id"] == DE)
    assert recommendation["default_config_id"] == identities["DE30"]
    assert recommendation["effective_config_id"] == decision["mapping"][DE] == identities["DE40"]

    groups = {method: [] for method in (DE, PSO, ABC)}
    for row in ledger:
        if row["phase"] == "pilot":
            groups[row["request"]["implementation_id"]].append(row)
    assert len({row["trial_id"] for rows in groups.values() for row in rows}) == 3 * PILOT_REPEATS
    scores = {}
    for method, rows in groups.items():
        assert sorted(row["request"]["replicate_index"] for row in rows) == list(range(PILOT_REPEATS))
        assert all(row["execution_status"] == "completed" and row["known_started"] == PILOT_EVALUATIONS for row in rows)
        assert all(row["outcome"]["successful_evaluations"] == PILOT_EVALUATIONS and row["outcome"]["error"] is None
                   for row in rows)
        assert all(row["request"]["config_id"] == decision["mapping"][method] for row in rows)
        scores[method] = []
        for row in rows:
            best_record = row["outcome"]["best"]
            x1, x2 = best_record["x"]
            assert -1 <= x1 <= 1 and -1 <= x2 <= 1
            assert best_record["score_for_minimization"] == best_record["objective_raw"]
            assert isclose(best_record["objective_raw"], x1 * x2, abs_tol=NUMERIC_ATOL, rel_tol=NUMERIC_RTOL)
            scores[method].append(best_record["score_for_minimization"])
    scale = max(1.0, *[abs(value) for values in scores.values() for value in values])
    ranks = {}
    for method, values in scores.items():
        q25, q75 = np.quantile(np.asarray(values, dtype="float64") / scale, [0.25, 0.75], method="linear")
        ranks[method] = (median(values), float(q75 - q25), method)
    for metric in report["decision"]["metrics"]:
        method = metric["algorithm_id"]
        assert metric["eligible"] and (metric["median_score"], metric["normalized_iqr"], method) == ranks[method]
    winner = min(ranks.values())[2]
    main, = [row for row in ledger if row["phase"] == "main"]
    request = main["request"]
    assert (request["implementation_id"], request["config_id"]) == (winner, decision["mapping"][winner])
    assert (report["selected_algorithm_id"], report["selected_config_id"]) == (winner, request["config_id"])
    selected = report["selected_configuration"]
    numeric = request["numeric_execution"]
    parameters = {row["name"]: row["value"] for row in numeric["effective_configuration"]["parameters"]}
    assert numeric["application"] == "passthrough"
    assert selected["execution_id"] == main["execution_id"] and selected["trial_id"] == main["trial_id"]
    assert selected["effective_parameters"] == parameters == request["configuration_snapshot"]
    assert selected["effective_config_hash"] == numeric["effective_config_hash"] == request["config_id"]
    assert all(row["request"]["numeric_execution"]["effective_config_hash"] == identities["DE40"] for row in groups[DE])

    x1, x2 = report["best_x"]
    objective = x1 * x2
    assert -1 <= x1 <= 1 and -1 <= x2 <= 1
    assert isclose(report["objective_raw"], objective, abs_tol=NUMERIC_ATOL, rel_tol=NUMERIC_RTOL)
    assert isclose(objective, -1.0, abs_tol=REFERENCE_ATOL, rel_tol=0.0)
    origin = report["solution_origin"]
    best, = [row for row in ledger if row["execution_id"] == origin["execution_id"]]
    best_record = best["outcome"]["best"]
    assert best_record["x"] == report["best_x"] and best_record["objective_raw"] == report["objective_raw"]
    assert best_record["evaluation_id"] == origin["evaluation_id"] == report["best_evaluation_id"]
    verification = report["verification"]
    assert verification["reference_evaluation_id"] == origin["evaluation_id"] and verification["validation_status"] == "passed"
    assert all(isclose(value, objective, abs_tol=NUMERIC_ATOL, rel_tol=NUMERIC_RTOL)
               for value in verification["repeat_objective_raw"])
    assert len(verification["repeat_objective_raw"]) == VERIFICATION_EVALUATIONS
    return {"objective": objective, "reference_gap": abs(-1.0 - objective), "best_x": [x1, x2],
            "winner": winner, "selected_configuration": selected, "pilot_ranks": ranks, "main_seed": request["seed"],
            "best_point_origin": origin, "verification_status": verification["validation_status"], "stages_fe": phases}


def test_p3_catalog_a_and_reopen_c(monkeypatch):
    output = Path(os.environ["SOLVERSCOUT_P3_CATALOG_EVIDENCE"])
    data = Path(os.environ["SOLVERSCOUT_P3_CATALOG_DATA"])
    assert not output.exists() and not data.exists() and output.resolve() != data.resolve()
    output.mkdir(parents=True)
    code = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parents[1], text=True).strip()
    plan = _plan()
    evidence = {
        "schema_version": "p3-catalog-acceptance/1", "code_head_at_start": code, "plan": plan,
        "environment": {"platform": platform.platform(), "python": platform.python_version(),
                        "numpy": version("numpy"), "mealpy": version("mealpy")},
        "status": {"A": "IN_PROGRESS", "C": "NOT_RUN"},
    }
    _write_json(output / "A-plan.json", plan)
    _isolate_network(monkeypatch)
    calls = []
    dispatches = _capture_dispatch(monkeypatch)
    try:
        with local_api(data, httpx.MockTransport(_advisor(calls)), agent_autostart=False) as service:
            repo, client, address, token = service
            catalog_hash = _qualify(client, plan, evidence, output)
            settings = save_profile(client)
            checked(set_key(client, settings))
            profile_ref = {name: settings["profile"][name] for name in ("profile_id", "revision")}
            request = {"schema_version": "2.0", "catalog_hash": catalog_hash, "llm_profile": profile_ref,
                       "input": {"kind": "structured_problem", "problem": PROBLEM}, "policy": POLICY}
            job = _post(client, "/jobs", request)
            job_id = evidence["job_id"] = job["job_id"]
            assert not repo.list_executions(job_id)
            owner = str(uuid4())
            claimed = repo.claim_job(owner, job_id=job_id, lease_seconds=600)
            assert claimed is not None
            run_claimed(repo, claimed, owner, api_url=address, token=token)
            job = checked(client.get(f"/jobs/{job_id}"))
            assert job["job_status"] == "completed", (job, repo.list_events(job_id)[-10:])
            ledger = repo.list_executions(job_id)
            archive, saved = _saved_job(client, job_id)
            (output / "A-report.json").write_bytes(saved["report_json"])
            (output / "A-report.html").write_bytes(saved["report_html"])
            assert "تحلیل نمونه‌ها و پیشنهاد پیکربندی" in saved["report_html"].decode()
            assert len(calls) == 1
            check = _check_a(archive["report"], ledger, dispatches, evidence["config_ids"], calls[0], plan)
            evidence.update({"check": check, "catalog_hash": catalog_hash})
            evidence["status"]["A"] = "PASS"
            evidence["total_known_fe"] = evidence["qualification"]["started_evaluations"] + JOB_FE
            assert evidence["total_known_fe"] <= plan["total_limit_fe"]
            checksums = {kind: hashlib.sha256(value).hexdigest() for kind, value in saved.items()}
            evidence["artifact_sha256"] = checksums
            before_count = len(dispatches)
            before_model = len(calls)

        with _fresh_api(data) as (reopened, pid, restart_calls):
            history = checked(reopened.get("/jobs?include_problem_summary=true"))
            assert len(history) == 1 and history[0]["job_id"] == job_id and history[0]["job_status"] == "completed"
            recovered_archive, recovered_files = _saved_job(reopened, job_id)
            assert recovered_archive == archive and recovered_files == saved
            assert os.getpid() != pid
        reopened_repo = Repository(data)
        assert reopened_repo.list_executions(job_id) == ledger and list(restart_calls) == [0, 0]
        assert len(dispatches) == before_count and len(calls) == before_model
        evidence["reopen"] = {"job_id": job_id, "report_sha256": checksums, "new_dispatches": 0,
                              "fresh_fe": 0, "provider_calls": 0, "history_job_status": history[0]["job_status"],
                              "original_api_pid": os.getpid(), "reopened_api_pid": pid}
        evidence["status"]["C"] = "PASS"
    except Exception as error:
        phase = "C" if evidence["status"]["A"] == "PASS" else "A"
        evidence["status"][phase] = "FAIL"
        evidence["error"] = {"kind": type(error).__name__, "message": str(error)}
        raise
    finally:
        evidence.update({"dispatches": dispatches, "controlled_advisor_calls": len(calls), "real_llm_calls": 0})
        _write_json(output / "A-evidence.json", evidence)
