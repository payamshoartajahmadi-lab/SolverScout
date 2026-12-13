"""P1 registration and qualification controls. These tests never dispatch a solver."""

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import sqlite3

from fastapi.testclient import TestClient
import pytest

from p_mc_optimizer.api.app import TOKEN_HEADER, create_app
from p_mc_optimizer.application.errors import ApiError
from p_mc_optimizer.catalog import adapter
from p_mc_optimizer.catalog import store as storage
from p_mc_optimizer.catalog.models import QualificationCheck, QualificationReport
from p_mc_optimizer.persistence import Repository, migrations
from p_mc_optimizer.persistence.migrations import MigrationError
from p_mc_optimizer.persistence.schema import SCHEMA_VERSION

DE = "mealpy:evolutionary_based.DE:OriginalDE"
PSO = "mealpy:swarm_based.PSO:OriginalPSO"
DE30 = "e1984096244b837198b08c35cb70a33622d4220e39f7b207a042e04dd65a8771"
DE40 = "714f22442d17d3793694e734cf059df9121d2a07dd79b3d3497357796fc15fb2"


@pytest.fixture(autouse=True)
def no_solver(monkeypatch):
    def forbidden(*args, **kwargs):
        pytest.fail("P1 contract tests must not instantiate or dispatch a solver")

    from p_mc_optimizer.catalog import qualification

    monkeypatch.setattr(adapter, "run_mealpy", forbidden)
    monkeypatch.setattr(qualification, "run_execution", forbidden)


@pytest.fixture
def store(tmp_path):
    repo = Repository(tmp_path)
    store = storage.CatalogStore(repo.path)
    store.discover()
    return store


def _register_de(store):
    return tuple(store.register_configuration(DE, {"pop_size": population})["config_id"] for population in (30, 40))


def _qualify(store, ids, key, monkeypatch, *, rejected=None):
    def controlled(config, *, reserve, finish, **kwargs):
        reserve("synthetic_check", 500)
        qualified = config.config_id != rejected
        check = QualificationCheck(
            check="synthetic_check", status="passed" if qualified else "failed",
            started_evaluations=1, charged_unknown=0, history_sha256=None, outcome="mock", elapsed_seconds=0,
        )
        finish(check)
        return QualificationReport(config_id=config.config_id, status="qualified" if qualified else "rejected",
                                   checks=(check,), pilot_500_compatible=qualified, environment=storage.environment_id())

    monkeypatch.setattr(storage, "qualify_configuration", controlled)
    run, _ = store.reserve_batch(ids, max_seconds=10, idempotency_key=key)
    store.run_batch(run)
    return store.batch(run)


def test_m01_canonical_registration_and_explicit_default(store):
    assert _register_de(store) == (DE30, DE40)
    assert store.register_configuration(DE, {"wf": 0.7, "pop_size": 40})["config_id"] == DE40
    assert store.register_configuration(DE, {"pop_size": 40, "wf": 0.7})["config_id"] == DE40
    alternative = store.register_configuration(PSO, {"pop_size": 40})
    assert alternative["implementation_id"] == PSO
    assert alternative["configuration"]["parameters"]
    catalog, defaults = store.read_execution_catalog()
    assert defaults[DE] == DE30 and catalog.cards == ()
    rows = store.list_configurations(implementation_id=DE)
    assert [(r["config_id"], r["is_default"], r["status"]) for r in rows["items"]] == [
        (DE40, False, "discovered"), (DE30, True, "discovered"),
    ]
    with store._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM solver_configurations WHERE implementation_id=?", (DE,)).fetchone()[0] == 2
        assert conn.execute("SELECT COUNT(*) FROM qualification_checks").fetchone()[0] == 0


