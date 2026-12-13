"""Agent configuration admission and provenance with SQLite and offline fixtures only."""
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.contracts import RunSolver
from p_mc_optimizer.agent.problems import mealpy_solver, numeric
from p_mc_optimizer.agent.problems.expressions import NumericError
from p_mc_optimizer.catalog import CatalogStore
from p_mc_optimizer.catalog import store as catalog_storage
from p_mc_optimizer.catalog.adapter import resolve_configuration
from p_mc_optimizer.catalog.models import QualificationCheck, QualificationReport
from p_mc_optimizer.catalog.qualification import QUALIFICATION_CASES, QUALIFICATION_FE_PER_CHECK

from test_engine import checked, reply, result_of, setup, start, tool


DE = "mealpy:evolutionary_based.DE:OriginalDE"
PROBLEM = {
    "variables": [{"name": name, "type": "real", "lower": -5, "upper": 5} for name in ("x", "y")],
    "objectives": [{"name": "f", "sense": "minimize", "expression": "(x-1)**2+(y-2)**2"}],
}


def _catalog(engine):
    store = CatalogStore(engine.repo.data_dir / "state.sqlite3")
    store.discover()
    default = resolve_configuration(DE)
    registered = store.register_configuration(DE, {"pop_size": 40})
    first, second = default.config_id, registered["config_id"]
    assert default.kwargs()["pop_size"] == 30 and second < first
    # Synthetic qualification evidence is confined to this temporary test DB.
    def qualified(config, *, reserve, finish, **kwargs):
        checks = []
        for name, *_ in QUALIFICATION_CASES:
            reserve(name, QUALIFICATION_FE_PER_CHECK)
            fault = name == "controlled_failure"
            check = QualificationCheck(
                check=name, status="passed", started_evaluations=1 if fault else QUALIFICATION_FE_PER_CHECK,
                charged_unknown=0, history_sha256="a" * 64, elapsed_seconds=0,
                outcome="OBJECTIVE_EVALUATION_FAILED" if fault else "evaluation_budget",
            )
            finish(check)
            checks.append(check)
        return QualificationReport(config_id=config.config_id, status="qualified", pilot_500_compatible=True,
                                   checks=tuple(checks), environment=catalog_storage.environment_id())

    run, _ = store.reserve_batch([first, second], max_seconds=30, idempotency_key="mock-qualification")
    with patch.object(catalog_storage, "qualify_configuration", qualified):
        store.run_batch(run)
    batch = store.batch(run)
    assert batch["status"] == "completed" and batch["checks_completed"] == 12
    return store, first, second


def _capture_numeric(monkeypatch):
    captured = []

    def solve(request, **_):
        captured.append(request.trial)
        return SimpleNamespace(best=SimpleNamespace(x=[1.0, 2.0], objective_raw=0.0),
                               execution_status="completed", error=None, termination_reason="evaluation_budget",
                               history_complete=True, history_sha256="a" * 64,
                               successful_evaluations=2, started_evaluations=2)

    def verify(operation, model, args, *rest):
        assert operation == "verify_solution"
        assert args["candidates"][0]["values"] == {"x": 1.0, "y": 2.0}
        return {"status": "succeeded", "error": None, "data": {
            "verification_status": "verified_feasible",
            "candidates": [{"status": "verified_feasible", "objective_values": [0.0]}],
        }, "usage": {"objective_evaluations": 1, "evaluation_accounting": "metered"}}

    monkeypatch.setattr(mealpy_solver, "run_execution", solve)
    monkeypatch.setattr(numeric, "_execute_child", verify)
    return captured


def _solve_args(**kwargs):
    return {"problem": PROBLEM, "solver_id": DE, "evaluation_limit": 8, **kwargs}


