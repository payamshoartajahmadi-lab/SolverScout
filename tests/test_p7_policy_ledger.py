"""Synthetic P7 budget controls; no provider, worker, profile or FE calls."""
import json
from pathlib import Path
import os
import sqlite3

import pytest

from p_mc_optimizer.agent import adaptive_execution as ae, storage as db
from p_mc_optimizer.agent.contracts import Budget


def emit(name, payload):
    if folder := os.environ.get("P7_EVIDENCE_DIR"):
        destination = Path(folder)
        destination.mkdir(parents=True, exist_ok=True)
        (destination / name).write_text(json.dumps(payload, indent=2, allow_nan=False) + "\n")


def test_p7_02_reference_ledger_exact():
    initial = ae.free_evaluations(6000, 8 + 492 + 500 + 500, 3000, 2)
    settled = ae.free_evaluations(6000, 1500 + 2700, 0, 2)
    assert initial == 1498 and settled == 1798
    assert ae.free_evaluations(6000, 4200, 1799, 2) == -1
    unknown = ae.free_evaluations(6000, 1500 + 250, 0, 2, 2750)
    assert unknown == initial  # observed 250 plus remaining uncertain FE counted once
    emit("ledger-arithmetic.json", {"data_kind": "synthetic", "initial_available": initial, "settled_available": settled,
                                    "rejected_reservation": 1799, "over_budget_by": 1,
                                    "unknown_residual_available": unknown})


def test_p7_05_progress_boundary_and_direction():
    controls = {"boundary": ae.progress([100, 99], sense="minimize", expected_count=2, threshold=.01),
                "below": ae.progress([100, 99.1], sense="minimize", expected_count=2, threshold=.01),
                "above": ae.progress([100, 98.9], sense="minimize", expected_count=2, threshold=.01),
                "incomplete": ae.progress([100], sense="minimize", expected_count=2, threshold=.01),
                "nonfinite": ae.progress([100, float("nan")], sense="minimize", expected_count=2, threshold=.01),
                "max_boundary": ae.progress([100, 101], sense="maximize", expected_count=2, threshold=.01),
                "max_below": ae.progress([100, 100.9], sense="maximize", expected_count=2, threshold=.01),
                "invalid_history": ae.progress([100, 101], sense="minimize", expected_count=2, threshold=.01)}
    assert controls["boundary"]["relative_improvement"] == "0.01"
    assert controls["boundary"]["switch_considerable"] is False
    assert controls["below"]["switch_considerable"] is True
    assert controls["above"]["switch_considerable"] is False
    assert controls["max_boundary"] == controls["boundary"]
    assert controls["max_below"] == controls["below"]
    for key in ("invalid_history", "incomplete", "nonfinite"):
        assert controls[key]["status"] == "NOT_EVALUABLE" and not controls[key]["switch_considerable"]
    assert ae.POLICY["progress"]["enabled"] is False
    emit("progress-controls.json", {"data_kind": "synthetic", "operational_enabled": False, "controls": controls})


@pytest.fixture
def state(tmp_path):
    conn = sqlite3.connect(tmp_path / "ledger.sqlite3")
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    job = {"job_id": "job", "status": "running", "execution_policy": "adaptive_v1", "active_seconds": 10.0,
           "budget": Budget(objective_evaluations=6000, model_calls=10, tool_invocations=20).model_dump(),
           "base_seed": 1405, "cancel_requested": False}
    conn.execute("INSERT INTO agent_jobs VALUES(?,?,?)", (job["job_id"], job["status"], db.dump(job)))
    yield conn, job
    conn.close()


def invocation(conn, identity, *, status="reserved", result=None, reserve=30, tool="run_solver"):
    conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 (identity, "job", "msg-" + identity, identity, tool, db.dump({"raw": "{}"}), status, reserve, 0,
                  db.dump(result) if result is not None else None, "now"))
    return conn.execute("SELECT * FROM agent_invocations WHERE id=?", (identity,)).fetchone()


def result(identity, count, *, status="succeeded", time=3.0, accounting="metered", tool="run_solver"):
    return {"invocation_id": identity, "tool": tool, "status": status, "data": None, "error": None,
            "usage": {"objective_evaluations": count, "evaluation_accounting": accounting, "compute_seconds": time}}


def make_plan(conn, job, row, quota):
    return ae._store_plan(conn, job, row, {"schema_version": "execution_plan.v1", "invocation_id": row["id"],
           "job_id": "job", "quota": quota, "seconds": row["reserved"], "phase": "direct", "problem_ref": "p"})


