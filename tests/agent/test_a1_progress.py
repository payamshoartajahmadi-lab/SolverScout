"""A1 regression cases for the synthetic, read-only P11 replay boundary."""
import pytest

from p_mc_optimizer.agent import progress_replay as pr, storage as db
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