def test_p1_m13_exact_pair_paging_default_and_errors_with_no_dispatch(tmp_path, monkeypatch):
    captured = _capture_numeric(monkeypatch)
    state = {}
    calls = []

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            # Catalog entries are discoverable by tool without filling the initial context.
            prompt = body["messages"][-1]["content"]
            assert "catalog_hash" not in prompt and state["first"] not in prompt
            return reply(calls=[tool("page1", "list_capabilities", {"query": DE, "limit": 1})])
        if len(calls) == 2:
            page = result_of(body, "page1")["data"]
            row, = page["items"]
            assert row["id"] == DE and row["config_id"] == state["second"] and not row["is_default"]
            assert row["configuration_status"] == "qualified" and row["parameters"]["pop_size"] == 40
            return reply(calls=[tool("page2", "list_capabilities", {"query": DE, "limit": 1,
                                                                    "cursor": page["next_cursor"]})])
        if len(calls) == 3:
            page = result_of(body, "page2")["data"]
            row, = page["items"]
            assert row["config_id"] == state["first"] and row["is_default"] and not page["next_cursor"]
            return reply(calls=[
                tool("explicit30", "run_solver", _solve_args(config_id=state["first"], parameters={"pop_size": 30})),
                tool("explicit40", "run_solver", _solve_args(config_id=state["second"])),
                tool("default", "run_solver", _solve_args()),
                tool("wrong40", "run_solver", _solve_args(config_id=state["second"], parameters={"pop_size": 40.0})),
                tool("badpair", "run_solver", _solve_args(config_id="f" * 64)),
                tool("scipy_with_config", "run_solver", _solve_args(solver_id="scipy.minimize.slsqp",
                                                                    config_id=state["first"])),
            ])
        expected = (("explicit30", state["first"]), ("explicit40", state["second"]), ("default", state["first"]))
        for key, config_id in expected:
            result = result_of(body, key)
            assert result["status"] == "succeeded", result
            assert result["data"]["config_id"] == config_id
        for key, code in (("wrong40", "INVALID_SOLVER_PARAMETERS"), ("badpair", "CATALOG_QUALIFICATION_REQUIRED"),
                          ("scipy_with_config", "UNEXPECTED_CONFIG_ID")):
            result = result_of(body, key)
            assert result["status"] == "rejected" and result["error"]["code"] == code
            assert result["error"]["details"]["repair_hint"]
            assert not result["usage"]["objective_evaluations"]
        return reply(content={"kind": "final", "answer_type": "conceptual", "answer_markdown": "شاهد آزمایش"})

    engine, client = setup(tmp_path, model)
    _, state["first"], state["second"] = _catalog(engine)
    job = start(client, "تنظیم‌های DE را بررسی کن.")
    assert engine.run_one()
    assert len(calls) == 4
    assert [(row.config_id, row.configuration_snapshot["pop_size"]) for row in captured] == [
        (state["first"], 30), (state["second"], 40), (state["first"], 30),
    ]
    current = checked(client.get(f"/agent/jobs/{job}"))
    assert current["usage"]["reserved_compute_seconds"] == 0
    assert current["usage"]["known_solver_objective_evaluations"] == 6 and current["usage"]["live_api_attempts"] == 0
    with engine.repo.connect() as conn:
        rejected = conn.execute("SELECT reserved,ordinal FROM agent_invocations WHERE status='rejected'").fetchall()
    assert len(rejected) == 3 and all(row["reserved"] == 0 and row["ordinal"] is None for row in rejected)


def test_p1_m13_disabled_default_requires_an_explicit_qualified_pair(tmp_path):
    engine, _ = setup(tmp_path, lambda _: pytest.fail("catalog admission contacted the model"))
    store, first, second = _catalog(engine)
    store.set_configuration_availability(first, expected_disabled=False, disabled=True)
    with pytest.raises(NumericError) as error:
        mealpy_solver.bind_catalog_configuration(_solve_args(), tmp_path)
    assert error.value.code == "CATALOG_DEFAULT_UNAVAILABLE" and error.value.details["repair_hint"]
    binding = mealpy_solver.bind_catalog_configuration(_solve_args(config_id=second), tmp_path)
    assert binding["config_id"] == second and binding["selection_origin"] == "explicit"


@pytest.mark.parametrize("remove_selected", (False, True))
def test_p1_m14_review_restart_rechecks_frozen_pair_before_budget(tmp_path, monkeypatch, remove_selected):
    captured = _capture_numeric(monkeypatch)
    sends = []

    def model(body):
        sends.append(body)
        # Legacy caller omitted the identifier. Review must freeze DE30 before rediscovery.
        return reply(calls=[tool("solve", "run_solver", _solve_args())])

    engine, client = setup(tmp_path, model)
    store, first, second = _catalog(engine)
    initial_hash = store.read_execution_catalog()[0].catalog_hash
    job = start(client, "مسئله را بازبینی کن.", review_formulation=True, budget_overrides={"model_calls": 1})
    assert engine.run_one()
    waiting = checked(client.get(f"/agent/jobs/{job}"))
    pending = waiting["review"]["pending"]
    assert waiting["status"] == "waiting_review"
    assert pending["catalog_configuration"]["config_id"] == first
    assert pending["catalog_configuration"]["catalog_hash"] == initial_hash
    assert waiting["usage"]["tool_invocations"] == waiting["usage"]["reserved_compute_seconds"] == 0
    store.set_configuration_availability(first if remove_selected else second, expected_disabled=False, disabled=True)
    restarted, client = setup(tmp_path, lambda _: pytest.fail("review approval or durable dispatch sent a model request"), init=False)
    restarted.recover()
    approval = {key: pending[key] for key in ("review_id", "problem_ref", "problem_sha256")}
    checked(client.post(f"/agent/jobs/{job}/review", json=approval | {"decision": "approve"}), 202)
    assert len(sends) == 1
    assert restarted.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    step, = report["facts"]["steps"]
    if remove_selected:
        assert step["status"] == "rejected" and step["error"]["code"] == "CATALOG_CONFIGURATION_CHANGED"
        assert captured == [] and report["usage"]["known_objective_evaluations"] == 0
    else:
        trial, = captured
        assert trial.config_id == first and trial.catalog_hash == initial_hash
        assert step["catalog_configuration"]["config_id"] == first
        run, = [row for row in report["facts"]["records"] if row["kind"] == "run"]
        assert run["config_id"] == first and run["problem_ref"] == pending["problem_ref"]
    assert report["usage"]["reserved_compute_seconds"] == report["usage"]["live_api_attempts"] == 0
    assert not restarted.run_one()


