"""Explicit, single-round P2 numeric acceptance with synthetic model responses."""

import json
import os
import socket
from ipaddress import ip_address
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest

from p_mc_optimizer.agent.problems import mealpy_solver
from p_mc_optimizer.catalog.adapter import resolve_configuration
from p_mc_optimizer.execution.supervisor import run_execution
from p_mc_optimizer.llm.gateway import LLMGateway
from p_mc_optimizer.workflow import graph
from p_mc_optimizer.workflow.worker import run_claimed
from test_engine import SECRET, checked, reply, result_of, setup, start, tool


DE = "mealpy:evolutionary_based.DE:OriginalDE"
PSO = "mealpy:swarm_based.PSO:OriginalPSO"
ABC = "mealpy:swarm_based.ABC:OriginalABC"
VARIABLES = [{"name": name, "type": "real", "lower": -1.0, "upper": 1.0} for name in ("x1", "x2")]
CASES = {"A": "x1**2+x2**2", "B": "x1*x2"}


def _loopback_only(monkeypatch):
    resolve = socket.getaddrinfo
    connect = socket.socket.connect

    def local(host):
        return host in (None, "localhost", b"localhost") or ip_address(host).is_loopback

    def guarded_resolve(host, *args, **kwargs):
        assert local(host), "P2 numeric acceptance only permits loopback"
        return resolve(host, *args, **kwargs)

    def guarded_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            assert local(address[0]), "P2 numeric acceptance only permits loopback"
        return connect(sock, address)

    monkeypatch.setattr(socket, "getaddrinfo", guarded_resolve)
    monkeypatch.setattr(socket.socket, "connect", guarded_connect)


def _capture_dispatch(monkeypatch):
    seen, stages = [], []

    def observe(request, **kwargs):
        result = run_execution(request, **kwargs)
        if request.trial is not None:
            trial = request.trial.model_dump(mode="json")
            seen.append({"request": trial, "history_sha256": result.history_sha256,
                         "known_started": result.started_evaluations})
        else:
            stages.append({"execution_id": request.execution_id, "job_id": request.job_id, "phase": request.phase,
                           "seed": request.seed, "known_started": result.started_evaluations,
                           "history_sha256": result.history_sha256})
        return result

    monkeypatch.setattr(graph, "run_execution", observe)
    monkeypatch.setattr(mealpy_solver, "run_execution", observe)
    return seen, stages


def _post(client, resource, json=None, *, status=202):
    return checked(client.post(resource, json=json, headers={"Idempotency-Key": str(uuid4())}), status)


def _qualify(client):
    _post(client, "/catalog/discover", status=200)
    configs = {label: resolve_configuration(method, overrides) for label, method, overrides in (
        ("DE30", DE, {"pop_size": 30}), ("DE40", DE, {"pop_size": 40}),
        ("PSO", PSO, {}), ("ABC", ABC, {}),
    )}
    de40 = _post(client, "/catalog/configurations", {"implementation_id": DE, "overrides": {"pop_size": 40}}, status=200)
    assert de40["config_id"] == configs["DE40"].config_id
    ids = {card.config_id for card in configs.values()}
    batch = _post(client, "/catalog/qualifications", {"config_ids": sorted(ids), "max_seconds": 120, "scope": "base"})
    assert batch["max_evaluations"] == 12_000
    deadline = monotonic() + 125
    while batch["status"] == "running" and monotonic() < deadline:
        sleep(0.2)
        batch = checked(client.get(f"/catalog/qualifications/{batch['qualification_id']}"))
    return configs, batch


def _advisor_record(calls):
    from test_llm_gateway import completion

    def respond(request):
        body = json.loads(request.content)
        assert request.headers["Authorization"] == f"Bearer {SECRET}"
        assert body["response_format"]["json_schema"]["name"] == "advisor_v2"
        context = json.loads(body["messages"][-1]["content"])
        cards = context["solver_cards"]
        assert context["require_web"] is False and not context["evidence"]
        assert len(cards) == 3 and {row["implementation_id"] for row in cards} == {DE, PSO, ABC}
        calls.append(context)
        return completion({
            "schema_version": "2.0", "status": "ready", "reason_codes": [],
            "research_findings": [], "uncertainty_notes": None,
            "candidates": [{
                "implementation_id": row["implementation_id"], "config_id": row["config_id"],
                "card_ref": row["implementation_id"], "rationale_fa": "پاسخ کنترل‌شده به کارت همین کار",
                "evidence_refs": [], "evidence_scope": None,
            } for row in cards],
        })
    return respond