@pytest.mark.parametrize("override", [
    {"unknown": 1}, {"pop_size": True}, {"pop_size": 40.0}, {"pop_size": 0}, {"epoch": 100001},
    {"cr": 1.1}, {"wf": float("inf")},
])
def test_m02_constructor_rejects_unknown_nonfinite_and_wrong_types(store, override):
    with pytest.raises(ApiError) as caught:
        store.register_configuration(DE, override)
    assert caught.value.error_code == "CATALOG_CONFIGURATION_INVALID"
    assert [row["config_id"] for row in store.list_configurations(implementation_id=DE)["items"]] == [DE30]
    with store._connect() as conn:
        assert conn.execute("SELECT COUNT(*) FROM qualification_checks").fetchone()[0] == 0


def test_m02_api_rejects_duplicate_and_untrusted_identity_fields(tmp_path, store):
    token = "p1-catalog-test-boundary"
    client = TestClient(create_app(tmp_path, token, agent_autostart=False), headers={TOKEN_HEADER: token})
    url = "/catalog/configurations"
    content = '{"implementation_id":"%s","overrides":{"pop_size":40,"pop_size":30}}' % DE
    response = client.post(url, content=content, headers={"content-type": "application/json"})
    assert response.status_code == 422
    for untrusted in ({"config_id": DE40}, {"status": "qualified"}, {"qualified_report": {}}, {"code": "x"}):
        assert client.post(url, json={"implementation_id": DE, **untrusted}).status_code == 422
    wrong = client.post(url, json={"implementation_id": "mealpy:unknown:Injected", "overrides": {}})
    assert wrong.status_code == 404
    rows = client.get(url, params={"implementation_id": DE}).json()["items"]
    assert [row["config_id"] for row in rows] == [DE30]
    assert client.post(url, json={"implementation_id": DE, "overrides": {"pop_size": 40}}).json()["config_id"] == DE40


def test_m03_concurrent_registration_preserves_disable_across_discovery_and_restart(store, monkeypatch):
    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(lambda _: store.register_configuration(DE, {"pop_size": 40}), range(8)))
    assert {row["config_id"] for row in rows} == {DE40}
    assert _qualify(store, [DE30, DE40], "both", monkeypatch)["status"] == "completed"
    assert store.list_implementations()["qualified_count"] == 1
    assert store.list_configurations()["qualified_configuration_count"] == 2

    store.set_configuration_availability(DE40, expected_disabled=False, disabled=True)
    with pytest.raises(ApiError, match="CATALOG_CONFIGURATION_CHANGED"):
        store.set_configuration_availability(DE40, expected_disabled=False, disabled=False)
    assert [card.config_id for card in store.snapshot().cards] == [DE30]
    store.set_availability(DE, config_id=DE30, expected_disabled=False, disabled=True)
    assert not store.snapshot().cards
    store.discover()
    resumed = storage.CatalogStore(store.db_path)
    resumed.set_availability(DE, config_id=DE30, expected_disabled=True, disabled=False)
    assert [card.config_id for card in resumed.snapshot().cards] == [DE30]
    pages = [resumed.list_configurations(limit=1, offset=i, implementation_id=DE)["items"][0] for i in (0, 1)]
    assert [row["config_id"] for row in pages] == [DE40, DE30]
    assert pages[0]["disabled"] and not pages[0]["implementation_disabled"]
    assert [row["config_id"] for row in resumed.list_configurations(implementation_id=DE, status="qualified")["items"]] == [DE30]


def test_m04_independent_qualification_cancellation_environment_and_requalification(store, monkeypatch):
    _register_de(store)
    assert _qualify(store, [DE30, DE40], "selective", monkeypatch, rejected=DE40)["status"] == "completed"
    assert [card.config_id for card in store.snapshot().cards] == [DE30]
    assert {row["config_id"]: row["status"] for row in store.list_configurations(implementation_id=DE)["items"]} == {
        DE30: "qualified", DE40: "rejected",
    }
    cancelled, _ = store.reserve_batch([DE30], max_seconds=10, idempotency_key="cancel")
    store.cancel_batch(cancelled)
    store.run_batch(cancelled)
    assert store.batch(cancelled)["status"] == "cancelled"
    assert store.batch(cancelled)["reserved_evaluations"] == 0
    assert [card.config_id for card in store.snapshot().cards] == [DE30]

    drift, _ = store.reserve_batch([DE40], max_seconds=10, idempotency_key="drift")
    with monkeypatch.context() as changed:
        changed.setattr(storage, "environment_id", lambda: "different-environment")
        assert not store.snapshot().cards
        store.run_batch(drift)
        assert store.batch(drift)["failure_code"] == "NUMERIC_POLICY_ENVIRONMENT_MISMATCH"
        assert store.batch(drift)["reserved_evaluations"] == 0
    assert _qualify(store, [DE40], "requalify", monkeypatch)["status"] == "completed"
    assert {card.config_id for card in store.snapshot().cards} == {DE30, DE40}


