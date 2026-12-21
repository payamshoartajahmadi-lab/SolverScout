"""Explicit, separately bounded local synthetic P7 comparison.

Run this file by name with the frozen plan and the private, synthetic P5
qualification fixture. Only the Catalog tables and their qualification
artifacts are copied. The provider is the existing offline fixture transport.
"""
from hashlib import sha256
import json
import os
from pathlib import Path
import random
import shutil
import sqlite3
from time import monotonic

import pytest

from p_mc_optimizer.agent import adaptive_execution
from p_mc_optimizer.catalog.store import CatalogStore
from test_engine import checked, reply, result_of, setup, start, tool
from test_local_workflow import select_local

ROOT = Path(__file__).resolve().parents[2]
P5 = ROOT / "docs/product/evidence/p5_numerical_acceptance/catalog"
PLAN_SHA256 = "6d4808b672f5c40b36b9521de25fd0043652a7946ee33cdbf10beb127a5f16a4"
CATALOG_TABLES = (
    "implementation_records", "solver_configurations", "qualification_runs", "qualification_checks",
    "qualification_reports", "numeric_policy_qualification_reports", "catalog_snapshots",
)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


@pytest.fixture(scope="module")
def inputs():
    plan_path = Path(os.environ["P7_NUMERIC_PLAN"])
    assert digest(plan_path) == PLAN_SHA256
    plan = json.loads(plan_path.read_bytes())
    assert plan["aggregate_objective_evaluation_ceiling"] == 5400 and plan["jobs"] == 3
    assert plan["real_api_calls_allowed"] == plan["qualification_new_fe"] == plan["profile_new_fe"] == 0
    binding = plan["qualification_source"]
    integrity = P5 / "raw-state-integrity.json"
    assert digest(integrity) == binding["public_manifest_sha256"]
    assert digest(P5 / "P5-04/qualification.json") == binding["public_report_sha256"]
    source = Path(os.environ["P7_CATALOG_SOURCE"]).resolve()
    files = [record for record in json.loads(integrity.read_bytes())["files"]
             if record["path"] == "state.sqlite3" or record["path"].startswith("catalog-artifacts/")]
    assert len(files) == 22
    for record in files:
        path = source / record["path"]
        assert path.stat().st_size == record["bytes"] and digest(path) == record["sha256"]
    assert digest(source / "state.sqlite3") == binding["state_sha256"]
    yield plan, source, files
    for record in files:
        assert digest(source / record["path"]) == record["sha256"], record["path"]


