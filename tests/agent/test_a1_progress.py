"""A1 regression cases for the synthetic, read-only P11 replay boundary."""
import json

import pytest

from p_mc_optimizer.agent import progress_replay as pr, storage as db
from p_mc_optimizer.agent.assistant import _selection_evidence
from p_mc_optimizer.agent.report_sections import render_adaptive_execution
from scripts import p11_replay as scenario


def _observation(conn):
    conn.execute("PRAGMA query_only=ON")
    facts = pr.replay(conn, scenario.JOB, scenario.policy())
    return facts["execution_trace"]["progress_observation"]


def _stopped(row):
    assert row["action"] == "stop" and row["worker_dispatches"] == 0 and not row["applied"]
    assert row["target"] is row["seed"] is row["input_binding"] is None


@pytest.mark.parametrize("pilot", ["pilot-0", "pilot-1"])
@pytest.mark.parametrize("field", ["base_config_id", "effective_config_id", "implementation_id", "runtime_fingerprint"])
def test_pilot_record_and_tool_agree_but_do_not_match_reservation(monkeypatch, pilot, field):
    add = db.add_ref

    def before_digest(conn, job, kind, payload, **kw):
        if kind == "run" and payload["invocation_id"] == pilot:
            payload[field] = db.digest(["another", field])
        return add(conn, job, kind, payload, **kw)

    monkeypatch.setattr(db, "add_ref", before_digest)
    with scenario.fixture(pilots=True) as conn:
        _stopped(_observation(conn))


@pytest.mark.parametrize("end", [99.0, 99.1])
def test_conflicting_pilot_score_never_reaches_winner_selection(monkeypatch, end):
    settle = scenario._settle

    def conflicting(conn, job, call, data, fe):
        if call["id"] == "pilot-1":
            data = dict(data, reported_objective_values=[98.0])
        settle(conn, job, call, data, fe)

    monkeypatch.setattr(scenario, "_settle", conflicting)
    with scenario.fixture(pilots=True, end=end) as conn:
        def forbidden(*args):
            pytest.fail("A conflicting tool score reached comparison during replay")

        monkeypatch.setattr(pr.ae, "_comparison_winner", forbidden)
        _stopped(_observation(conn))


def test_even_continuation_requires_consistent_pilot_versions(monkeypatch):
    make_card = scenario._card
    monkeypatch.setattr(scenario, "_card", lambda name: make_card(name) | (
        {"version": "0.0.1"} if name == scenario.ABC else {}))
    with scenario.fixture(pilots=True, end=99.0) as conn:
        _stopped(_observation(conn))


@pytest.mark.parametrize("end,action", [(99.0, "continue"), (99.1, "switch")])
def test_consistent_pilot_controls(end, action):
    with scenario.fixture(pilots=True, end=end) as conn:
        assert _observation(conn)["action"] == action


@pytest.mark.parametrize("kind", ["candidate", "verification"])
@pytest.mark.parametrize("damage", ["digest", "missing", "foreign"])
@pytest.mark.parametrize("end", [99.0, 99.1])
def test_broken_main_verification_blocks_all_progress(end, damage, kind):
    with scenario.fixture(end=end) as conn:
        sql = {"digest": "UPDATE agent_refs SET digest='damaged'",
               "missing": "DELETE FROM agent_refs",
               "foreign": "UPDATE agent_refs SET job='other'"}[damage]
        assert conn.execute(sql + " WHERE kind=?", (kind,)).rowcount == 1
        facts = pr.replay(conn, scenario.JOB, scenario.policy())
        assert not facts["result_binding"]["verified"]
        row = facts["execution_trace"]["progress_observation"]
        _stopped(row)
        assert row["reason_code"] == "P11_MAIN_VERIFICATION_MISMATCH"
        assert pr.saved_observation(facts)["action"] == "stop"


def test_verification_of_pilot_cannot_stand_in_for_main(monkeypatch):
    check = scenario._check

    def wrong_run(conn, job, problem, candidate):
        pilot = db.refs(conn, scenario.JOB, "candidate")[0]
        assert pilot["run_ref"] != candidate["run_ref"]
        check(conn, job, problem, pilot)

    monkeypatch.setattr(scenario, "_check", wrong_run)
    with scenario.fixture(pilots=True) as conn:
        facts = pr.replay(conn, scenario.JOB, scenario.policy())
        assert facts["result_binding"]["selected"]["phase"] == "comparison"
        _stopped(facts["execution_trace"]["progress_observation"])


def test_no_verification_attempt_is_distinct_from_a_broken_link():
    with scenario.fixture(verified=False) as conn:
        assert _observation(conn)["action"] == "switch"
    with scenario.fixture(verified=False, alternative=scenario.SLSQP) as conn:
        row = _observation(conn)
        _stopped(row)
        assert row["reason_code"] == "P7_REFINEMENT_SOURCE_INVALID"


