"""P8-08..10. Synthetic ledgers only. No optimizer, objective or model service."""
from pathlib import Path
from types import SimpleNamespace

import pytest

from p_mc_optimizer.agent import catalog_inventory, routing, storage as db
from p_mc_optimizer.agent.problems import AgentProblem, NumericError, mealpy_solver, numeric
from p_mc_optimizer.agent.workspace_read import catalog_configuration
from p_mc_optimizer.catalog import CatalogStore, adapter, budget_policy, store as storage
from p_mc_optimizer.catalog.configuration_exclusions import catalog_exclusion
from p_mc_optimizer.selector import observe

from test_engine import checked, reply, result_of, setup, start, tool
from test_p1_config_identity import DE, PROBLEM, _catalog
from test_p7_adaptive_integration import FINAL, _plan_args


GWO, WOA = budget_policy.ALLOWLIST


def _forbid(*args, **kwargs):
    pytest.fail("P8 admission must not call a real numerical worker or model")


@pytest.fixture(autouse=True)
def synthetic(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from qualification_fixtures import base_report
    from test_p1_fix_qualification import _policy_report
    monkeypatch.setattr(storage, "qualify_configuration", base_report)
    monkeypatch.setattr(storage, "qualify_numeric_policy", _policy_report)
    monkeypatch.setattr(mealpy_solver, "run_execution", _forbid)
    monkeypatch.setattr(numeric, "_execute_child", _forbid)


def _qualify(store, *ids, scope="base"):
    key = f"{scope}-{'-'.join(i[:8] for i in ids)}"
    run, _ = store.reserve_batch(list(ids), max_seconds=60, idempotency_key=key, scope=scope)
    store.run_batch(run)
    assert store.batch(run)["status"] == "completed"
    return run


def _cards(tmp_path):
    return {row["config_id"]: row for row in mealpy_solver.capabilities(AgentProblem.model_validate(PROBLEM), tmp_path)
            if row.get("config_id")}


@pytest.mark.parametrize("reason", ["disabled", "rejected", "environment", "class_missing"])
def test_p8_08_invalid_explicit_pair_never_runs_the_qualified_sibling(tmp_path, monkeypatch, reason):
    from qualification_fixtures import base_report

    engine, _ = setup(tmp_path, _forbid)
    store, default, alternate = _catalog(engine)
    args = {"solver_id": DE, "config_id": alternate, "evaluation_limit": 500}
    approved = mealpy_solver.bind_catalog_configuration(args, tmp_path)
    if reason == "disabled":
        store.set_configuration_availability(alternate, expected_disabled=False, disabled=True)
    elif reason == "rejected":
        monkeypatch.setattr(storage, "qualify_configuration",
                            lambda config, **kw: base_report(config, rejected=True, **kw))
        _qualify(store, alternate)
    elif reason == "environment":
        monkeypatch.setattr(storage, "environment_id", lambda: "different-platform")
    else:
        classes = dict(adapter._installed_classes(adapter.current_library_version()))
        classes.pop(DE)
        monkeypatch.setattr(adapter, "_installed_classes", lambda *_: classes)
    cards = _cards(tmp_path)
    assert not cards[alternate]["available"]
    if reason in {"disabled", "rejected"}:
        assert cards[default]["available"]
    for binding in [approved, None]:
        result = numeric.execute("run_solver", PROBLEM, args, 5, data_dir=tmp_path, catalog_binding=binding)
        assert result["status"] == "rejected" and result["usage"]["objective_evaluations"] == 0
        assert result["error"]["code"] in {"CATALOG_CONFIGURATION_CHANGED", "CATALOG_QUALIFICATION_REQUIRED",
                                            "SOLVER_CONFIGURATION_MISMATCH"}
        assert result["error"]["details"]["config_id"] == alternate


@pytest.mark.parametrize("method", [GWO, WOA])
def test_p8_09_numeric_certificate_bound_at_discovery_and_dispatch(tmp_path, monkeypatch, method):
    engine, _ = setup(tmp_path, _forbid)
    store = CatalogStore(engine.repo.path)
    store.discover()
    identity = adapter.resolve_configuration(method).config_id
    _qualify(store, identity)
    args = {"solver_id": method, "config_id": identity, "evaluation_limit": 500}
    assert _cards(tmp_path)[identity]["reason_code"] == "NUMERIC_POLICY_QUALIFICATION_REQUIRED"
    rejected = numeric.execute("run_solver", PROBLEM, args, 5, data_dir=tmp_path)
    assert rejected["status"] == "rejected" and rejected["usage"]["objective_evaluations"] == 0
    run = _qualify(store, identity, scope="budget_horizon.v1")
    card = _cards(tmp_path)[identity]
    assert card["available"] and card["pilot_500_compatible"] and card["qualification_sha256"]
    assert routing.route_capabilities(PROBLEM, [card])["eligible"][0]["certificate_hash"] == card["certificate_hash"]
    assert not routing.route_capabilities(PROBLEM, [dict(card, certificate_hash=None)])["eligible"]
    approved = mealpy_solver.bind_catalog_configuration(args, tmp_path)
    assert approved["certificate_hash"] == card["certificate_hash"]
    captured = []

    def synthetic_worker(request, **_):
        budget_policy.validate_numeric_request(request)
        captured.append(request.trial)
        return SimpleNamespace(best=None, execution_status="completed", error=None,
                               termination_reason="evaluation_budget", history_complete=True, history_sha256="b"*64,
                               successful_evaluations=500, started_evaluations=500)

    monkeypatch.setattr(mealpy_solver, "run_execution", synthetic_worker)
    result = numeric.execute("run_solver", PROBLEM, args, 5, data_dir=tmp_path, catalog_binding=approved)
    assert result["status"] == "succeeded", result
    trial, = captured
    assert trial.config_id == identity and trial.numeric_execution.authorization.certificate_hash == card["certificate_hash"]
    assert result["data"]["effective_config_hash"] == trial.numeric_execution.effective_config_hash
    assert result["data"]["effective_parameters"] == trial.numeric_execution.effective_configuration.kwargs()
    presented = catalog_configuration(dict(result["data"], trusted=True))
    assert presented["config_id"] == identity and presented["certificate_hash"] == card["certificate_hash"]
    assert presented["numeric_policy_id"] == "budget_horizon.v1"
    assert presented["effective_parameters"] == trial.numeric_execution.effective_configuration.kwargs()
    with store._connect(write=True) as conn:
        conn.execute("UPDATE numeric_policy_qualification_reports SET report_hash=? WHERE qualification_id=?",
                     ("f"*64, run))
    assert not _cards(tmp_path)[identity]["available"]
    rejected = numeric.execute("run_solver", PROBLEM, args, 5, data_dir=tmp_path, catalog_binding=approved)
    assert rejected["status"] == "rejected" and rejected["usage"]["objective_evaluations"] == 0
    assert len(captured) == 1


def test_p8_09_newly_qualified_class_is_visible_only_to_new_decisions(tmp_path):
    engine, client = setup(tmp_path, _forbid)
    store, default, _ = _catalog(engine)
    job = start(client, "نسخهٔ فهرست را نگه دار.")
    with engine.repo.transaction() as conn:
        frozen = catalog_inventory.frozen(conn, job, store)
    extra = next(row for row in adapter.discover() if not row.suggested and row.configuration)
    solver, config = extra.implementation_id, extra.configuration.config_id
    assert not _cards(tmp_path)[config]["available"]
    added_id = store.register_configuration(DE, {"pop_size": 50})["config_id"]
    _qualify(store, config, added_id)
    item, = store.list_configurations(implementation_id=solver, limit=None)["items"]
    assert item["config_id"] == config and catalog_exclusion(item) is None
    assert catalog_exclusion(dict(item, config_id=default)) == "SOLVER_CONFIGURATION_MISMATCH"
    assert catalog_exclusion(dict(item, implementation_id=DE)) == "SOLVER_CONFIGURATION_MISMATCH"
    assert _cards(tmp_path)[config]["available"]
    viewed = engine.executor.capabilities(PROBLEM, inventory=frozen)["items"]
    assert not next(row for row in viewed if row.get("config_id") == config)["available"]
    assert added_id not in {row.get("config_id") for row in viewed}
    assert _cards(tmp_path)[added_id]["available"]
    with engine.repo.transaction() as conn:
        selected = mealpy_solver.bind_catalog_configuration({"solver_id": DE, "config_id": default},
                                                           tmp_path, connection=conn, job_id=job)
        assert selected["catalog_hash"] == frozen["catalog_hash"]
        args = {"solver_id": solver, "config_id": config}
        with pytest.raises(NumericError) as error:
            mealpy_solver.bind_catalog_configuration(args, tmp_path, connection=conn, job_id=job)
        assert error.value.code == "CATALOG_CONFIGURATION_CHANGED"
        profile, _ = catalog_inventory.profile_catalog(conn, job, store)
        assert config not in {card.config_id for card in profile.cards}
        assert catalog_inventory.frozen(conn, job, store) == frozen
        conn.execute("UPDATE agent_refs SET digest=? WHERE ref=?", ("0"*64, frozen["ref"]))
        with pytest.raises(db.RefError) as changed:
            catalog_inventory.frozen(conn, job, store)
        assert changed.value.code == "CATALOG_CONFIGURATION_CHANGED"
    fresh = start(client, "فهرست جدید را ببین.")
    with engine.repo.transaction() as conn:
        found = mealpy_solver.bind_catalog_configuration(args, tmp_path, connection=conn, job_id=fresh)
        assert found["config_id"] == config and found["catalog_hash"] != frozen["catalog_hash"]


@pytest.mark.parametrize("incompatible", ["chosen", "peer"])
def test_p8_09_comparison_checks_both_pilot_permissions_before_dispatch(tmp_path, monkeypatch, incompatible):
    turns = []

    def model(body):
        turns.append(1)
        if len(turns) == 1:
            return reply(calls=[tool("r", "register_problem", {"problem": PROBLEM})])
        if len(turns) == 2:
            ref = result_of(body, "r")["data"]["problem_ref"]
            return reply(calls=[tool("s", "run_solver", _plan_args(ref, DE, first, phase="comparison",
                               peer_solver_id=DE, peer_config_id=second, evaluation_limit=500))])
        assert result_of(body, "s")["error"]["code"] == "PILOT_500_UNQUALIFIED"
        return reply(content=FINAL)

    engine, client = setup(tmp_path, model)
    _, first, second = _catalog(engine)
    original = engine.executor.route_snapshot

    def restrict(*args, **kwargs):
        data, route, remaining, environment = original(*args, **kwargs)
        for option in route["eligible"]:
            if option.get("config_id") == (first if incompatible == "chosen" else second):
                option["pilot_500_compatible"] = False
        return data, route, remaining, environment

    monkeypatch.setattr(engine.executor, "route_snapshot", restrict)
    job = start(client, "مقایسه", execution_policy="adaptive_v1", budget_overrides={"objective_evaluations": 6000})
    assert engine.run_one() and len(turns) == 3
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["usage"]["known_objective_evaluations"] == report["usage"]["live_api_attempts"] == 0


def test_p8_10_claims_cannot_supply_a_missing_empirical_score_or_a_winner(tmp_path):
    engine, _ = setup(tmp_path, _forbid)
    _, first, second = _catalog(engine)
    cards = _cards(tmp_path)
    candidates = [dict(cards[key], claims=[{"rank": 1}, {"rank": 9}], score=1) for key in (first, second)]
    route = routing.route_capabilities(PROBLEM, candidates, requirement="global_approximate")
    assert len(route["eligible"]) == 2 and route["recommended"] is None
    assert all("score" not in row and "claims" not in row for row in route["eligible"])
    payload = {"schema_version": "routing_decision.v1", "job_id": "mock", "decision": "discovery",
               "eligible": route["eligible"], "family": route["family"], "evidence": route["evidence"]}
    observed = observe(tmp_path, dict(payload, ref=db.new_id(), kind="routing_decision", sha256=db.digest(payload)), None)
    assert observed["status"] == "ABSTAINED" and observed["recommendation"] is None and not observed["applied"]
    assert {r["config_id"] for r in observed["options"]} == {first, second}
    assert all(r["status"] == "NO_HISTORY" and r["support_count"] == 0 and r["score"] is None
               for r in observed["options"])
