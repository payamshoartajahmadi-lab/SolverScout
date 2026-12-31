"""Offline method identity across a reviewed revision, with no model or worker."""
import json
import sqlite3
from unittest.mock import Mock

import pytest

from p_mc_optimizer.agent import method_cards as cards, storage as db

from test_p1_config_identity import DE, PROBLEM


@pytest.fixture
def revised():
    conn = sqlite3.connect(":memory:")
    conn.row_factory = sqlite3.Row
    conn.executescript(db.SCHEMA)
    env = {"fingerprint": db.digest("env")}
    reviewed = {"solver_id": DE, "config_id": "a" * 64}
    first = {"problem": PROBLEM, "revision": 1}
    second = {"problem": dict(PROBLEM, title="نسخهٔ دوم"), "revision": 2, "supersedes_ref": "p1"}
    prior = {"decision": "revise", "tool": "run_solver", "reviewed_method": reviewed.copy(),
             "revision": 1, "problem_ref": "p1", "problem_sha256": db.digest(PROBLEM),
             "catalog_configuration": {"implementation_id": DE, "config_id": reviewed["config_id"]}}
    job = {"job_id": "job", "active_problem_ref": "p2", "runtime_environment": env,
           "review_formulation": True, "review": {"history": [prior]}}
    conn.execute("INSERT INTO agent_jobs VALUES('job','running',?)", (db.dump(job),))
    for ref, record in (("p1", first), ("p2", second)):
        db.add_ref(conn, "job", "problem", record, identity=ref, content_digest=db.digest(record["problem"]))
    problem = db.get_ref(conn, "job", "p2", {"problem"})
    eligible = [{"solver_id": DE, "config_id": "b" * 64, "is_default": True}, reviewed]
    executor = Mock()
    executor.route_snapshot.return_value = ({}, {"eligible": eligible}, {}, env)
    try:
        yield conn, job, problem, executor
    finally:
        conn.close()


def _register(conn, card, status="succeeded"):
    result = {"data": {"problem_ref": "p2", "revision": 2, "reviewed_method_card": card}}
    conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 (db.new_id(), "job", "message", db.new_id(), "register_problem", "{}", status,
                  0, None, db.dump(result), "now"))


def test_only_successfully_delivered_current_card_resolves_and_remains_eligible(revised):
    conn, job, problem, executor = revised
    first = db.get_ref(conn, "job", "p1", {"problem"})
    _, route, _, env = executor.route_snapshot.return_value
    old = cards.card_refs(job, first, route["eligible"], env)[DE, "a" * 64]
    card = cards.revised_card(*revised)
    assert card["id"] == DE and card["config_id"] == "a" * 64 and card["card_ref"] != old
    assert card["problem_ref"] == "p2" and card["revision"] == 2

    def resolve(token):
        raw = db.dump({"problem_ref": "p2", "card_ref": token})
        return json.loads(cards.resolve_arguments(conn, job, raw, executor))

    def rejected(token):
        with pytest.raises(db.RefError) as caught:
            resolve(token)
        assert caught.value.code == "INVALID_CARD_REFERENCE"

    _register(conn, card, "rejected")
    _register(conn, dict(card, problem_ref="p1"))
    assert cards.current_reviewed_card(*revised) is None
    rejected(card["card_ref"])
    _register(conn, card)
    assert cards.current_reviewed_card(*revised) == card
    assert resolve(card["card_ref"]) == {"problem_ref": "p2", "solver_id": DE, "config_id": "a" * 64}
    rejected(old)

    # Only a different, default configuration survives revocation of the reviewed pair.
    route["eligible"].pop()
    assert cards.current_reviewed_card(*revised) is None
    rejected(card["card_ref"])


def test_implicit_selection_uses_the_bound_configuration_not_the_current_default(revised):
    _, job, _, _ = revised
    prior = job["review"]["history"][-1]
    prior["reviewed_method"]["config_id"] = None
    assert cards.revised_card(*revised)["config_id"] == prior["catalog_configuration"]["config_id"]


@pytest.mark.parametrize("change", [
    "no_review", "old_job", "other_method", "wrong_config", "predecessor", "wrong_hash",
    "tampered_problem", "not_active", "approved", "runtime", "ambiguous", "discovery_error",
])
def test_no_reissue_without_an_exact_reviewed_pair_and_valid_successor(revised, change):
    _, job, problem, executor = revised
    prior = job["review"]["history"][-1]
    if change == "no_review":
        job["review_formulation"] = False
    elif change == "old_job":
        prior.pop("reviewed_method")
    elif change == "other_method":
        prior["reviewed_method"]["solver_id"] = "scipy.minimize.slsqp"
    elif change == "wrong_config":
        prior["reviewed_method"]["config_id"] = "b" * 64
    elif change == "predecessor":
        problem["supersedes_ref"] = "older"
    elif change == "wrong_hash":
        prior["problem_sha256"] = "0" * 64
    elif change == "tampered_problem":
        problem["problem"]["title"] = "تغییر پس از ثبت"
    elif change == "not_active":
        job["active_problem_ref"] = "p3"
    elif change == "approved":
        prior["decision"] = "approve"
    elif change == "runtime":
        job["runtime_environment"] = {"fingerprint": db.digest("new")}
    elif change == "ambiguous":
        rows = executor.route_snapshot.return_value[1]["eligible"]
        rows.append(rows[1].copy())
    elif change == "discovery_error":
        executor.route_snapshot.side_effect = db.RefError("CATALOG_CONFIGURATION_CHANGED", "تغییر کاتالوگ")
    assert cards.revised_card(*revised) is None