@pytest.mark.parametrize("change", ["status", "cancel_requested", "previous_switches", "next_seed"])
def test_displaced_decision_cannot_cross_a_snapshot_boundary(change):
    original = scenario.read_case(scenario.policy())
    with scenario.fixture() as conn:
        job = db.get_job(conn, scenario.JOB)
        if change == "status":
            job["status"] = "interrupted"
        elif change == "cancel_requested":
            job[change] = True
        else:
            job["progress_fixture"][change] += 1
        db.update_job(conn, job)
        conn.execute("PRAGMA query_only=ON")
        facts = pr.replay(conn, scenario.JOB, scenario.policy())
        assert facts == pr.replay(conn, scenario.JOB, scenario.policy())
    trace = facts["execution_trace"]
    if change != "next_seed":
        _stopped(trace["progress_observation"])
    else:
        assert trace["progress_observation"]["seed"] == 1407
    assert pr.saved_observation(facts) is not None
    trace["progress_observation"] = original["execution_trace"]["progress_observation"]
    assert pr.saved_observation(facts) is None
    assert "progress_replay" not in _selection_evidence(facts, scenario.JOB)
    html = render_adaptive_execution(facts)
    assert "P11_SLOW_DISTINCT_METHOD" not in html and "پیوند تصمیم فرضی با سوابق معتبر نیست" in html


def test_historical_v1_results_visible_without_an_unbound_decision():
    facts = json.loads((scenario.FROZEN / "replay" / "sample.json").read_text(encoding="utf-8"))["facts"]
    original = db.dump(facts)
    assert facts["execution_trace"]["progress_observation"]["schema_version"] == "progress_observation.v1"
    assert pr.saved_observation(facts) is None
    assert "P11_SLOW_DISTINCT_METHOD" not in render_adaptive_execution(facts)
    summary = _selection_evidence(facts, scenario.JOB)
    assert "progress_replay" not in summary
    assert summary["result"]["selected"]["objective_value"] == 99.1
    assert summary["stages"][-2]["usage"]["objective_evaluations"] == 300
    assert db.dump(facts) == original


def test_pilots_must_match_job_seed_not_only_each_other():
    with scenario.fixture(pilots=True) as conn:
        job = db.get_job(conn, scenario.JOB)
        job["base_seed"] += 1
        db.update_job(conn, job)
        _stopped(_observation(conn))


@pytest.mark.parametrize("key", ["cancel_requested", "status"])
def test_missing_job_state_is_a_stop_not_an_exception(key):
    with scenario.fixture() as conn:
        job = db.get_job(conn, scenario.JOB)
        del job[key]
        conn.execute("UPDATE agent_jobs SET document=?", (db.dump(job),))
        _stopped(_observation(conn))


def test_reordered_verification_cannot_appear_to_precede_main():
    with scenario.fixture() as conn:
        conn.execute("UPDATE agent_refs SET rowid=-1 WHERE kind='execution_plan' "
                     "AND json_extract(payload,'$.phase')='verification'")
        conn.execute("UPDATE agent_refs SET digest='damaged' WHERE kind='verification'")
        _stopped(_observation(conn))


@pytest.mark.parametrize("second_target,damaged", [("main", False), ("main", True), ("pilot-0", False)])
def test_additional_check_does_not_mask_or_invalidate_main(monkeypatch, second_target, damaged):
    with scenario.fixture(pilots=True) as conn:
        first, = db.refs(conn, scenario.JOB, "verification")
        job = db.get_job(conn, scenario.JOB)
        model = db.get_ref(conn, scenario.JOB, job["active_problem_ref"], {"problem"})
        candidate = next(c for c in db.refs(conn, scenario.JOB, "candidate") if c["invocation_id"] == second_target)
        reserve = scenario._reserve
        monkeypatch.setattr(scenario, "_reserve", lambda c, _, tool: reserve(c, "second-check", tool))
        scenario._check(conn, job, model, candidate)
        if damaged:
            conn.execute("DELETE FROM agent_refs WHERE ref=?", (first["ref"],))
            _stopped(_observation(conn))
        else:
            assert _observation(conn)["action"] == "switch"


@pytest.mark.parametrize("field,value", [
    ("candidate_sha256", "0" * 64), ("candidate_ref", "other-candidate"),
    ("values", {"z": 4.0, "a": 0.0}), ("target_ref", "other-run"), ("problem_revision", 3),
])
def test_valid_recheck_cannot_hide_earlier_broken_candidate_link(monkeypatch, field, value):
    add = db.add_ref

    def wrong_link(conn, job, kind, payload, **kw):
        if kind == "verification" and payload["invocation_id"] == "check":
            # Both the stored record and its tool result contain the same wrong link.
            target = payload if field in {"target_ref", "problem_revision"} else payload["candidates"][0]
            target[field] = value
        return add(conn, job, kind, payload, **kw)

    monkeypatch.setattr(db, "add_ref", wrong_link)
    with scenario.fixture(pilots=True) as conn:
        first = pr.replay(conn, scenario.JOB, scenario.policy())
        _stopped(first["execution_trace"]["progress_observation"])
        job = db.get_job(conn, scenario.JOB)
        model = db.get_ref(conn, scenario.JOB, job["active_problem_ref"], {"problem"})
        candidate = next(c for c in db.refs(conn, scenario.JOB, "candidate") if c["invocation_id"] == "main")
        reserve = scenario._reserve
        monkeypatch.setattr(scenario, "_reserve", lambda c, _, tool: reserve(c, "second-check", tool))
        scenario._check(conn, job, model, candidate)
        conn.execute("PRAGMA query_only=ON")
        facts = pr.replay(conn, scenario.JOB, scenario.policy())
        assert facts["result_binding"]["selected"]["candidate_ref"] == candidate["ref"]
        row = facts["execution_trace"]["progress_observation"]
        _stopped(row)
        assert row["reason_code"] == "P11_MAIN_VERIFICATION_MISMATCH"