def test_p1_m14_saved_model_response_binds_and_replays_without_model_call(tmp_path, monkeypatch):
    captured = _capture_numeric(monkeypatch)
    engine, client = setup(tmp_path, lambda _: pytest.fail("recovering a recorded response sent a model request"))
    _, _, second = _catalog(engine)
    job = start(client, "پاسخ ثبت‌شده را بازیابی کن.", budget_overrides={"model_calls": 1})
    call = db.new_id()
    response = reply(calls=[tool("solve", "run_solver", _solve_args(config_id=second))])
    metadata = {"execution_mode": "offline_fixture", "dispatch_started": True, "response_received": True}
    outcome = {"status": "received", "metadata": metadata, "raw": response.json()}
    with engine.repo.transaction() as conn:
        conn.execute("INSERT INTO agent_model_calls VALUES(?,?,?,?,?,?,?,?)", (
            call, job, "agent_turn", "received", "{}", db.dump(outcome), db.dump(metadata),
            db.get_job(conn, job)["created_at"],
        ))
    restarted, client = setup(tmp_path, lambda _: pytest.fail("recovering a recorded response sent a model request"), init=False)
    restarted.recover()
    assert restarted.run_one() and len(captured) == 1 and captured[0].config_id == second
    saved = checked(client.get(f"/agent/jobs/{job}/report"))
    assert saved["usage"]["replay_model_calls"] == 1 and saved["usage"]["live_api_attempts"] == 0
    check_again, client = setup(tmp_path, lambda _: pytest.fail("opening a report sent a model request"), init=False)
    assert checked(client.get(f"/agent/jobs/{job}/report")) == saved and not check_again.run_one()


def test_p1_m16_archived_report_shows_configuration_of_generating_run(tmp_path, monkeypatch):
    captured = _capture_numeric(monkeypatch)
    state, sends = {}, []

    def model(body):
        sends.append(body)
        if len(sends) == 1:
            return reply(calls=[tool("solve", "run_solver", _solve_args(config_id=state["second"]))])
        run = result_of(body, "solve")["data"]
        if len(sends) == 2:
            return reply(calls=[tool("verify", "verify_solution", {"target_ref": run["run_ref"],
                                                                    "problem_ref": run["problem_ref"]})])
        check = result_of(body, "verify")["data"]
        return reply(content={"kind": "final", "answer_type": "computed_result", "answer_markdown": "جواب بررسی شد.",
                              "problem_ref": run["problem_ref"], "result_refs": [run["run_ref"]],
                              "verification_refs": [check["verification_ref"]]})

    engine, client = setup(tmp_path, model)
    store, _, state["second"] = _catalog(engine)
    job = start(client, "تنظیم دوم را اجرا کن.")
    assert engine.run_one()
    route = f"/agent/jobs/{job}/report"
    report = checked(client.get(route))
    chosen = report["facts"]["presentation"]
    run = report["facts"]["selected"]["run"]
    assert chosen["presented_run_ref"] == run["ref"]
    assert chosen["presented_configuration"]["config_id"] == run["config_id"] == captured[0].config_id == state["second"]
    assert run["effective_config_hash"] == captured[0].config_hash
    assert run["catalog_hash"] == captured[0].catalog_hash
    assert run["parameters"] == captured[0].configuration_snapshot
    assert run["configuration_origin"] == "base_catalog" and run["phase"] == "main"
    assert report["usage"]["live_api_attempts"] == 0
    store.set_configuration_availability(state["second"], expected_disabled=False, disabled=True)
    _, client = setup(tmp_path, lambda _: pytest.fail("reading the archived report contacted the model"), init=False)
    for format_name in ("html", "markdown"):
        response = client.get(route + "?format=" + format_name)
        assert response.status_code == 200 and state["second"] in response.text and run["ref"] in response.text
    assert checked(client.get(route)) == report


def test_p1_run_solver_schema_still_accepts_pre_multi_config_clients():
    old = RunSolver.model_validate({"solver_id": "scipy.minimize.slsqp", "problem_ref": "saved"})
    assert old.config_id is None
