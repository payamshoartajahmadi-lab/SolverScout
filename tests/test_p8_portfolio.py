"""P8-13 budget and replay contracts; synthetic records do not establish P8-14."""
from __future__ import annotations

import json
from threading import Event

import pytest

from p_mc_optimizer.application.errors import ApiError
from p_mc_optimizer.application.portfolio import PortfolioPreparation
from p_mc_optimizer.catalog import qualification, store as storage
from p_mc_optimizer.persistence import Repository
from qualification_fixtures import base_report
from test_p1_fix_qualification import _policy_report


@pytest.fixture
def service(tmp_path, monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("A portfolio contract test must not start a numerical worker")

    monkeypatch.setattr(qualification, "run_execution", forbidden)
    monkeypatch.setattr(storage, "qualify_configuration", base_report)
    monkeypatch.setattr(storage, "qualify_numeric_policy", _policy_report)
    return PortfolioPreparation(storage.CatalogStore(Repository(tmp_path).path))


def approve(service, plan, **overrides):
    limits = {key: plan[key] for key in ("max_evaluations", "max_seconds")}
    return service.approve(plan["plan_id"], **(limits | overrides))


def test_preview_cancel_and_identity(service):
    plan = service.preview()
    assert len(set(row["implementation_id"] for row in plan["targets"])) == 30
    assert len(plan["inventory"]) == plan["discovered_count"] > 200
    assert len(plan["exclusions"]) == len(plan["inventory"]) - 30
    assert [len(row["config_ids"]) for row in plan["batches"]] == [8, 8, 8, 6, 1, 1]
    assert plan["max_evaluations"] == 30 * 3000 + 2 * 31996
    assert plan["max_seconds"] == 6 * 300
    assert not sum(service.status(plan["plan_id"])["usage"].values())
    for limits in ({"max_evaluations": 0}, {"max_seconds": 1801}):
        with pytest.raises(ApiError, match="PORTFOLIO_APPROVAL_MISMATCH"):
            approve(service, plan, **limits)
    service.cancel(plan["plan_id"])
    assert approve(service, plan)["status"] == "cancelled"
    assert not service.catalog.qualification_ledger()["batches"]
    path = service._path(plan["plan_id"])
    state = json.loads(path.read_text())
    state["plan"]["batches"][0]["max_evaluations"] = 1
    path.write_text(json.dumps(state))
    with pytest.raises(ApiError, match="PORTFOLIO_CORRUPT"):
        approve(service, plan)


def test_durable_approval_and_replay(service):
    plan = service.preview()
    result = approve(service, plan)
    assert result["status"] == "completed", (result["status"], result["error_code"], result["selected_counts"])
    assert set(result["selected_counts"].values()) == {30}
    assert [r["status"] for r in result["batches"]] == ["completed"] * 6
    assert len({r["qualification_id"] for r in result["batches"]}) == 6
    assert result["usage"]["started_evaluations"] == plan["max_evaluations"] - 499 * 32
    assert result["usage"]["charged_unknown"] == result["usage"]["reserved_active"] == 0
    restart = PortfolioPreparation(storage.CatalogStore(service.catalog.db_path))
    assert approve(restart, plan) == result
    second = restart.preview()
    assert not second["batches"] and second["max_evaluations"] == second["max_seconds"] == 0
    assert second["previous_usage"] == result["usage"]
    assert approve(restart, second)["status"] == "completed"
    assert len(service.catalog.qualification_ledger()["batches"]) == 6


def test_page_change_and_edit_between_preview_and_approval(service, monkeypatch):
    catalog = service.catalog
    original = catalog.list_configurations

    def switched(**kwargs):
        page = original(**kwargs)
        if kwargs["offset"]:
            page["catalog_hash"] = "0" * 64
        return page

    monkeypatch.setattr(catalog, "list_configurations", switched)
    with pytest.raises(ApiError, match="STALE_CATALOG"):
        service.preview()
    monkeypatch.setattr(catalog, "list_configurations", original)
    plan = service.preview()
    catalog.set_configuration_availability(plan["targets"][0]["config_id"], expected_disabled=False, disabled=True)
    # A discovered-only edit does not affect the hash of qualified cards.
    assert plan["catalog_hash"] == catalog.list_configurations()["catalog_hash"]
    with pytest.raises(ApiError, match="STALE_CATALOG"):
        approve(service, plan)
    assert not catalog.qualification_ledger()["batches"]


def test_rejection_skips_only_its_dependent_certificate(service, monkeypatch):
    plan = service.preview()
    rejected = plan["batches"][-1]["config_ids"][0]

    def reject_one(config, **kwargs):
        return base_report(config, rejected=config.config_id == rejected, **kwargs)

    monkeypatch.setattr(storage, "qualify_configuration", reject_one)
    result = approve(service, plan)
    assert result["status"] == "partial"
    assert result["batches"][-1]["status"] == "skipped"
    assert result["batches"][-1]["failure_code"] == "BASE_QUALIFICATION_UNAVAILABLE"
    assert result["batches"][0]["config_usage"][rejected]["started_evaluations"] == 1
    assert result["selected_counts"]["implementations"] == 29
    assert result["usage"]["started_evaluations"] < plan["max_evaluations"] - 31996
    assert any(r["config_id"] == rejected and r["reason"] == "QUALIFICATION_FAILED"
               for r in service.preview()["exclusions"])


def test_one_implementation_two_settings_and_extra_inventory(service):
    catalog = service.catalog
    plan = service.preview()
    first = plan["targets"][0]
    second = catalog.register_configuration(first["implementation_id"], {"pop_size": 40})
    another = next(r for r in plan["inventory"] if r["family_id"] not in
                   {row["family_id"] for row in plan["targets"]})
    ids = [first["config_id"], second["config_id"], another["config_id"]]
    run, _ = catalog.reserve_batch(ids, max_seconds=20, idempotency_key="custom")
    catalog.run_batch(run)
    updated = service.preview()
    assert updated["counts"] == {"implementations": 2, "families": 2, "configurations": 3,
                                 "pilot_compatible": 3}
    assert updated["selected_counts"]["configurations"] == 2
    assert not set(ids).intersection(cid for b in updated["batches"] for cid in b["config_ids"])
    assert updated["previous_usage"]["started_evaluations"] == 3 * 2501


def test_crash_after_reservation_never_relaunches_it(service, monkeypatch):
    plan = service.preview()
    catalog = service.catalog
    reserve = catalog.reserve_batch
    key = plan["batches"][0]["idempotency_key"]
    pending = plan["batches"][0]["config_ids"][0]

    def lost_response(*args, **kwargs):
        run, created = reserve(*args, **kwargs)
        if kwargs["idempotency_key"] == key:
            assert created
            # One in-flight check lost the completion record when its owner exited.
            with catalog._connect(write=True) as conn:
                conn.execute("INSERT INTO qualification_checks VALUES(?,?,?,?,NULL)",
                             (run, pending, "sphere_2d", 500))
                conn.execute("UPDATE qualification_runs SET owner_started=0 WHERE qualification_id=?", (run,))
            raise OSError("fixture: crash after reservation")
        return run, created

    monkeypatch.setattr(catalog, "reserve_batch", lost_response)
    paused = approve(service, plan)
    assert paused["status"] == "paused"
    assert paused["batches"][0]["status"] == "interrupted"
    assert paused["usage"] == {"started_evaluations": 0, "charged_unknown": 500, "reserved_active": 0}
    assert any(row["config_id"] == pending and row["reason"] == "CHARGED_UNKNOWN"
               for row in service.preview()["exclusions"])
    again = approve(service, plan)
    assert again["status"] == "partial"
    assert again["batches"][0]["qualification_id"] == paused["batches"][0]["qualification_id"]
    assert again["usage"]["charged_unknown"] == 500
    assert sum(again["usage"].values()) <= plan["max_evaluations"]
    assert approve(service, plan) == again


def test_active_reservation_cancel_and_concurrent_retry(service, monkeypatch):
    plan = service.preview()
    entered, finish = Event(), Event()
    catalog = service.catalog
    run_batch = catalog.run_batch
    invocations = []

    def delayed(qualification_id):
        invocations.append(qualification_id)
        entered.set()
        assert finish.wait(20)
        run_batch(qualification_id)

    monkeypatch.setattr(catalog, "run_batch", delayed)
    try:
        approve(service, plan, background=True)
        assert entered.wait(10)
        during = approve(service, plan)
        assert during["status"] == "running"
        assert during["usage"]["reserved_active"] == plan["batches"][0]["max_evaluations"]
        other = service.preview()
        assert other["previous_usage"] == during["usage"]
        assert {r["config_id"] for r in other["exclusions"] if r["reason"] == "RESERVATION_ACTIVE"} == set(
            plan["batches"][0]["config_ids"]
        )
        service.cancel(plan["plan_id"])
    finally:
        finish.set()
    with service._worker(plan["plan_id"]).acquire(timeout=10):
        stopped = service.status(plan["plan_id"])
    assert stopped["status"] == stopped["batches"][0]["status"] == "cancelled"
    assert not sum(stopped["usage"].values())
    assert len(invocations) == 1
    assert approve(service, plan) == stopped


def test_local_api_cannot_supersede_plan_limits_or_cancel(tmp_path, service):
    from fastapi.testclient import TestClient
    from p_mc_optimizer.api.app import TOKEN_HEADER, create_app

    token = "p8-local-portfolio-fixture"
    client = TestClient(create_app(tmp_path, token, agent_autostart=False), headers={TOKEN_HEADER: token})
    root = "/catalog/portfolio"
    plan = client.post(root + "/preview", json={}).json()
    path = root + "/" + plan["plan_id"]
    assert client.get(path).json()["status"] == "preview"
    limits = {k: plan[k] for k in ("max_evaluations", "max_seconds")}
    approval = path + "/approve"
    assert client.post(approval, json={}).status_code == 422
    assert client.post(approval, json=limits | {"max_evaluations": True}).status_code == 422
    assert client.post(approval, json=limits | {"config_ids": []}).status_code == 422
    assert client.post(approval, json=limits | {"max_seconds": limits["max_seconds"] + 1}).status_code == 409
    assert client.post(path + "/cancel", json={}).json()["status"] == "cancelled"
    assert client.post(approval, json=limits).json()["status"] == "cancelled"
    assert not service.catalog.qualification_ledger()["batches"]


def test_overlapping_plans_cannot_charge_or_cancel_each_other(service, monkeypatch):
    first, other = service.preview(), service.preview()
    assert first["plan_id"] != other["plan_id"] and first["targets"] == other["targets"]
    entered, finish = Event(), Event()
    catalog = service.catalog
    run_batch = catalog.run_batch

    def delayed(qualification_id):
        entered.set()
        assert finish.wait(20)
        run_batch(qualification_id)

    monkeypatch.setattr(catalog, "run_batch", delayed)
    try:
        approve(service, first, background=True)
        assert entered.wait(10)
        with pytest.raises(ApiError, match="PORTFOLIO_BUSY"):
            approve(service, other)
        assert service.cancel(other["plan_id"])["status"] == "cancelled"
        assert not service.status(first["plan_id"])["batches"][0]["cancel_requested"]
    finally:
        finish.set()
    with service._worker(first["plan_id"]).acquire(timeout=20):
        assert service.status(first["plan_id"])["status"] == "completed"
    assert approve(service, other)["status"] == "cancelled"
    assert len(catalog.qualification_ledger()["batches"]) == 6