def test_p7_02_actual_invocation_ledger_does_not_double_charge(state):
    conn, job = state
    for name, count, tool in [("profile", 500, "profile_problem"), ("pilot1", 500, "run_solver"), ("pilot2", 500, "run_solver")]:
        invocation(conn, name, status="succeeded", reserve=0, result=result(name, count, tool=tool), tool=tool)
    row = invocation(conn, "main")
    plan = make_plan(conn, job, row, 3000)
    book = ae.ledger(conn, job)
    assert book["known_fe"] == 1500 and book["reserved_fe"] == 3000
    assert book["coverage"] == "partial" and book["total_fe"] is None
    assert ae.free_evaluations(6000, book["known_fe"], book["reserved_fe"], 2, book["unknown_fe_charged"]) == 1498
    assert book["profile_breakdown"] == {"preflight_known_fe": 8, "profile_sample_known_fe": 492}
    conn.execute("UPDATE agent_invocations SET status='succeeded', result=?,reserved=0 WHERE id='main'", (db.dump(result("main",2700)),))
    outcome = ae.settle(conn, job, "main")
    assert ae.settle(conn, job, "main") == outcome
    book2 = ae.ledger(conn, job)
    assert book2["known_fe"] == book2["total_fe"] == 4200 and book2["reserved_fe"] == 0
    assert ae.free_evaluations(6000, book2["known_fe"], book2["reserved_fe"], 2) == 1798
    emit("invocation-ledger.json", {"data_kind": "synthetic", "plan": plan, "inflight": book,
                                     "settled": book2, "outcome": db.get_ref(conn, "job", outcome, {"execution_outcome"})})


def test_p7_03_duplicate_and_ambiguous_reservation_fail_closed(state):
    conn, job = state
    row = invocation(conn, "first")
    make_plan(conn, job, row, 3000)
    book = ae.ledger(conn, job)
    with pytest.raises(db.RefError) as fault:
        ae._budget_guard(book, fe=1, seconds=1, verify_fe=1, verify_seconds=10, tools=1, models=2)
    assert fault.value.code == "P7_RESERVATION_CONFLICT"
    # The first owner is unknown with 250 evaluations known. The remaining
    # 2750 FE and 27 seconds are charged as uncertain, never as free capacity.
    partial = result("first", 250, status="outcome_unknown", accounting="partial")
    partial["usage"]["elapsed_seconds"] = 5.0
    job["active_seconds"] = 5.0
    conn.execute("UPDATE agent_invocations SET status='outcome_unknown', result=? WHERE id='first'", (db.dump(partial),))
    unknown_ref = ae.settle(conn, job, "first")
    unknown_book = ae.ledger(conn, job)
    assert unknown_book["known_fe"] == 250 and unknown_book["unknown_fe_charged"] == 2750
    assert unknown_book["reserved_fe"] == 0 and unknown_book["reserved_seconds"] == 27
    assert unknown_book["reserved_active_seconds"] == 25
    assert unknown_book["free_active_seconds"] == job["budget"]["active_seconds"] - 30
    assert not db.get_ref(conn, "job", unknown_ref, {"execution_outcome"})["settled"]
    assert ae.settle(conn, job, "first") == unknown_ref
    with pytest.raises(db.RefError) as fault:
        ae._budget_guard(unknown_book, fe=1, seconds=1, verify_fe=1, verify_seconds=10, tools=1, models=2)
    assert fault.value.code == "P7_RESERVATION_CONFLICT"
    emit("uncertain-reservation.json", {"data_kind": "synthetic", "unknown_book": unknown_book,
                                        "outcomes": db.refs(conn, "job", "execution_outcome")})


def test_p7_09_independent_limits_and_final_model_time(state):
    conn, job = state
    book = ae.ledger(conn, job)
    ae._budget_guard(book, fe=3000, seconds=30, verify_fe=1, verify_seconds=10, tools=1, models=2)
    for change in ({"free_fe": 3000}, {"free_compute_seconds": 39}, {"free_active_seconds": 219},
                   {"tools_remaining": 0}, {"models_remaining": 1}):
        with pytest.raises(db.RefError) as error:
            ae._budget_guard(book | change, fe=3000, seconds=30, verify_fe=1, verify_seconds=10, tools=1, models=2)
        assert error.value.code == "P7_BUDGET_EXHAUSTED"


def test_p7_03_two_atomic_claimants_same_invocation(state):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    conn, job = state
    invocation(conn, "shared")
    conn.commit()
    location = conn.execute("PRAGMA database_list").fetchone()[2]
    ready = Barrier(2)

    def claim():
        claimant = sqlite3.connect(location, timeout=5, isolation_level=None)
        claimant.row_factory = sqlite3.Row
        try:
            ready.wait(timeout=5)
            claimant.execute("BEGIN IMMEDIATE")
            plan = ae.admit(claimant, job, {"tool": "run_solver", "id": "shared", "message_id": "msg-shared",
                           "timeout": 30, "ordinal": 0}, {}, None, None, {"objective_evaluations": 500})
            claimant.commit()
            return {"status": "CLAIMED", "plan_ref": plan["ref"]}
        except db.RefError as error:
            claimant.rollback()
            return {"status": "REJECTED", "reason": error.code}
        finally:
            claimant.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(claim) for _ in range(2)]
        claims = [future.result(timeout=10) for future in futures]
    assert sorted(row["status"] for row in claims) == ["CLAIMED", "REJECTED"]
    assert next(row for row in claims if row["status"] == "REJECTED")["reason"] == "P7_RESERVATION_CONFLICT"
    plans = db.refs(conn, "job", "execution_plan")
    assert len(plans) == 1 and ae._plan_of(conn, "job", ae._row(conn, "job", "shared"))["ref"] == plans[0]["ref"]
    emit("atomic-claimants.json", {"data_kind": "synthetic", "claims": claims, "plan": plans[0],
                                   "worker_invocations": 0})
