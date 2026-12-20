"""Explicit, bounded P5-04 numerical acceptance with a fixture model gateway."""
import json
import os
import random
from pathlib import Path

import pytest
from p_mc_optimizer.catalog.adapter import resolve_configuration
from p_mc_optimizer.catalog.qualification import QUALIFICATION_FE_PER_CONFIG
from p_mc_optimizer.catalog.store import CatalogStore
from test_engine import checked, reply, result_of, setup, start, tool
from test_local_workflow import select_local

SEED = 1405
QUALIFICATION_FE = 9000
MAX_JOB_FE = 5502
METHODS = (
    "mealpy:evolutionary_based.DE:OriginalDE",
    "mealpy:swarm_based.PSO:OriginalPSO",
    "mealpy:swarm_based.ABC:OriginalABC",
)
PROBLEM = {"title": "جست‌وجوی سراسری تقریبی", "variables": [
    {"name": name, "type": "real", "lower": -1, "upper": 1} for name in ("x", "y")],
    "objectives": [{"name": "f", "sense": "minimize", "expression": "x*y"}]}


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def test_p5_04_qualified_catalog_approximate_global(tmp_path):
    target = Path(os.environ["P5_EVIDENCE_DIR"]) / "P5-04"
    target.mkdir(parents=True, exist_ok=False)
    write(target / "plan.json", {"seed": SEED, "problem": PROBLEM, "qualification_max_fe": QUALIFICATION_FE,
          "qualification_max_seconds": 120, "job_max_fe": MAX_JOB_FE, "solve_max_seconds": 30,
          "selection_rule": "Random(1405) chooses among returned qualified exact cards in sorted order; no quality oracle in context",
          "model": "offline_fixture", "actual_api_calls": 0})
    chosen, turns = {}, []

    def model(body):
        turns.append(1)
        n = len(turns)
        if n == 1:
            return reply(calls=[tool("register", "register_problem", {"problem": PROBLEM,
                                                                      "routing_requirement": "global_approximate"})])
        if n == 2:
            registered = result_of(body, "register")["data"]
            return reply(calls=[tool("routes", "list_capabilities", {"problem_ref": registered["problem_ref"], "query": "mealpy:"})])
        if n == 3:
            registered = result_of(body, "register")["data"]
            options = result_of(body, "routes")["data"]["items"]
            eligible = sorted((card for card in options if card["available"] and card.get("config_id")
                               and card["configuration_status"] == "qualified"), key=lambda card: (card["id"], card["config_id"]))
            assert eligible, options
            selected = random.Random(SEED).choice(eligible)
            chosen.update(selected)
            return reply(calls=[tool("solve", "run_solver", {"problem_ref": registered["problem_ref"],
                      "solver_id": selected["id"], "config_id": selected["config_id"], "seed": SEED,
                      "evaluation_limit": MAX_JOB_FE - 1, "time_limit_seconds": 30})])
        solved = result_of(body, "solve")
        assert solved["status"] == "succeeded", solved
        run = solved["data"]
        if n == 4:
            return reply(calls=[tool("verify", "verify_solution", {"problem_ref": run["problem_ref"], "target_ref": run["run_ref"]})])
        verified = result_of(body, "verify")
        assert verified["data"]["verification_status"] == "verified_feasible", verified
        return reply(content={"kind": "final", "answer_type": "computed_result", "answer_markdown": "جست‌وجوی تقریبی با پیکربندی مجاز انجام شد و جواب بازحساب شد.",
                              "problem_ref": run["problem_ref"], "result_refs": [run["run_ref"]],
                              "verification_refs": [verified["data"]["verification_ref"]]})

    engine, client = setup(tmp_path / "data", model)
    select_local(client)
    store = CatalogStore(engine.repo.data_dir / "state.sqlite3")
    store.discover()
    configs = [resolve_configuration(method) for method in METHODS]
    assert len(configs) * QUALIFICATION_FE_PER_CONFIG == QUALIFICATION_FE
    identity, _ = store.reserve_batch([config.config_id for config in configs], max_seconds=120,
                                     idempotency_key="p5-04-qualification")
    store.run_batch(identity)
    qualification = store.batch(identity)
    write(target / "qualification.json", qualification)
    assert qualification["status"] == "completed" and qualification["started_evaluations"] <= QUALIFICATION_FE
    assert qualification["charged_unknown"] == 0
    assert any(row["status"] == "qualified" for row in qualification["reports"])
    job = start(client, "تابع x*y را روی مربع [-1,1] با جست‌وجوی سراسری تقریبی کمینه کن. جست‌وجو نکن.",
                search_allowed=False, base_seed=SEED, budget_overrides={"model_calls": 8, "compute_seconds": 60,
                    "per_tool_seconds": 30, "objective_evaluations": MAX_JOB_FE})
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    write(target / "report.json", report)
    (target / "report.html").write_bytes(client.get(f"/agent/jobs/{job}/report?format=html").raise_for_status().content)
    route = report["facts"]["routing_decision"]
    write(target / "routing_decision.json", route)
    assert report["termination_reason"] == "final_answer", report
    selected = report["facts"]["selected"]
    value = selected["check"]["objective_values"][0]
    vals = selected["candidate"]["values"]
    assert -1 <= vals["x"] <= 1 and -1 <= vals["y"] <= 1
    assert value == pytest.approx(vals["x"] * vals["y"], abs=1e-8)
    assert value >= -1 - 1e-8
    run, = [row for row in report["facts"]["records"] if row["kind"] == "run"]
    assert run["solver_id"] == run["implementation_id"] == chosen["id"]
    assert run["config_id"] == chosen["config_id"] and run["catalog_hash"] == chosen["catalog_hash"]
    assert run["optimality_status"] == "not_proven"
    assert 0 < report["usage"]["known_objective_evaluations"] <= MAX_JOB_FE
    assert report["usage"]["live_api_attempts"] == 0
    assert report["usage"]["evaluation_coverage"] == "complete"
    write(target / "result.json", {"status": "PASS", "objective": value, "reference": -1, "gap": value + 1,
                                  "chosen_solver_id": chosen["id"], "chosen_config_id": chosen["config_id"],
                                  "qualification_fe": qualification["started_evaluations"], "job_fe": report["usage"]["known_objective_evaluations"],
                                  "model_calls": len(turns), "real_api_calls": 0})