def copy_catalog(source, files, destination, binding):
    source_db = source / "state.sqlite3"
    with sqlite3.connect(source_db.as_uri() + "?mode=ro", uri=True) as original:
        with sqlite3.connect(destination / "state.sqlite3") as target:
            target.execute("PRAGMA foreign_keys=ON")
            for table in CATALOG_TABLES:
                # Identifiers come only from the fixed schema list above.
                assert target.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
                rows = original.execute(f"SELECT * FROM {table}").fetchall()
                columns = original.execute(f"PRAGMA table_info({table})").fetchall()
                assert columns == target.execute(f"PRAGMA table_info({table})").fetchall()
                if rows:
                    marks = ",".join("?" for _ in columns)
                    target.executemany(f"INSERT INTO {table} VALUES({marks})", rows)
    for record in files:
        if record["path"].startswith("catalog-artifacts/"):
            path = destination / record["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source / record["path"], path)
            assert digest(path) == record["sha256"]
    snapshot, _ = CatalogStore(destination / "state.sqlite3").read_execution_catalog()
    assert snapshot.catalog_hash == binding["catalog_hash"]
    assert len(snapshot.cards) == 3
    assert all(card.qualified_report.status == "qualified" for card in snapshot.cards)
    return snapshot.model_dump(mode="json")


def result(body, key):
    response = result_of(body, key)
    assert response["status"] == "succeeded", {"tool": key, "result": response}
    return response["data"]


def export_trace(folder, report):
    facts = report["facts"]
    trace = facts.get("execution_trace")
    if trace:
        by_ref = {row["ref"]: row for kind in ("plans", "outcomes", "rejections") for row in trace.get(kind, [])}
        (folder / "execution_trace.jsonl").write_text(
            "".join(json.dumps(by_ref[item["ref"]], ensure_ascii=False, allow_nan=False) + "\n"
                    for item in trace["sequence"]), encoding="utf-8")
        write(folder / "result_binding.json", facts.get("result_binding"))


@pytest.mark.parametrize("scenario_id", ["direct", "previous", "adaptive"])
def test_p7_local_numeric_acceptance(tmp_path, inputs, scenario_id):
    plan, source, files = inputs
    scenario = next(row for row in plan["scenarios"] if row["id"] == scenario_id)
    folder = Path(os.environ["P7_NUMERIC_EVIDENCE_DIR"]) / scenario_id
    folder.mkdir(parents=True, exist_ok=False)
    write(folder / "scenario.json", scenario)
    state, turns = {}, []
    seed = plan["seed"]

    def run_args(method, config, fe, seconds, stage=None):
        args = {"problem_ref": state["problem_ref"], "solver_id": method, "seed": seed,
                "evaluation_limit": fe, "time_limit_seconds": seconds}
        if config is not None:
            args["config_id"] = config
        if stage:
            args["adaptive_stage"] = stage
        return args

    def verify(run):
        return {"problem_ref": state["problem_ref"], "target_ref": run["run_ref"]}

    def answer(run, verification):
        return reply(content={"kind": "final", "answer_type": "computed_result",
                              "answer_markdown": "جواب این اجرای محلی از رکورد بررسی مستقل انتخاب شد.",
                              "problem_ref": state["problem_ref"], "result_refs": [run["run_ref"]],
                              "verification_refs": [verification["verification_ref"]]})

    def model(body):
        turns.append(1)
        n = len(turns)
        if n == 1:
            return reply(calls=[tool("register", "register_problem", {
                "problem": plan["problem"], "routing_requirement": plan["routing_requirement"]})])
        if n == 2:
            state["problem_ref"] = result(body, "register")["problem_ref"]
            query = "scipy.minimize" if scenario_id == "direct" else "mealpy:"
            return reply(calls=[tool("cards", "list_capabilities", {"problem_ref": state["problem_ref"], "query": query})])
        if scenario_id in {"direct", "previous"}:
            if n == 3:
                items = result(body, "cards")["items"]
                if scenario_id == "direct":
                    card = next(row for row in items if row["id"] == "scipy.minimize.slsqp" and row["available"])
                else:
                    cards = sorted((row for row in items if row.get("config_id") and row["available"]
                                    and row["configuration_status"] == "qualified"),
                                   key=lambda row: (row["id"], row["config_id"]))
                    assert len(cards) == 3
                    card = random.Random(seed).choice(cards)
                state["chosen"] = card
                return reply(calls=[tool("solve", "run_solver", run_args(
                    card["id"], card.get("config_id"), scenario["solve_fe"], scenario["solve_seconds"]))])
            if n == 4:
                state["solve"] = result(body, "solve")
                return reply(calls=[tool("verify", "verify_solution", verify(state["solve"]))])
            assert n == 5
            checked_result = result(body, "verify")
            assert checked_result["verification_status"] == "verified_feasible"
            return answer(state["solve"], checked_result)

        first, second = scenario["comparison_cards"]

        def comparison(card, peer):
            return run_args(card["solver_id"], card["config_id"], scenario["comparison_fe_each"],
                            scenario["comparison_seconds_each"], {"phase": "comparison", "basis": "explicit",
                            "peer_solver_id": peer["solver_id"], "peer_config_id": peer["config_id"]})

        if n == 3:
            available = {(row["id"], row.get("config_id")) for row in result(body, "cards")["items"] if row["available"]}
            assert {(card["solver_id"], card["config_id"]) for card in (first, second)} <= available
            return reply(calls=[tool("pilot1", "run_solver", comparison(first, second))])
        if n == 4:
            state["pilot1"] = result(body, "pilot1")
            return reply(calls=[tool("pilot2", "run_solver", comparison(second, first))])
        if n == 5:
            state["pilot2"] = result(body, "pilot2")
            chosen = min((state["pilot1"], state["pilot2"]),
                         key=lambda run: (run["reported_objective_values"][0], run["solver_id"], run["config_id"]))
            state["chosen"] = chosen
            return reply(calls=[tool("main", "run_solver", run_args(chosen["solver_id"], chosen["config_id"],
                scenario["main_fe"], scenario["main_seconds"], {"phase": "main", "basis": "comparison"}))])
        if n == 6:
            state["main"] = result(body, "main")
            return reply(calls=[tool("verify_main", "verify_solution", verify(state["main"]))])
        if n == 7:
            state["verified_main"] = result(body, "verify_main")
            assert state["verified_main"]["verification_status"] == "verified_feasible"
            candidate, = state["main"]["candidate_refs"]
            return reply(calls=[tool("refine", "run_solver", run_args("scipy.minimize.slsqp", None,
                scenario["refinement_fe"], scenario["refinement_seconds"],
                {"phase": "refinement", "source_candidate_ref": candidate}))])
        if n == 8:
            state["refine"] = result(body, "refine")
            return reply(calls=[tool("verify_refine", "verify_solution", verify(state["refine"]))])
        assert n == 9
        state["verified_refine"] = result(body, "verify_refine")
        assert state["verified_refine"]["verification_status"] == "verified_feasible"
        best = min(("main", "refine"),
                   key=lambda key: state["verified_" + key]["candidates"][0]["objective_values"][0])
        return answer(state[best], state["verified_" + best])

    engine, client = setup(tmp_path / "data", model)
    select_local(client)
    snapshot = copy_catalog(source, files, engine.repo.data_dir, plan["qualification_source"])
    write(folder / "catalog_snapshot.json", snapshot)
    job = start(client, "تابع (x-1.25)**2+3*(y+0.75)**2 را با متغیرهای حقیقی در بازهٔ [-5,5] کمینه کن.",
                search_allowed=False, base_seed=seed, budget_overrides=plan["budget_per_job"],
                **({"execution_policy": "adaptive_v1"} if scenario_id == "adaptive" else {}))
    started = monotonic()
    assert engine.run_one()
    wall_seconds = monotonic() - started
    endpoint = f"/agent/jobs/{job}/report"
    report = checked(client.get(endpoint))
    write(folder / "report.json", report)
    (folder / "report.html").write_bytes(client.get(endpoint + "?format=html").raise_for_status().content)
    export_trace(folder, report)
    usage, facts = report["usage"], report["facts"]
    runs = [row for row in facts["records"] if row["kind"] == "run"]
    steps = facts["steps"]
    selected = facts.get("selected")
    selected_run = (selected or {}).get("run") or {}
    summary = {"scenario": scenario_id, "data_kind": plan["data_kind"], "status": report["status"],
               "termination_reason": report["termination_reason"], "fixture_model_calls": len(turns),
               "live_api_attempts": usage["live_api_attempts"], "known_fe": usage["known_objective_evaluations"],
               "evaluation_coverage": usage["evaluation_coverage"], "compute_seconds": usage["compute_seconds"],
               "active_seconds": usage["active_seconds"], "wall_seconds": wall_seconds, "tools": usage["tool_invocations"],
               "numeric_runs": len(runs), "profile_fe": 0, "new_qualification_fe": 0,
               "verified_objective": selected["check"]["objective_values"][0] if selected else None,
               "selected_run_ref": selected_run.get("ref"),
               "selected_method": selected_run.get("solver_id"),
               "steps": steps, "policy_sha256": adaptive_execution.POLICY_SHA256 if scenario_id == "adaptive" else None}
    write(folder / "result.json", summary)
    assert usage["live_api_attempts"] == 0 and usage["known_objective_evaluations"] <= 1800
    assert usage["evaluation_coverage"] == "complete" and usage["compute_seconds"] <= 90
    assert report["termination_reason"] == "final_answer", summary
    assert selected is not None and selected["check"]["status"] == "verified_feasible"
    assert len(runs) == (4 if scenario_id == "adaptive" else 1)
    if scenario_id == "adaptive":
        trace = facts["execution_trace"]
        assert [row["phase"] for row in trace["plans"]] == ["comparison", "comparison", "main", "verification", "refinement", "verification"]
        assert all(row["settled"] for row in trace["outcomes"])
        binding = facts["result_binding"]
        assert binding["selected"]["candidate_ref"] == selected["candidate"]["ref"]
    assert not engine.run_one()