def _saved_catalog_evidence(repo, client, identity):
    archive = checked(client.get(f"/jobs/{identity}/report"))
    report = archive["report"]
    ledger = repo.list_executions(identity)
    verification, = [row for row in ledger if row["phase"] == "verification"]
    history_id = verification["history_artifact_id"]
    history = client.get(f"/artifacts/{history_id}").raise_for_status().content
    html_id, = [row["artifact_id"] for row in archive["artifacts"] if row["kind"] == "report_html"]
    html = client.get(f"/artifacts/{html_id}").raise_for_status().text
    assert "تحلیل نمونه‌ها و پیشنهاد پیکربندی" in html
    de_row, = [row for row in report["configuration_decision"]["recommendations"] if row["implementation_id"] == DE]
    assert de_row["effective_config_id"] in html
    return {"report": report, "ledger": ledger, "verification_history": history.decode()}


def _catalog_case(repo, client, address, token, profile, catalog_hash, expression):
    request = {
        "schema_version": "2.0", "catalog_hash": catalog_hash,
        "llm_profile": {key: profile[key] for key in ("profile_id", "revision")},
        "input": {"kind": "structured_problem", "problem": {
            "schema_version": "1.0", "deterministic": True, "variables": VARIABLES,
            "objective": {"sense": "minimize", "source": {"kind": "expression", "expression": expression}},
            "constraints": [], "parameters": {},
        }},
        "policy": {
            "policy_version": "2.0", "portfolio_id": "continuous_catalog_v2",
            "selection_policy": "catalog_llm_then_pilot", "configuration_policy": "ela_de_v1",
            "max_objective_evaluations": 5502, "max_compute_seconds": 120, "master_seed": 1405,
            "explain_via_llm": False,
        },
    }
    job = _post(client, "/jobs", request)
    identity = job["job_id"]
    owner = str(uuid4())
    claimed = repo.claim_job(owner, job_id=identity, lease_seconds=600)
    assert claimed is not None
    run_claimed(repo, claimed, owner, api_url=address, token=token)
    final = checked(client.get(f"/jobs/{identity}"))
    assert final["job_status"] == "completed", (final, repo.list_events(identity)[-10:])
    return _saved_catalog_evidence(repo, client, identity)


def _agent_model():
    calls = []
    state = {}

    def provider(body):
        calls.append(body)
        index = len(calls)
        if index == 1:
            return reply(calls=[tool("formulation", "register_problem", {"problem": {
                "title": "پذیرش P2 · مسئلهٔ B", "variables": VARIABLES,
                "objectives": [{"name": "value", "sense": "minimize", "expression": CASES["B"]}],
            }})])
        if index == 2:
            registered = result_of(body, "formulation")["data"]
            state["problem_ref"] = registered["problem_ref"]
            assert "profile_problem" in {item["function"]["name"] for item in body["tools"]}
            return reply(calls=[tool("profile", "profile_problem", {
                "problem_ref": state["problem_ref"], "time_limit_seconds": 30,
            })])
        problem_ref = state["problem_ref"]
        if index == 3:
            profile = result_of(body, "profile")
            assert profile["status"] == "succeeded", profile
            state["configuration"] = profile["data"]
            return reply(calls=[tool("cards", "list_capabilities", {"query": DE, "problem_ref": problem_ref})])
        if index == 4:
            configuration = state["configuration"]
            card, = [row for row in result_of(body, "cards")["data"]["items"]
                     if row.get("config_id") == configuration["effective_config_id"]
                     and row["id"] == DE and row["available"]]
            return reply(calls=[tool("solve", "run_solver", {
                "solver_id": card["id"], "config_id": card["config_id"], "problem_ref": problem_ref,
                "profile_ref": configuration["profile_ref"], "seed": 1405, "evaluation_limit": 500,
            })])
        if index == 5:
            solve = result_of(body, "solve")
            assert solve["status"] == "succeeded", solve
            state["run_ref"] = solve["data"]["run_ref"]
            return reply(calls=[tool("check", "verify_solution", {
                "target_ref": state["run_ref"], "problem_ref": problem_ref,
            })])
        assert index == 6
        check = result_of(body, "check")["data"]
        assert check["verification_status"] == "verified_feasible", check
        return reply(content={"kind": "final", "answer_type": "computed_result",
                              "answer_markdown": "جواب این اجرای آزمایشی بررسی شد.", "problem_ref": problem_ref,
                              "result_refs": [state["run_ref"]], "verification_refs": [check["verification_ref"]]})

    return provider, calls