def test_m05_corrupt_second_member_blocks_whole_batch_before_fe(store, monkeypatch):
    _register_de(store)
    run, created = store.reserve_batch([DE30, DE40], max_seconds=10, idempotency_key="corrupt")
    assert created
    assert store.reserve_batch([DE40, DE30], max_seconds=10, idempotency_key="corrupt") == (run, False)
    with pytest.raises(ApiError, match="IDEMPOTENCY_CONFLICT"):
        store.reserve_batch([DE40], max_seconds=10, idempotency_key="corrupt")
    with store._connect(write=True) as conn:
        payload = conn.execute("SELECT payload FROM solver_configurations WHERE config_id=?", (DE40,)).fetchone()[0]
        conn.execute("UPDATE solver_configurations SET payload=? WHERE config_id=?", (payload, DE30))

    def forbidden(*args, **kwargs):
        pytest.fail("corrupt second member must prevent the first configuration from running")

    monkeypatch.setattr(storage, "qualify_configuration", forbidden)
    store.run_batch(run)
    batch = store.batch(run)
    assert batch["status"] == "failed" and batch["failure_code"] == "CATALOG_CONFIGURATION_MISMATCH"
    assert batch["started_evaluations"] == batch["reserved_evaluations"] == batch["charged_unknown"] == 0
    assert not batch["reports"]
    with pytest.raises(ApiError, match="CATALOG_CONFIGURATION_MISMATCH"):
        store.register_configuration(DE, {"pop_size": 30})
    with store._connect() as conn:
        assert conn.execute("SELECT payload FROM solver_configurations WHERE config_id=?", (DE30,)).fetchone()[0] == payload


def test_m05_misbound_report_keeps_observed_ledger_and_neither_is_approved(store, monkeypatch):
    _register_de(store)
    run, _ = store.reserve_batch([DE30], max_seconds=10, idempotency_key="wrong-report")

    def controlled(config, *, reserve, finish, **kwargs):
        assert config.config_id == DE30
        reserve("synthetic_check", 500)
        check = QualificationCheck(
            check="synthetic_check", status="passed", started_evaluations=7, charged_unknown=2,
            history_sha256=None, outcome="mock", elapsed_seconds=0,
        )
        finish(check)
        return QualificationReport(config_id=DE40, status="qualified", pilot_500_compatible=True,
                                   checks=(check,), environment=storage.environment_id())

    monkeypatch.setattr(storage, "qualify_configuration", controlled)
    store.run_batch(run)
    batch = store.batch(run)
    assert batch["status"] == "failed" and batch["failure_code"] == "CATALOG_QUALIFICATION_RESERVATION_MISMATCH"
    assert not batch["reports"] and not store.snapshot().cards
    assert (batch["started_evaluations"], batch["charged_unknown"], batch["reserved_active"], batch["unused"]) == (7, 2, 0, 491)


