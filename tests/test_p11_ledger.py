"""P11-05 uses the real P7 ledger and synthetic SQLite records. No work is dispatched."""
from concurrent.futures import ThreadPoolExecutor
import sqlite3
from threading import Barrier

import pytest

from p_mc_optimizer.agent import adaptive_execution as ae, storage as db
from test_p7_policy_ledger import invocation, make_plan, result, state


def test_p11_05_settlement_preserves_verification_and_final_reserves(state):
    conn, job = state
    for name, tool in (("profile", "profile_problem"), ("first", "run_solver"), ("second", "run_solver")):
        invocation(conn, name, status="succeeded", reserve=0, tool=tool, result=result(name, 500, tool=tool))
    make_plan(conn, job, invocation(conn, "main"), 3000)
    before = ae.ledger(conn, job)
    assert before["profile_breakdown"] == {"preflight_known_fe": 8, "profile_sample_known_fe": 492}
    assert before["known_fe"] == 1500 and before["reserved_fe"] == 3000
    assert before["free_fe"] - 2 == 1498 and before["unresolved"] == ["main"]
    args = dict(seconds=30, verify_fe=2, verify_seconds=10, tools=2, models=2)
    with pytest.raises(db.RefError) as error:
        ae._budget_guard(before, fe=1, **args)
    assert error.value.code == "P7_RESERVATION_CONFLICT"

    conn.execute("UPDATE agent_invocations SET status='succeeded', reserved=0, result=? WHERE id='main'",
                 (db.dump(result("main", 2700)),))
    settled = ae.settle(conn, job, "main")
    assert settled and ae.settle(conn, job, "main") == settled
    book = ae.ledger(conn, job)
    assert book["known_fe"] == book["total_fe"] == 4200 and book["reserved_fe"] == 0
    assert book["free_fe"] - 2 == 1798
    ae._budget_guard(book, fe=1798, **args)
    # The second protected slot covers the last answer after the verification request.
    for fe, limits in ((1799, {}), (1798, {"tools_remaining": 1}), (1798, {"models_remaining": 1}),
                       (1798, {"free_compute_seconds": 39}),
                       (1798, {"free_active_seconds": 39 + 2 * book["model_timeout_seconds"]})):
        with pytest.raises(db.RefError) as error:
            ae._budget_guard(book | limits, fe=fe, **args)
        assert error.value.code == "P7_BUDGET_EXHAUSTED"
    assert book == ae.ledger(conn, job)


def test_p11_05_two_different_invocations_cannot_own_the_same_remaining_budget(state):
    conn, job = state
    conn.commit()
    location = conn.execute("PRAGMA database_list").fetchone()[2]
    barrier = Barrier(2)

    def compete(name):
        owner = sqlite3.connect(location, timeout=5, isolation_level=None)
        owner.row_factory = sqlite3.Row
        try:
            barrier.wait(timeout=5)
            owner.execute("BEGIN IMMEDIATE")
            invocation(owner, name)
            plan = ae.admit(owner, job, {"id": name, "message_id": "msg-" + name, "tool": "run_solver",
                            "timeout": 30, "ordinal": 0}, {}, None, None, {"objective_evaluations": 6000})
            owner.commit()
            return plan["ref"]
        except db.RefError as error:
            owner.rollback()
            assert error.code == "P7_RESERVATION_CONFLICT"
            return None
        finally:
            owner.close()

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(compete, ("one", "two")))
    assert claims.count(None) == 1
    plan, = db.refs(conn, "job", "execution_plan")
    assert plan["ref"] in claims
    book = ae.ledger(conn, job)
    assert book["unresolved"] == [plan["invocation_id"]]
    assert book["reserved_fe"] == 6000 and book["free_fe"] == book["known_fe"] == 0
    assert not db.refs(conn, "job", "run")