def _agent_case(data):
    from test_llm_gateway import target

    provider, calls = _agent_model()
    engine, client = setup(data, provider, init=False)
    settings = checked(client.get("/settings/llm/profile"))
    checked(client.put("/settings/llm/credential", json={
        **target(settings), "api_key": SECRET, "storage_mode": "session",
    }))
    identity = start(client, "تابع x1*x2 را با متغیرهای حقیقی بین منفی یک و یک کمینه کن.",
                     review_formulation=True, configuration_policy="ela_de_v1",
                     budget_overrides={"objective_evaluations": 1001, "compute_seconds": 120})
    route = f"/agent/jobs/{identity}"
    assert engine.run_one()
    waiting = checked(client.get(route))
    assert waiting["status"] == "waiting_review" and len(calls) == 2, waiting
    assert waiting["usage"]["known_objective_evaluations"] == 0
    pending = waiting["review"]["pending"]
    approved = {key: pending[key] for key in ("review_id", "problem_ref", "problem_sha256")}
    checked(client.post(route + "/review", json={**approved, "decision": "approve"}), 202)
    assert len(calls) == 2
    assert engine.run_one()
    report = checked(client.get(route + "/report"))
    assert report["status"] == "completed" and report["termination_reason"] == "final_answer", (
        report["status"], report["termination_reason"], [(row["tool"], row["status"]) for row in report["facts"]["steps"]],
    )
    assert report["facts"]["selected"]["run"]["parameters"]["pop_size"] == 40
    assert len(calls) == 6 and report["usage"]["live_api_attempts"] == 0
    _, reopened = setup(data, lambda _: pytest.fail("Reopening must remain offline"), init=False)
    assert checked(reopened.get(route + "/report")) == report
    html = reopened.get(route + "/report?format=html").raise_for_status().text
    assert "تحلیل نمونه‌ها و پیشنهاد پیکربندی" in html and len(calls) == 6
    return {"report": report, "fixture_model_calls": len(calls), "preapproval_status": waiting["status"],
            "preapproval_fe": waiting["usage"]["known_objective_evaluations"], "preapproval_usage": waiting["usage"]}


def test_p2_single_round_numeric_acceptance(tmp_path, monkeypatch):
    from scripts.replay_p2_acceptance import reconstruct

    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from test_llm_gateway import save_profile, target
    from test_llm_workflow import local_api

    _loopback_only(monkeypatch)
    dispatches, stages = _capture_dispatch(monkeypatch)
    # Readiness is a fixture. No connection-test endpoint or model probe is used.
    monkeypatch.setattr(LLMGateway, "_latest_test", staticmethod(
        lambda *_: {"status": "succeeded", "finished_at": "2026-01-01T00:00:00Z"}
    ))
    data = tmp_path / "p2"
    evidence = {"schema_version": "p2-acceptance/1", "budget_ceiling": 24005, "cases": {}, "failures": []}
    calls = []
    try:
        with local_api(data, httpx.MockTransport(_advisor_record(calls)), agent_autostart=False) as service:
            repo, client, address, token = service
            configs, evidence["qualification"] = _qualify(client)
            profile_settings = save_profile(client)
            checked(client.put("/settings/llm/credential", json={
                **target(profile_settings), "api_key": SECRET, "storage_mode": "session",
            }))
            profile = profile_settings["profile"]
            inventory = checked(client.get("/catalog/configurations?status=qualified&limit=250"))
            qualified = {card["config_id"] for card in inventory["items"]}
            evidence["expected_configs"] = {name: config.config_id for name, config in configs.items()}
            if not set(evidence["expected_configs"].values()) <= qualified:
                evidence["failures"].append("Four independent base qualifications did not complete successfully.")
            if not evidence["failures"]:
                for label, expression in CASES.items():
                    try:
                        evidence["cases"][label] = _catalog_case(
                            repo, client, address, token, profile, inventory["catalog_hash"], expression,
                        )
                    except (AssertionError, httpx.HTTPError, ValueError) as error:
                        evidence["failures"].append(f"{label}: {error}")
                for case in evidence["cases"].values():
                    identity = case["report"]["job_id"]
                    assert checked(client.get(f"/jobs/{identity}/report"))["report"] == case["report"]
        if set(evidence["expected_configs"].values()) <= qualified:
            try:
                evidence["cases"]["C"] = _agent_case(data)
            except (AssertionError, httpx.HTTPError, ValueError) as error:
                evidence["failures"].append(f"C: {error}")
        evidence.update(dispatches=dispatches, advisor_contexts=calls, catalog_stage_dispatches=stages)
        assert not evidence["failures"], evidence["failures"]
        evidence["reconstructed"] = reconstruct(evidence)
    finally:
        output = Path(os.environ.get("SOLVERSCOUT_P2_ACCEPTANCE_EVIDENCE", tmp_path / "p2.json"))
        output.write_text(json.dumps(evidence, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
