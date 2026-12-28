"""P11-01 to P11-04 plus immutable report projection. Artificial SQLite, no provider or solver."""
from copy import deepcopy
from decimal import Decimal
import json

import pytest

from p_mc_optimizer.agent import adaptive_execution as ae, progress_replay as pr, storage as db
from p_mc_optimizer.agent.assistant import _selection_evidence
from p_mc_optimizer.agent.compute import local_runner
from p_mc_optimizer.agent.problems import mealpy_solver, numeric
from p_mc_optimizer.agent.report_sections import render_adaptive_execution
from scripts import p11_replay as scenario


@pytest.fixture(autouse=True)
def no_workers(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("No actual work is authorized during replay")

    monkeypatch.setattr(mealpy_solver, "run_execution", forbidden)
    monkeypatch.setattr(numeric, "_execute_child", forbidden)
    monkeypatch.setattr(local_runner, "execute", forbidden)


def _observe(conn, config=None):
    before = conn.total_changes
    facts = pr.replay(conn, scenario.JOB, config or scenario.policy())
    assert before == conn.total_changes
    row = facts["execution_trace"]["progress_observation"]
    assert row["applied"] is False and row["worker_dispatches"] == 0
    return row


@pytest.mark.parametrize("opts,reason", [
    ({"basis": "progress"}, "P7_PROGRESS_DISABLED"), ({"basis": "selector"}, "P7_SELECTOR_INACTIVE"),
    ({"fixed": True}, "P7_FIXED_OR_EXACT"), ({"linear": True}, "P7_FIXED_OR_EXACT"),
    ({"requirement": "global_optimality_required"}, "P7_FIXED_OR_EXACT"),
])
def test_p11_01_unchanged_p7_admission(opts, reason):
    assert not ae.POLICY["progress"]["enabled"] and ae.POLICY["progress"]["threshold"] is None
    assert scenario.policy()["p7_policy_sha256"] == ae.POLICY_SHA256
    with pytest.raises(db.RefError) as error, scenario.fixture(**opts):
        pytest.fail("P7 unexpectedly admitted this request")
    assert error.value.code == reason


@pytest.mark.parametrize("family", ["mixed_integer_linear", "assignment"])
def test_p11_01_exact_family_never_enters_competition(monkeypatch, family):
    original = scenario.routing.classify_problem

    def classify(*args, **kwargs):
        return dict(original(*args, **kwargs), family=family)

    monkeypatch.setattr(scenario.routing, "classify_problem", classify)
    with pytest.raises(db.RefError) as error, scenario.fixture():
        pytest.fail("P7 unexpectedly admitted an exact family")
    assert error.value.code == "P7_FIXED_OR_EXACT"


def test_p11_01_replay_is_test_only_and_does_not_consult_p6():
    with scenario.fixture() as conn:
        original = _observe(conn)
        job = db.get_job(conn, scenario.JOB)
        job["selector_settings"] = {"settings": {"mode": "observe"}}
        db.add_ref(conn, scenario.JOB, "selector_decision", {"recommendation": "not-a-valid-method"})
        db.update_job(conn, job)
        assert _observe(conn) == original
        job.pop("progress_fixture")
        db.update_job(conn, job)
        with pytest.raises(db.RefError) as error:
            _observe(conn)
        assert error.value.code == "P11_SYNTHETIC_ONLY"


@pytest.mark.parametrize("end,expected,action", [
    (99.1, "0.009", "switch"), (99, "0.010", "continue"), (98.9, "0.011", "continue"),
])
@pytest.mark.parametrize("maximize", [False, True])
def test_p11_02_decisions_use_the_full_settled_window(end, expected, action, maximize):
    with scenario.fixture(end=end, maximize=maximize) as conn:
        conn.execute("PRAGMA query_only=ON")
        row = _observe(conn)
        assert row == _observe(conn)
        assert Decimal(row["progress"]["relative_improvement"]) == Decimal(expected)
        assert row["action"] == action and row["start_kind"] == "fresh_worker" and row["seed"] == 1406
        assert row["target"]["solver_id"] == (scenario.ABC if action == "switch" else scenario.DE)
        assert set(row["target"]) == {"solver_id", "version", "config_id", "catalog_hash"}
        assert row["current"]["catalog_hash"] == row["target"]["catalog_hash"]
        assert [p["fe"] for p in row["progress"]["window"]] == [100, 200, 300]
        run, = db.refs(conn, scenario.JOB, "run")
        assert run["seed"] == 1405 and row["run_sha256"] == run["sha256"]
        assert run["progress_history_sha256"] == row["history_sha256"]
        assert not db.refs(conn, scenario.JOB, "selector_decision")


@pytest.mark.parametrize("case", ["tamper", "unknown", "changed-ledger", "different-job"])
def test_p11_03_no_switch_on_detached_evidence(case):
    with scenario.fixture() as conn:
        if case == "tamper":
            run, = db.refs(conn, scenario.JOB, "run")
            conn.execute("UPDATE agent_refs SET digest=? WHERE ref=?", ("0"*64, run["ref"]))
        elif case == "unknown":
            conn.execute("UPDATE agent_invocations SET status='outcome_unknown' WHERE id='main'")
        elif case == "changed-ledger":
            result = json.loads(ae._row(conn, scenario.JOB, "main")["result"])
            result["usage"].update(objective_evaluations=None, observed_evaluator_calls=300)
            conn.execute("UPDATE agent_invocations SET result=? WHERE id='main'", (db.dump(result),))
        else:
            conn.execute("UPDATE agent_refs SET job='other' WHERE kind='run'")
        row = _observe(conn)
        assert row["action"] == "stop" and row["target"] is None


@pytest.mark.parametrize("case,reason", [
    ("unverified", "P7_REFINEMENT_SOURCE_INVALID"), ("no-alternative", "P11_NO_ALTERNATIVE"),
    ("previous-switch", "P11_SWITCH_LIMIT"), ("interrupted", "P7_EXECUTION_STOPPED"),
    ("short-budget", "P7_BUDGET_EXHAUSTED"), ("unqualified", "P7_CONFIG_REQUIRED"),
    ("foreign-snapshot", "P11_SNAPSHOT_MISMATCH"),
])
def test_p11_04_no_unsafe_next_stage(case, reason):
    with scenario.fixture(**scenario.CASES[case]) as conn:
        row = _observe(conn)
        assert row["action"] == "stop" and row["target"] is None and row["seed"] is None
        assert row["input_binding"] is None and row["reason_code"] == reason


def test_p11_04_never_promote_two_configurations_of_one_algorithm(monkeypatch):
    make_card = scenario._card

    def card(name):
        if name == scenario.ABC:
            return dict(make_card(scenario.DE), config_id=db.digest("second DE"), parameters={"pop_size": 40})
        return make_card(name)

    monkeypatch.setattr(scenario, "_card", card)
    with scenario.fixture() as conn:
        row = _observe(conn)
        assert row["action"] == "stop"
        assert not row["target"]


def test_p11_04_only_equal_comparisons_and_immutable_policy(monkeypatch):
    config = scenario.policy()
    with scenario.fixture(pilots=True) as conn:
        assert _observe(conn)["action"] == "switch"
        assert _observe(conn, dict(config, threshold=0.1))["reason_code"] == "P11_VERSION_MISMATCH"
        before = db.get_job(conn, scenario.JOB)
        job = deepcopy(before)
        job["progress_fixture"]["policy_sha256"] = "0"*64
        db.update_job(conn, job)
        assert _observe(conn)["reason_code"] == "P11_VERSION_MISMATCH"
        db.update_job(conn, before)
        original = ae._comparison_winner

        def unequal(connection, job_id, pilots):
            return original(connection, job_id, [pilots[0], dict(pilots[1], quota=499)])

        monkeypatch.setattr(ae, "_comparison_winner", unequal)
        row = _observe(conn)
        assert row["action"] == "stop" and row["reason_code"] == "P7_COMPARISON_MISMATCH"


@pytest.mark.parametrize("adjust", [{"model_calls": 2}, {"tool_invocations": 3},
                                    {"active_seconds": 299}, {"compute_seconds": 21}, {"per_tool_seconds": 9}])
def test_p11_05_shadow_checks_remaining_reserves(adjust):
    with scenario.fixture() as conn:
        job = db.get_job(conn, scenario.JOB)
        job["budget"].update(adjust)
        db.update_job(conn, job)
        row = _observe(conn)
        assert row["action"] == "stop" and row["reason_code"] == "P7_BUDGET_EXHAUSTED"


def test_p11_06_warm_start_comes_only_from_verified_main():
    with scenario.fixture(alternative=scenario.SLSQP) as conn:
        row = _observe(conn)
        assert row["action"] == "refine" and row["start_kind"] == "verified_point"
        assert row["input_binding"]["x0"] == [9.91, 0.0]
        assert row["input_binding"]["variable_order"] == ["z", "a"]
        assert row["input_binding"]["source_verification_ref"] == db.refs(conn, scenario.JOB, "verification")[0]["ref"]
        assert row["input_binding"]["source_run_ref"] == row["run_ref"]
        assert len(db.refs(conn, scenario.JOB, "run")) == 1


@pytest.mark.parametrize("case", ["below", "with-pilots", "boundary", "local", "interrupted"])
def test_p11_07_separate_saved_evidence_from_hypothetical_stage(case):
    facts = scenario.read_case(scenario.policy(), **scenario.CASES[case])
    stored = json.loads(db.dump(facts))
    section = render_adaptive_execution(stored)
    assert section == render_adaptive_execution(facts)
    assert "این پیشنهاد اجرا نشده" in section
    summary = _selection_evidence(stored, scenario.JOB)
    hypothetical = summary["progress_replay"]
    assert hypothetical["reason_code"] in section
    assert hypothetical["applied"] is False and not hypothetical["worker_dispatches"]
    assert summary["result"]["selected"]["solver_id"] == scenario.DE
    assert summary["result"]["refinement_decision"] == "REFINEMENT_NOT_ATTEMPTED"
    assert len(summary["stages"]) == (4 if case == "with-pilots" else 2)
    assert [s["usage"]["objective_evaluations"] for s in summary["stages"]][-2:] == [300, 1]
    assert summary["stages"][-2]["run"]["solver_id"] == scenario.DE
    assert "objective_value" not in db.dump(hypothetical)
    assert not any(key in db.dump(summary) for key in ["invocation_id", "progress_history", "user_request", scenario.JOB])
    assert "progress_replay" not in _selection_evidence(stored, "other")
    for field in ("result_binding", "execution_trace", "decision"):
        corrupted = deepcopy(stored)
        if field == "result_binding":
            corrupted[field]["selected"]["objective_value"] = -123.
        elif field == "execution_trace":
            corrupted[field]["ledger"]["known_fe"] = 0
        else:
            corrupted["execution_trace"]["progress_observation"]["applied"] = True
        assert "progress_replay" not in _selection_evidence(corrupted, scenario.JOB)
        assert "پیوند تصمیم فرضی با سوابق معتبر نیست" in render_adaptive_execution(corrupted)


def test_p11_reproducible_report_and_no_overwrite(tmp_path):
    one, two = tmp_path / "a", tmp_path / "b"
    scenario.run(one)
    scenario.run(two)
    assert len(list(one.iterdir())) == 5
    for path in one.iterdir():
        assert path.read_bytes() == (two / path.name).read_bytes()
        assert str(tmp_path) not in path.read_text()
    with pytest.raises(FileExistsError):
        scenario.run(one)
    facts = json.loads((one / "sample.json").read_text())["facts"]
    assert render_adaptive_execution(facts) in (one / "sample.html").read_text()
    assert len(json.loads((one / "observations.json").read_text())) == 15


@pytest.mark.parametrize("damage", ["reserved", "cost", "elapsed", "status", "no-binding"])
def test_p11_04_changed_verification_settlement_invalidates_switch(damage):
    with scenario.fixture() as conn:
        assert _observe(conn)["action"] == "switch"
        if damage == "reserved":
            conn.execute("UPDATE agent_invocations SET reserved=1 WHERE id='check'")
        elif damage == "no-binding":
            conn.execute("UPDATE agent_invocations SET arguments='{}' WHERE id='check'")
        elif damage == "status":
            conn.execute("UPDATE agent_invocations SET status='failed' WHERE id='check'")
        else:
            result = json.loads(ae._row(conn, scenario.JOB, "check")["result"])
            result["usage"]["objective_evaluations" if damage == "cost" else "compute_seconds"] = 0
            conn.execute("UPDATE agent_invocations SET result=? WHERE id='check'", (db.dump(result),))
        row = _observe(conn)
        assert row["action"] == "stop" and row["target"] is None
        assert row["reason_code"] == ("P7_RESERVATION_CONFLICT" if damage == "no-binding" else "P11_SETTLEMENT_MISMATCH")


def test_p11_04_incompatible_library_version_and_missing_startup_quota(monkeypatch):
    make_card = scenario._card
    for changes, reason in (({"version": "0.0.1"}, "P11_VERSION_MISMATCH"),
                            ({"parameters": {"pop_size": 500}}, "P7_STARTUP_BUDGET")):
        def card(name):
            return make_card(name) | (changes if name == scenario.ABC else {})

        monkeypatch.setattr(scenario, "_card", card)
        with scenario.fixture() as conn:
            row = _observe(conn)
            assert row["action"] == "stop" and row["reason_code"] == reason


def test_p11_07_foreign_report_suppresses_observation_in_both_views():
    facts = scenario.read_case(scenario.policy())
    facts["identity"] = {"job_id": "other"}
    assert pr.saved_observation(facts) is None
    assert "progress_replay" not in _selection_evidence(facts, scenario.JOB)
    html = render_adaptive_execution(facts)
    assert "پیوند تصمیم فرضی با سوابق معتبر نیست" in html and "P11_SLOW_DISTINCT_METHOD" not in html


def test_p11_07_saved_synthetic_job_assistant_and_html_share_one_observation(tmp_path, monkeypatch):
    from p_mc_optimizer.agent.contracts import AgentReportSnapshot
    from test_assistant_api import ask, context, payload
    from test_engine import checked, reply, setup, start

    calls = []

    def fixture_reply(body):
        calls.append(body)
        return reply(content={"answer": "پاسخ ساختگی آزمون مسیر دستیار", "problem": None})

    engine, client = setup(tmp_path, fixture_reply)
    job_id = start(client, "نمونهٔ ذخیره‌شدهٔ مصنوعی")
    monkeypatch.setattr(scenario, "JOB", job_id)
    facts = scenario.read_case(scenario.policy())
    facts.update(identity={"job_id": job_id, "execution_mode": "offline_fixture"},
                 workspace={"submitted": {"text": "نمونهٔ ذخیره‌شدهٔ مصنوعی", "files": []}})
    report = AgentReportSnapshot(job_id=job_id, status="completed", termination_reason="final_answer",
              narrative_origin="deterministic_fallback", answer_markdown="نمونهٔ مصنوعی", facts=facts,
              usage={"evaluation_coverage": "complete", "known_objective_evaluations": 301,
                     "model_calls": 0, "live_api_attempts": 0}).model_dump(mode="json")
    with engine.repo.transaction() as conn:
        job = db.get_job(conn, job_id)
        job.update(report=report, status="completed", termination_reason="final_answer")
        db.update_job(conn, job)
    endpoint = f"/agent/jobs/{job_id}/report"
    before = checked(client.get(endpoint))
    html = client.get(endpoint + "?format=html")
    assert html.status_code == 200 and render_adaptive_execution(facts) in html.text
    ask(client, payload(job_id=job_id, message="آیا روش تغییر کرد؟"))
    body, = calls
    assert "tools" not in body
    state = context(body)["selected_job"]
    projection = state["method_selection"]
    assert projection["progress_replay"] == pr.saved_observation(facts)
    assert projection["progress_replay"]["action"] == "switch"
    assert projection["result"]["selected"]["solver_id"] == scenario.DE
    assert state["usage"]["live_api_attempts"] == 0
    assert state["usage"]["total_objective_evaluations"] == 301
    assert "progress_history" not in db.dump(state)
    assert before == checked(client.get(endpoint))


def test_p11_04_respect_p5_numeric_certificates_and_local_eligibility():
    # The standard P8 DE and ABC cards can lack numeric-policy certificates.
    # An allowlisted budget-horizon card still needs its own certificate.
    with scenario.fixture(alternative="mealpy:swarm_based.GWO:OriginalGWO") as conn:
        row = _observe(conn)
        assert row["action"] == "stop" and row["reason_code"] == "P11_CARD_INVALID"
    with scenario.fixture(alternative=scenario.SLSQP, requirement="global_approximate") as conn:
        row = _observe(conn)
        assert row["action"] == "stop" and row["input_binding"] is None
