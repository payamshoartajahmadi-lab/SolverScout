"""P9 product adapter. Only called by the approved runner or with mock numerical workers.

Uses the P7 fixture provider, never the user's profile. No analysis inputs, other
job reports, function labels, job IDs from the plan or oracle enter the policy.
"""
from __future__ import annotations

from pathlib import Path
import sqlite3

from p_mc_optimizer.agent import adaptive_execution, storage
from p_mc_optimizer.catalog.configuration import digest
from p_mc_optimizer.catalog.configuration_exclusions import catalog_exclusion
from p_mc_optimizer.catalog.store import CatalogStore

from p7_numeric_acceptance import CATALOG_TABLES, export_trace, result, write
from test_engine import checked, reply, setup, start, tool
from test_local_workflow import select_local


def _install_catalog(source, destination, cards):
    """Use only the P7 allowlist. Execution needs report and check rows, not raw history files."""
    db = (source / "state.sqlite3").resolve()
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as original:
        original.execute("BEGIN")
        with sqlite3.connect(destination / "state.sqlite3") as target:
            target.execute("PRAGMA foreign_keys=ON")
            for table in CATALOG_TABLES:
                columns = original.execute(f"PRAGMA table_info({table})").fetchall()
                if (not columns or columns != target.execute(f"PRAGMA table_info({table})").fetchall()
                        or target.execute(f"SELECT count(*) FROM {table}").fetchone()[0]):
                    raise ValueError("CATALOG_SCHEMA_OR_DESTINATION_MISMATCH")
                marks = ",".join("?" for _ in columns)
                target.executemany(f"INSERT INTO {table} VALUES({marks})", original.execute(f"SELECT * FROM {table}"))

    inventory = CatalogStore(destination / "state.sqlite3").list_configurations(limit=None)
    rows = {r["config_id"]: r for r in inventory["items"]}
    for card in cards.values():
        row = rows.get(card["config_id"])
        if (not row or inventory["catalog_hash"] != card["catalog_hash"]
                or row["implementation_id"] != card["solver_id"] or catalog_exclusion(row)
                or digest(row["qualification"]) != card["qualification_sha256"]
                or not row["pilot_500_compatible"]):
            raise ValueError("CATALOG_AUTHORIZATION_CHANGED")


def _script(problem, seed, route, cards, winner):
    """A fixed sequence of tool requests. The Agent's admission logic decides feasibility."""
    record = yield tool("register", "register_problem", {"problem": problem, "routing_requirement": "auto"})
    common = {"problem_ref": record["problem_ref"]}
    profile = None
    if route == "A":
        profile = yield tool("profile", "profile_problem", common)
        if (profile["implementation_id"] != cards["DE"]["solver_id"]
                or profile["effective_config_id"] != cards["DE"]["config_id"]):
            raise ValueError("P2_CONFIG_OUTSIDE_FROZEN_PLAN")

    choices = ("DE", "ABC") if route == "A" else (route[2:],)
    for name in choices:
        card = cards[name]
        discovery = yield tool("cards_" + name, "list_capabilities", dict(common, query=card["solver_id"]))
        if not any(row["id"] == card["solver_id"] and row.get("config_id") == card["config_id"]
                   and row["available"] for row in discovery["items"]):
            raise ValueError("FROZEN_PAIR_UNAVAILABLE")

    def solve(name, limit, seconds, stage=None):
        card = cards[name]
        args = dict(common, solver_id=card["solver_id"], config_id=card["config_id"],
                    evaluation_limit=limit, time_limit_seconds=seconds, seed=seed)
        if stage:
            args["adaptive_stage"] = stage
        if name == "DE" and profile is not None:
            args["profile_ref"] = profile["profile_ref"]
        return args

    if route == "A":
        for name, peer in (("DE", "ABC"), ("ABC", "DE")):
            stage = {"phase": "comparison", "basis": "explicit", "peer_solver_id": cards[peer]["solver_id"],
                     "peer_config_id": cards[peer]["config_id"]}
            yield tool("pilot_" + name, "run_solver", solve(name, 500, 10, stage))
        # P7 checks settlement, quotas, seeds, histories and the tie-break order.
        selected = winner()
        if not selected:
            raise ValueError("P7_COMPARISON_INCOMPLETE")
        name, = [name for name in choices if selected == {k: cards[name][k] for k in ("solver_id", "config_id")}]
        args = solve(name, 4499, 30, {"phase": "main", "basis": "comparison"})
    else:
        args = solve(choices[0], 5999, 30)
    run = yield tool("main", "run_solver", args)
    verification = yield tool("verify", "verify_solution", dict(common, target_ref=run["run_ref"]))
    if verification["verification_status"] != "verified_feasible":
        raise ValueError("VERIFICATION_NOT_FEASIBLE")
    return dict(common, kind="final", answer_type="computed_result",
                answer_markdown="جواب ثبت‌شدهٔ همین اجرا به‌طور مستقل از نظر شدنی بودن بررسی شد.",
                result_refs=[run["run_ref"]], verification_refs=[verification["verification_ref"]])


def run_job(folder: Path, source: Path, problem: dict, seed: int, route: str, cards: dict, budget: dict) -> dict:
    if not __debug__ or route not in ("A", "F-DE", "F-ABC"):
        raise ValueError("P9_INVALID_INVOCATION")
    folder.mkdir(parents=True, exist_ok=True)
    if any((folder / name).exists() for name in ("data", "report.json", "report.html", "adapter-error.json")):
        raise ValueError("P9_OUTPUT_ALREADY_EXISTS")
    state = {}

    def winner():
        with engine.repo.connect() as conn:
            record = storage.get_job(conn, job)
            return adaptive_execution.model_summary(conn, record)["comparison_winner"]

    script = _script(problem, seed, route, cards, winner)

    def model(body):
        try:
            request = script.send(result(body, state["pending"]) if state else None)
        except StopIteration as done:
            return reply(content=done.value)
        except Exception as error:
            # The provider wraps fixture exceptions as provider_error. Preserve a safe
            # cause against this attempt without serialising the transcript or credentials.
            code = str(error) if isinstance(error, ValueError) and str(error) in {
                "P2_CONFIG_OUTSIDE_FROZEN_PLAN", "P7_COMPARISON_INCOMPLETE",
                "FROZEN_PAIR_UNAVAILABLE", "VERIFICATION_NOT_FEASIBLE",
            } else "P9_TOOL_RESULT_INVALID"
            write(folder / "adapter-error.json", {"stage": state.get("pending"), "code": code})
            raise
        state["pending"] = request["id"]
        return reply(calls=[request])

    engine, client = setup(folder / "data", model)
    try:
        select_local(client)
        _install_catalog(source, engine.repo.data_dir, cards)
        adaptive = {"execution_policy": "adaptive_v1", "configuration_policy": "ela_de_v1"} if route == "A" else {}
        job = start(client, "تابع تعریف‌شده را در کران‌های داده‌شده کمینه و جواب را بررسی کن.",
                    search_allowed=False, web_allowed=False, base_seed=seed, budget_overrides=budget, **adaptive)
        if not engine.run_one():
            raise RuntimeError("P9_JOB_NOT_DISPATCHED")
        endpoint = f"/agent/jobs/{job}/report"
        report = checked(client.get(endpoint))
        write(folder / "report.json", report)
        (folder / "report.html").write_bytes(client.get(endpoint + "?format=html").raise_for_status().content)
        export_trace(folder, report)
        return report
    finally:
        client.close()