def test_m05_corrupt_numeric_snapshot_never_dispatches(store, monkeypatch):
    gwo = "mealpy:swarm_based.GWO:OriginalGWO"
    config_id = store.list_configurations(implementation_id=gwo)["items"][0]["config_id"]
    assert _qualify(store, [config_id], "numeric-base", monkeypatch)["status"] == "completed"
    run, _ = store.reserve_batch([config_id], max_seconds=10, idempotency_key="numeric", scope="budget_horizon.v1")
    with store._connect(write=True) as conn:
        snapshot = json.loads(conn.execute(
            "SELECT numeric_policy_snapshot FROM qualification_runs WHERE qualification_id=?", (run,),
        ).fetchone()[0])
        snapshot["base_configurations"][config_id]["parameters"][0]["value"] = 199
        conn.execute("UPDATE qualification_runs SET numeric_policy_snapshot=? WHERE qualification_id=?",
                     (json.dumps(snapshot), run))

    def forbidden(*args, **kwargs):
        pytest.fail("the changed snapshot must not reach the qualification driver")

    monkeypatch.setattr(storage, "qualify_numeric_policy", forbidden)
    store.run_batch(run)
    batch = store.batch(run)
    assert batch["status"] == "failed" and batch["failure_code"] == "CATALOG_QUALIFICATION_RESERVATION_MISMATCH"
    assert not batch["reports"] and batch["reserved_evaluations"] == batch["started_evaluations"] == 0


@pytest.fixture
def old_v5(store, monkeypatch):
    _qualify(store, [DE30], "legacy-default", monkeypatch)
    old = store.snapshot()
    store.set_availability(DE, config_id=DE30, expected_disabled=False, disabled=True)
    with store._connect(write=True) as conn:
        for name in ("registered", "disabled"):
            conn.execute(f"ALTER TABLE solver_configurations DROP COLUMN {name}")
        for name in ("base_environment", "binding_hash", "failure_code"):
            conn.execute(f"ALTER TABLE qualification_runs DROP COLUMN {name}")
        conn.execute("PRAGMA user_version=5")
    return store, old


def test_m15_v5_migration_preserves_default_history_idempotency_and_backup(old_v5):
    store, old = old_v5
    with pytest.raises(MigrationError, match="MIGRATION_REQUIRED"):
        Repository(store.db_path.parent)
    repo = Repository(store.db_path.parent, allow_upgrade=True)
    with repo.connect() as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    assert store.get_snapshot(old.catalog_hash) == old
    assert not store.snapshot().cards
    assert store.reserve_batch([DE30], max_seconds=10, idempotency_key="legacy-default")[1] is False
    store.set_availability(DE, config_id=DE30, expected_disabled=True, disabled=False)
    assert store.snapshot() == old
    (backup,) = list((store.db_path.parent / "backups").glob("state-v5-*.sqlite3"))
    with sqlite3.connect(backup) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
        assert "registered" not in {r[1] for r in conn.execute("PRAGMA table_info(solver_configurations)")}
    Repository(store.db_path.parent, allow_upgrade=True)
    assert list(backup.parent.glob("state-v5-*.sqlite3")) == [backup]


def test_m15_rollback_and_active_agent_guard(old_v5, monkeypatch):
    store, _ = old_v5
    with store._connect(write=True) as conn:
        conn.execute("INSERT INTO agent_jobs VALUES ('p1-agent','waiting_review','{}')")
    with pytest.raises(MigrationError, match="MIGRATION_PENDING_V5.*pending agent records: 1"):
        Repository(store.db_path.parent, allow_upgrade=True)
    assert not (store.db_path.parent / "backups").exists()
    with store._connect(write=True) as conn:
        conn.execute("UPDATE agent_jobs SET status='completed'")
    install = migrations.install_v6_features

    def interrupted(conn):
        install(conn)
        raise MigrationError("synthetic rollback")

    monkeypatch.setattr(migrations, "install_v6_features", interrupted)
    with pytest.raises(MigrationError, match="synthetic rollback"):
        Repository(store.db_path.parent, allow_upgrade=True)
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 5
        assert "registered" not in {r[1] for r in conn.execute("PRAGMA table_info(solver_configurations)")}
        assert conn.execute("SELECT status FROM agent_jobs WHERE id='p1-agent'").fetchone()[0] == "completed"
    assert len(list((Path(store.db_path).parent / "backups").glob("state-v5-*.sqlite3"))) == 1
