"""SQLite storage for discovered classes, immutable snapshots and qualification."""

from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from copy import deepcopy
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from uuid import uuid4

import psutil
from pydantic import ValidationError

from p_mc_optimizer.application.errors import ApiError
from p_mc_optimizer.catalog.adapter import current_library_version, discover, environment_id
from p_mc_optimizer.catalog.models import (
    ADAPTER_VERSION, CatalogSnapshot, ImplementationRecord, QualificationCheck, QualificationReport,
    SolverCardV2, SolverConfiguration, cards_hash, canonical_json, digest,
)
from p_mc_optimizer.catalog.qualification import (
    QUALIFICATION_CASES, QUALIFICATION_FE_PER_CHECK, QUALIFICATION_FE_PER_CONFIG,
    NUMERIC_POLICY_FE_PER_CONFIG, numeric_check_matrix,
    qualify_configuration, qualify_numeric_policy,
)
from p_mc_optimizer.catalog.registration import registered_configuration
from p_mc_optimizer.domain.models import DomainError

NUMERIC_POLICY_QUALIFICATION_SCHEMA = """
CREATE TABLE numeric_policy_qualification_reports (
    qualification_id TEXT NOT NULL REFERENCES qualification_runs(qualification_id),
    config_id TEXT NOT NULL REFERENCES solver_configurations(config_id),
    policy_hash TEXT NOT NULL,
    environment TEXT NOT NULL,
    report_hash TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(qualification_id,config_id)
);
CREATE INDEX numeric_policy_reports_lookup_idx
    ON numeric_policy_qualification_reports(config_id,policy_hash,environment,created_at);
"""

CATALOG_SCHEMA = """
CREATE TABLE implementation_records (
    implementation_id TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    present INTEGER NOT NULL CHECK (present IN (0,1)),
    disabled INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0,1))
);
CREATE TABLE solver_configurations (
    config_id TEXT PRIMARY KEY,
    implementation_id TEXT NOT NULL REFERENCES implementation_records(implementation_id),
    payload TEXT NOT NULL,
    registered INTEGER NOT NULL DEFAULT 0 CHECK (registered IN (0,1)),
    disabled INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0,1))
);
CREATE TABLE qualification_runs (
    qualification_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    request_hash TEXT NOT NULL,
    config_ids TEXT NOT NULL,
    max_evaluations INTEGER NOT NULL,
    max_seconds INTEGER NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('running','completed','failed','timed_out','cancelled','interrupted')),
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK (cancel_requested IN (0,1)),
    owner_pid INTEGER NOT NULL,
    owner_started REAL NOT NULL,
    created_at TEXT NOT NULL,
    finished_at TEXT,
    scope TEXT NOT NULL DEFAULT 'base' CHECK(scope IN ('base','budget_horizon.v1')),
    numeric_policy_snapshot TEXT,
    base_environment TEXT,
    binding_hash TEXT,
    failure_code TEXT
);
CREATE TABLE qualification_checks (
    qualification_id TEXT NOT NULL REFERENCES qualification_runs(qualification_id),
    config_id TEXT NOT NULL REFERENCES solver_configurations(config_id),
    check_id TEXT NOT NULL,
    reserved_evaluations INTEGER NOT NULL,
    result TEXT,
    PRIMARY KEY(qualification_id, config_id, check_id)
);
CREATE TABLE qualification_reports (
    qualification_id TEXT NOT NULL REFERENCES qualification_runs(qualification_id),
    config_id TEXT NOT NULL REFERENCES solver_configurations(config_id),
    environment TEXT NOT NULL,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(qualification_id, config_id)
);
CREATE INDEX qualification_reports_config_idx ON qualification_reports(config_id,environment,created_at);
""" + NUMERIC_POLICY_QUALIFICATION_SCHEMA + """
CREATE TABLE catalog_snapshots (
    catalog_hash TEXT PRIMARY KEY,
    payload TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""

MAX_QUALIFICATION_CONFIGS = 8
MAX_QUALIFICATION_SECONDS = 300
RESERVATION_BINDING_VERSION = "1.0"


def _now() -> str:
    return datetime.now(UTC).isoformat()


class CatalogStore:
    def __init__(self, db_path: Path | str, *, artifact_root: Path | str | None = None):
        self.db_path = Path(db_path)
        self.artifact_root = Path(artifact_root) if artifact_root is not None else self.db_path.parent / "catalog-artifacts"

    @contextmanager
    def _connect(self, *, write=False):
        connection = sqlite3.connect(self.db_path, timeout=10)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        try:
            with connection:
                if write:
                    connection.execute("BEGIN IMMEDIATE")
                yield connection
        finally:
            connection.close()

    def discover(self) -> dict:
        records = discover()
        with self._connect(write=True) as connection:
            connection.execute("UPDATE implementation_records SET present=0")
            connection.executemany(
                """INSERT INTO implementation_records(implementation_id,payload,present)
                   VALUES(?,?,1) ON CONFLICT(implementation_id) DO UPDATE SET payload=excluded.payload,present=1""",
                ((record.implementation_id, record.model_dump_json()) for record in records),
            )
            for record in records:
                if record.configuration is not None:
                    self._save_configuration(connection, record.configuration, explicit=False)
        result = self.list_implementations(limit=1)
        result.pop("items")
        result.update(discovered_count=len(records), library_version=records[0].library_version if records else None)
        return result

    @staticmethod
    def _configuration_error():
        return ApiError(409, "CATALOG_CONFIGURATION_MISMATCH", "هویت پیکربندی ذخیره‌شده با محتوای آن یکسان نیست.")

    @classmethod
    def _decode_configuration(cls, row):
        try:
            configuration = SolverConfiguration.model_validate_json(row["payload"])
        except ValidationError as exc:
            raise cls._configuration_error() from exc
        if configuration.config_id != row["config_id"] or configuration.implementation_id != row["implementation_id"]:
            raise cls._configuration_error()
        return configuration

    @classmethod
    def _save_configuration(cls, connection, configuration, *, explicit):
        config_id = configuration.config_id
        previous = connection.execute(
            "SELECT * FROM solver_configurations WHERE config_id=?", (config_id,),
        ).fetchone()
        if previous is None:
            connection.execute(
                """INSERT INTO solver_configurations(config_id,implementation_id,payload,registered)
                   VALUES(?,?,?,?)""",
                (config_id, configuration.implementation_id, configuration.model_dump_json(), int(explicit)),
            )
        elif cls._decode_configuration(previous) != configuration:
            raise cls._configuration_error()
        elif explicit and not previous["registered"]:
            connection.execute("UPDATE solver_configurations SET registered=1 WHERE config_id=?", (config_id,))

    def register_configuration(self, implementation_id, overrides) -> dict:
        with self._connect(write=True) as connection:
            row = connection.execute(
                "SELECT payload,disabled FROM implementation_records WHERE implementation_id=? AND present=1",
                (implementation_id,),
            ).fetchone()
            if row is None:
                raise ApiError(404, "IMPLEMENTATION_NOT_FOUND", "روش در کاتالوگ فعلی پیدا نشد.")
            record = ImplementationRecord.model_validate_json(row["payload"])
            try:
                config = registered_configuration(implementation_id, overrides)
            except DomainError as exc:
                raise ApiError(422, exc.code, str(exc)) from exc
            if record.implementation_id != implementation_id or record.library_version != config.library_version:
                raise self._configuration_error()
            self._save_configuration(connection, config, explicit=True)
            _, reports = self._inventory(connection)
            disabled = connection.execute(
                "SELECT disabled FROM solver_configurations WHERE config_id=?", (config.config_id,),
            ).fetchone()["disabled"]
            return self._configuration_item(record, config, bool(row["disabled"]), bool(disabled), reports)

    def _inventory(self, connection):
        rows = connection.execute(
            "SELECT implementation_id,payload,disabled FROM implementation_records WHERE present=1 ORDER BY implementation_id"
        ).fetchall()
        reports = {}
        reviewed = set()
        current_environment = environment_id()
        for row in connection.execute(
            """SELECT p.config_id,p.payload,p.environment,r.*
               FROM qualification_reports p JOIN qualification_runs r USING(qualification_id)
               WHERE (p.environment=? OR r.base_environment=?) AND r.status IN ('completed','timed_out')
               AND r.cancel_requested=0 ORDER BY p.created_at DESC,p.qualification_id DESC""",
            (current_environment, current_environment),
        ):
            config_id = row["config_id"]
            if config_id in reviewed:
                continue
            try:
                report = QualificationReport.model_validate_json(row["payload"])
                reserved_ids, _ = self._bound_reservation(row, "base", allow_legacy=True)
                if (report.config_id != config_id or config_id not in reserved_ids
                        or report.environment != row["environment"] or report.environment != current_environment
                        or row["base_environment"] not in (None, report.environment)):
                    raise self._bad_reservation()
                self._validate_check_ledger(connection, row["qualification_id"], config_id, report.status,
                                            report.pilot_500_compatible, report.checks)
            except (ApiError, ValueError, TypeError, KeyError):
                reviewed.add(config_id)
                continue
            if report.status != "cancelled":
                reviewed.add(config_id)
                reports[config_id] = report
        inventory = []
        for row in rows:
            record = ImplementationRecord.model_validate_json(row["payload"])
            if (record.implementation_id != row["implementation_id"]
                    or record.configuration is not None and record.configuration.implementation_id != record.implementation_id):
                raise self._configuration_error()
            inventory.append((record, bool(row["disabled"])))
        return inventory, reports

    def _configured_inventory(self, connection, inventory):
        present = {record.implementation_id: (record, disabled) for record, disabled in inventory}
        defaults = {record.configuration.config_id: record.configuration for record, _ in inventory
                    if record.configuration is not None}
        seen = set()
        configured = []
        for row in connection.execute(
            """SELECT c.* FROM solver_configurations c JOIN implementation_records i USING(implementation_id)
               WHERE i.present=1 ORDER BY c.implementation_id,c.config_id""",
        ):
            config_id = row["config_id"]
            if not row["registered"] and config_id not in defaults:
                continue
            config = self._decode_configuration(row)
            if config_id in defaults and defaults[config_id] != config:
                raise self._configuration_error()
            record, disabled = present[config.implementation_id]
            seen.add(config_id)
            configured.append((record, config, disabled, bool(row["disabled"])))
        if not defaults.keys() <= seen:
            raise self._configuration_error()
        return configured

    @staticmethod
    def _current_configuration(record, config, library_version):
        return (record.library_version == config.library_version == library_version
                and config.adapter_version == ADAPTER_VERSION)

    def _latest_cards(self, configured, reports):
        cards = []
        library_version = current_library_version()
        for row, config, implementation_disabled, disabled in configured:
            report = reports.get(config.config_id)
            if (
                implementation_disabled or disabled or report is None or report.status != "qualified"
                or not self._current_configuration(row, config, library_version)
            ):
                continue
            cards.append(SolverCardV2(
                implementation_id=row.implementation_id, config_id=config.config_id, family_id=row.family_id,
                library_version=config.library_version, adapter_version=config.adapter_version,
                seed_identity=row.seed_identity, configuration=config, qualified_report=report,
                pilot_500_compatible=report.pilot_500_compatible,
            ))
        return tuple(cards)

    @staticmethod
    def _persist_snapshot(connection, cards: tuple[SolverCardV2, ...]) -> CatalogSnapshot:
        snapshot = CatalogSnapshot(catalog_hash=cards_hash(cards), cards=cards)
        connection.execute(
            "INSERT OR IGNORE INTO catalog_snapshots(catalog_hash,payload,created_at) VALUES(?,?,?)",
            (snapshot.catalog_hash, snapshot.model_dump_json(), _now()),
        )
        return snapshot

    def snapshot(self) -> CatalogSnapshot:
        return self.snapshot_with_defaults()[0]

    def _execution_catalog(self, connection):
        inventory, reports = self._inventory(connection)
        cards = self._latest_cards(self._configured_inventory(connection, inventory), reports)
        library = current_library_version()
        defaults = {row.implementation_id: row.configuration.config_id for row, _ in inventory
                    if row.configuration is not None and self._current_configuration(row, row.configuration, library)}
        return CatalogSnapshot(catalog_hash=cards_hash(cards), cards=cards), defaults

    def read_execution_catalog(self, connection=None) -> tuple[CatalogSnapshot, dict[str, str]]:
        """Read current eligible cards and defaults without persisting or nesting a write."""
        if connection is not None:
            return self._execution_catalog(connection)
        with self._connect() as owned:
            owned.execute("BEGIN")
            return self._execution_catalog(owned)

    def snapshot_with_defaults(self) -> tuple[CatalogSnapshot, dict[str, str]]:
        with self._connect(write=True) as connection:
            snapshot, defaults = self._execution_catalog(connection)
            return self._persist_snapshot(connection, snapshot.cards), defaults

    def get_snapshot(self, catalog_hash: str) -> CatalogSnapshot:
        with self._connect() as connection:
            row = connection.execute(
                "SELECT payload FROM catalog_snapshots WHERE catalog_hash=?", (catalog_hash,),
            ).fetchone()
        if row is None:
            raise DomainError("CATALOG_SNAPSHOT_NOT_FOUND", "نسخهٔ کاتالوگ انتخاب‌شده پیدا نشد.")
        return CatalogSnapshot.model_validate_json(row["payload"])

    def numeric_execution_snapshot(self, catalog_snapshot: CatalogSnapshot) -> dict:
        from p_mc_optimizer.catalog.budget_policy import (
            ALLOWLIST, POLICY_DEFINITION, POLICY_HASH, numeric_runtime_fingerprint, numeric_runtime_fingerprint_hash,
        )

        fingerprint = numeric_runtime_fingerprint()
        fingerprint_hash = numeric_runtime_fingerprint_hash()
        certificates, exclusions, base_reports = {}, [], {}
        with self._connect() as connection:
            connection.execute("BEGIN")
            for card in catalog_snapshot.cards:
                report = card.qualified_report.model_dump(mode="json")
                base_reports[card.config_id] = {"report_hash": digest(report), "report": report}
                if card.implementation_id not in ALLOWLIST:
                    continue
                rows = connection.execute(
                    """SELECT p.payload,p.report_hash,p.created_at AS report_created_at,
                              p.policy_hash AS report_policy_hash,p.environment AS report_environment,r.*
                       FROM numeric_policy_qualification_reports p
                       JOIN qualification_runs r USING(qualification_id)
                       WHERE p.config_id=? AND (
                         (p.policy_hash=? AND p.environment=?)
                         OR CASE WHEN json_valid(r.numeric_policy_snapshot)
                              THEN json_extract(r.numeric_policy_snapshot, '$.policy_hash')=?
                               AND json_extract(r.numeric_policy_snapshot, '$.numeric_runtime_fingerprint_sha256')=?
                              ELSE 0 END
                         )
                         AND r.status IN ('completed','timed_out') AND r.cancel_requested=0
                       ORDER BY p.created_at DESC,p.qualification_id DESC""",
                    (card.config_id, POLICY_HASH, fingerprint_hash, POLICY_HASH, fingerprint_hash),
                )
                if fingerprint["mealpy_version"] != POLICY_DEFINITION["library_version"]:
                    code = "NUMERIC_POLICY_ENVIRONMENT_MISMATCH"
                else:
                    certificate = self._latest_numeric_certificate(connection, card, rows)
                    if certificate is not None:
                        certificates[card.config_id] = certificate
                        continue
                    code = "NUMERIC_POLICY_QUALIFICATION_REQUIRED"
                exclusions.append({"base_config_id": card.config_id, "implementation_id": card.implementation_id,
                                   "error_code": code})
        return {"schema_version": "1.0", "policy_id": "budget_horizon.v1", "policy_definition": deepcopy(POLICY_DEFINITION),
                "policy_hash": POLICY_HASH, "numeric_runtime_fingerprint": fingerprint,
                "numeric_runtime_fingerprint_sha256": fingerprint_hash, "certificates": certificates,
                "base_qualification_reports": base_reports, "exclusions": exclusions}

    def _latest_numeric_certificate(self, connection, card, rows):
        for row in rows:
            try:
                configs, snapshot = self._reserved_configurations(
                    connection, row, expected_scope="budget_horizon.v1", allow_legacy=True,
                )
                payload = json.loads(row["payload"])
                if (card.configuration not in configs or row["report_hash"] != digest(payload)
                        or row["report_policy_hash"] != snapshot["policy_hash"]
                        or row["report_environment"] != snapshot["numeric_runtime_fingerprint_sha256"]
                        or row["report_created_at"] != payload["created_at_utc"]):
                    raise self._bad_reservation()
                self._validate_qualification_report(
                    connection, row["qualification_id"], card.configuration, payload, snapshot, None,
                )
            except (ApiError, DomainError, KeyError, TypeError, ValueError):
                # Corrupt newest evidence cannot restore an older permission.
                return None
            if payload["status"] != "cancelled":
                if payload["status"] == "qualified":
                    return {"certificate_hash": row["report_hash"], "certificate": payload}
                return None
        return None

    def _numeric_batch_snapshot(self, configs, base_reports):
        from p_mc_optimizer.catalog.budget_policy import (
            ALLOWLIST, POLICY_DEFINITION, POLICY_HASH, numeric_runtime_fingerprint, numeric_runtime_fingerprint_hash,
        )

        if len(configs) > 2 or any(config.implementation_id not in ALLOWLIST for config in configs):
            raise ApiError(422, "CATALOG_QUALIFICATION_INVALID", "این آزمون فقط دو پیکربندی GWO و WOA را می‌پذیرد.")
        if any(config.config_id not in base_reports or base_reports[config.config_id].status != "qualified" for config in configs):
            raise ApiError(422, "NUMERIC_POLICY_QUALIFICATION_REQUIRED", "ابتدا سازگاری پایهٔ پیکربندی را تأیید کنید.")
        fingerprint = numeric_runtime_fingerprint()
        if fingerprint["mealpy_version"] != POLICY_DEFINITION["library_version"]:
            raise ApiError(409, "NUMERIC_POLICY_ENVIRONMENT_MISMATCH", "نسخهٔ کتابخانه با سیاست عددی یکسان نیست.")
        return {"schema_version": "1.0", "policy_id": "budget_horizon.v1", "policy_definition": deepcopy(POLICY_DEFINITION),
                "policy_hash": POLICY_HASH, "numeric_runtime_fingerprint": fingerprint,
                "numeric_runtime_fingerprint_sha256": numeric_runtime_fingerprint_hash(),
                "base_configurations": {config.config_id: config.model_dump(mode="json") for config in configs},
                "base_qualification_reports": {config.config_id: {
                    "report_hash": digest(base_reports[config.config_id].model_dump(mode="json")),
                    "report": base_reports[config.config_id].model_dump(mode="json"),
                } for config in configs},
                "qualification_profile_id": "budget_horizon_checks.v1", "check_matrix": numeric_check_matrix(),
                "reservation_binding_version": RESERVATION_BINDING_VERSION}

    def list_implementations(
        self, *, limit: int = 100, offset: int = 0, family: str | None = None,
        status: str | None = None, query: str = "", pilot_500_compatible: bool | None = None,
    ) -> dict:
        with self._connect(write=True) as connection:
            inventory, reports = self._inventory(connection)
            configured = self._configured_inventory(connection, inventory)
            snapshot = self._persist_snapshot(connection, self._latest_cards(configured, reports))
        disabled_configs = {config.config_id for _, config, _, disabled in configured if disabled}
        numeric = self.numeric_execution_snapshot(snapshot)
        numeric_exclusions = {row["base_config_id"]: row["error_code"] for row in numeric["exclusions"]}
        items, suggested, counts = [], [], {
            "discovered": 0, "needs_configuration": 0, "qualified": 0, "rejected": 0, "disabled": 0,
        }
        library_version = current_library_version()
        for row, disabled in inventory:
            config_id = row.configuration.config_id if row.configuration else None
            report = reports.get(config_id)
            version_mismatch = row.library_version != library_version or (
                row.configuration is not None and row.configuration.adapter_version != ADAPTER_VERSION
            )
            if version_mismatch:
                state = "needs_configuration"
            elif disabled or config_id in disabled_configs:
                state = "disabled"
            elif report:
                state = report.status
            elif not config_id:
                state = "needs_configuration"
            else:
                state = "discovered"
            counts[state] += 1
            data = row.model_dump(mode="json") | {
                "status": state, "config_id": config_id,
                "qualification": report.model_dump(mode="json") if report else None,
                "budget_policy_qualification": numeric["certificates"].get(config_id),
                "budget_policy_status": "qualified" if config_id in numeric["certificates"] else (
                    numeric_exclusions.get(config_id, "not_applicable")
                ),
                "reason": "SOLVER_CONFIGURATION_MISMATCH" if version_mismatch else (
                    row.reason if report is None or report.status == "qualified" else "QUALIFICATION_FAILED"
                ),
            }
            if row.suggested and config_id is not None and state not in ("disabled", "needs_configuration"):
                suggested.append({key: data[key] for key in (
                    "implementation_id", "class_name", "config_id", "status", "budget_policy_status",
                )})
            if (
                (family is None or row.family_id == family)
                and (status is None or status == state)
                and query.casefold() in row.implementation_id.casefold()
                and (pilot_500_compatible is None or pilot_500_compatible == (
                    state == "qualified" and report.pilot_500_compatible
                ))
            ):
                items.append(data)
        return {
            "schema_version": "2.0", "items": items[offset:offset + limit], "total": len(items),
            "counts": counts, "discovered_count": len(inventory),
            "qualified_count": len({card.implementation_id for card in snapshot.cards}),
            "qualified_configuration_count": len(snapshot.cards),
            "family_ids": sorted({row.family_id for row, _ in inventory}), "catalog_hash": snapshot.catalog_hash,
            "suggested_configurations": suggested,
            "qualification_fe_per_config": QUALIFICATION_FE_PER_CONFIG,
            "budget_policy_fe_per_config": NUMERIC_POLICY_FE_PER_CONFIG,
        }

    def _configuration_item(self, record, config, implementation_disabled, disabled, reports, *, library=None):
        report = reports.get(config.config_id)
        current = self._current_configuration(record, config, library or current_library_version())
        if not current:
            status, reason = "needs_configuration", "SOLVER_CONFIGURATION_MISMATCH"
        elif disabled or implementation_disabled:
            status, reason = "disabled", "CATALOG_CONFIGURATION_DISABLED"
        elif report is None:
            status, reason = "discovered", "CATALOG_QUALIFICATION_REQUIRED"
        elif report.status == "rejected":
            status, reason = "rejected", "QUALIFICATION_FAILED"
        else:
            status, reason = "qualified", None
        return {
            "schema_version": "2.0", "implementation_id": record.implementation_id, "config_id": config.config_id,
            "class_name": record.class_name, "family_id": record.family_id, "seed_identity": record.seed_identity,
            "configuration": config.model_dump(mode="json"), "disabled": disabled,
            "implementation_disabled": implementation_disabled, "status": status, "reason": reason,
            "is_default": bool(record.configuration and record.configuration.config_id == config.config_id),
            "qualification": report.model_dump(mode="json") if report else None,
            "pilot_500_compatible": report.pilot_500_compatible if report else None,
        }

    def list_configurations(self, *, limit=100, offset=0, implementation_id=None, status=None, query="") -> dict:
        with self._connect() as connection:
            connection.execute("BEGIN")
            inventory, reports = self._inventory(connection)
            configured = self._configured_inventory(connection, inventory)
            cards = self._latest_cards(configured, reports)
        snapshot = CatalogSnapshot(catalog_hash=cards_hash(cards), cards=cards)
        numeric = self.numeric_execution_snapshot(snapshot)
        exclusions = {item["base_config_id"]: item["error_code"] for item in numeric["exclusions"]}
        library = current_library_version()
        needle = query.casefold()
        items = []
        for record, config, implementation_disabled, disabled in configured:
            if implementation_id is not None and implementation_id != record.implementation_id:
                continue
            if not any(needle in value.casefold() for value in (record.implementation_id, config.config_id)):
                continue
            item = self._configuration_item(record, config, implementation_disabled, disabled, reports, library=library)
            if status is not None and item["status"] != status:
                continue
            certificate = numeric["certificates"].get(config.config_id)
            item.update(budget_policy_qualification=certificate, budget_policy_status=(
                "qualified" if certificate else exclusions.get(config.config_id, "not_applicable")
            ))
            items.append(item)
        stop = None if limit is None else offset + limit
        return {
            "schema_version": "2.0", "items": items[offset:stop], "total": len(items),
            "catalog_hash": snapshot.catalog_hash,
            "qualified_count": len({card.implementation_id for card in cards}),
            "qualified_configuration_count": len(cards),
            "qualification_fe_per_config": QUALIFICATION_FE_PER_CONFIG,
            "budget_policy_fe_per_config": NUMERIC_POLICY_FE_PER_CONFIG,
        }

    def set_configuration_availability(self, config_id, *, expected_disabled, disabled) -> dict:
        with self._connect(write=True) as connection:
            inventory, _ = self._inventory(connection)
            match = next((item for item in self._configured_inventory(connection, inventory)
                          if item[1].config_id == config_id), None)
            if match is None:
                raise ApiError(404, "CATALOG_CONFIGURATION_NOT_FOUND", "پیکربندی در کاتالوگ فعلی پیدا نشد.")
            record, config, _, was_disabled = match
            if was_disabled != disabled:
                if was_disabled != expected_disabled:
                    raise ApiError(409, "CATALOG_CONFIGURATION_CHANGED", "وضعیت پیکربندی تغییر کرده است.")
                connection.execute("UPDATE solver_configurations SET disabled=? WHERE config_id=?", (int(disabled), config_id))
            snapshot, _ = self._execution_catalog(connection)
            self._persist_snapshot(connection, snapshot.cards)
        return {"implementation_id": record.implementation_id, "config_id": config.config_id,
                "disabled": disabled, "catalog_hash": snapshot.catalog_hash}

    def set_availability(
        self, implementation_id: str, *, config_id: str, expected_disabled: bool, disabled: bool,
    ) -> dict:
        with self._connect(write=True) as connection:
            row = connection.execute(
                "SELECT payload,disabled FROM implementation_records WHERE implementation_id=? AND present=1",
                (implementation_id,),
            ).fetchone()
            if row is None:
                raise ApiError(404, "IMPLEMENTATION_NOT_FOUND", "روش در کاتالوگ فعلی پیدا نشد.")
            record = ImplementationRecord.model_validate_json(row["payload"])
            if record.configuration is None or record.configuration.config_id != config_id:
                raise ApiError(409, "CATALOG_CONFIGURATION_CHANGED", "پیکربندی روش تغییر کرده است. کاتالوگ را بازخوانی کنید.")
            if bool(row["disabled"]) != disabled:
                if bool(row["disabled"]) != expected_disabled:
                    raise ApiError(409, "CATALOG_CONFIGURATION_CHANGED", "وضعیت روش تغییر کرده است. کاتالوگ را بازخوانی کنید.")
                connection.execute(
                    "UPDATE implementation_records SET disabled=? WHERE implementation_id=?",
                    (int(disabled), implementation_id),
                )
            snapshot, _ = self._execution_catalog(connection)
            self._persist_snapshot(connection, snapshot.cards)
        return {"implementation_id": implementation_id, "disabled": disabled, "catalog_hash": snapshot.catalog_hash}

    @staticmethod
    def _reconcile(connection):
        for row in connection.execute("SELECT * FROM qualification_runs WHERE status='running'"):
            try:
                alive = psutil.Process(row["owner_pid"]).create_time() == row["owner_started"]
            except (psutil.NoSuchProcess, psutil.ZombieProcess):
                alive = False
            except psutil.AccessDenied:
                alive = True
            if not alive:
                connection.execute(
                    "UPDATE qualification_runs SET status='interrupted',finished_at=? WHERE qualification_id=?",
                    (_now(), row["qualification_id"]),
                )

    def qualification_ledger(self) -> dict:
        """Read prior charges and unresolved reservations atomically.

        catalog_hash covers qualified cards only. Changes to disabled, rejected
        or still unqualified options also invalidate a multi-page preview.
        """
        with self._connect(write=True) as connection:
            self._reconcile(connection)
            records = [tuple(row) for row in connection.execute(
                "SELECT implementation_id,payload,present,disabled FROM implementation_records ORDER BY implementation_id"
            )]
            configs = [tuple(row) for row in connection.execute(
                "SELECT config_id,implementation_id,payload,disabled,registered FROM solver_configurations ORDER BY config_id"
            )]
            checks = {}
            for row in connection.execute("SELECT * FROM qualification_checks ORDER BY rowid"):
                checks.setdefault(row["qualification_id"], []).append(row)
            batches = {}
            for row in connection.execute("SELECT * FROM qualification_runs ORDER BY created_at,qualification_id"):
                status = row["status"]
                usage = {config_id: {"started_evaluations": 0, "charged_unknown": 0}
                         for config_id in json.loads(row["config_ids"])}
                for check in checks.get(row["qualification_id"], []):
                    item = usage[check["config_id"]]
                    if check["result"]:
                        result = QualificationCheck.model_validate_json(check["result"])
                        item["started_evaluations"] += result.started_evaluations
                        item["charged_unknown"] += result.charged_unknown
                    elif status != "running":
                        item["charged_unknown"] += check["reserved_evaluations"]
                remaining = row["max_evaluations"] - sum(sum(item.values()) for item in usage.values())
                if remaining < 0:
                    raise self._bad_reservation()
                batches[digest(row["idempotency_key"])] = {
                    **{key: row[key] for key in ("qualification_id", "scope", "status", "max_seconds",
                                                 "max_evaluations", "failure_code", "cancel_requested")},
                    "config_usage": usage,
                    "reserved_active": remaining if status == "running" else 0,
                }
            return {"revision": digest([records, configs, batches]), "batches": batches}

    def reserve_batch(self, config_ids: list[str], *, max_seconds: int, idempotency_key: str,
                      scope: str = "base") -> tuple[str, bool]:
        if (
            not 1 <= len(config_ids) <= MAX_QUALIFICATION_CONFIGS
            or len(config_ids) != len(set(config_ids))
            or not 1 <= max_seconds <= MAX_QUALIFICATION_SECONDS
            or not 1 <= len(idempotency_key) <= 200
            or scope not in {"base", "budget_horizon.v1"}
        ):
            raise ApiError(422, "CATALOG_QUALIFICATION_INVALID", "تعداد روش‌ها یا سقف زمان آزمون معتبر نیست.")
        config_ids = sorted(config_ids)
        with self._connect(write=True) as connection:
            self._reconcile(connection)
            previous = connection.execute(
                "SELECT * FROM qualification_runs WHERE idempotency_key=?",
                (idempotency_key,),
            ).fetchone()
            if previous is not None:
                frozen = json.loads(previous["numeric_policy_snapshot"] or "null")
                request_hash = self._qualification_request_hash(config_ids, max_seconds, scope, frozen)
                if (previous["scope"] != scope or json.loads(previous["config_ids"]) != config_ids
                        or previous["max_seconds"] != max_seconds or previous["request_hash"] != request_hash):
                    raise ApiError(409, "IDEMPOTENCY_CONFLICT", "مشخصات آزمون با درخواست قبلی مطابقت ندارد.")
                return previous["qualification_id"], False
            if connection.execute("SELECT 1 FROM qualification_runs WHERE status='running'").fetchone():
                raise ApiError(409, "CATALOG_QUALIFICATION_RUNNING", "یک آزمون سازگاری در حال اجراست.")
            inventory, base_reports = self._inventory(connection)
            configured = self._configured_inventory(connection, inventory)
            library_version = current_library_version()
            available = {
                config.config_id: config for row, config, implementation_disabled, disabled in configured
                if not implementation_disabled and not disabled
                and self._current_configuration(row, config, library_version)
            }
            if not set(config_ids) <= available.keys():
                raise ApiError(422, "CATALOG_QUALIFICATION_INVALID", "پیکربندی برای آزمون در کاتالوگ فعلی موجود نیست.")
            configs = [available[config_id] for config_id in config_ids]
            snapshot = self._numeric_batch_snapshot(configs, base_reports) if scope != "base" else None
            base_environment = environment_id() if scope == "base" else None
            request_hash = self._qualification_request_hash(config_ids, max_seconds, scope, snapshot)
            binding_hash = digest([request_hash, base_environment, snapshot])
            qualification_id = str(uuid4())
            connection.execute(
                """INSERT INTO qualification_runs(qualification_id,idempotency_key,request_hash,config_ids,max_evaluations,
                   max_seconds,status,owner_pid,owner_started,created_at,scope,numeric_policy_snapshot,base_environment,binding_hash)
                   VALUES(?,?,?,?,?,?,'running',?,?,?,?,?,?,?)""",
                (qualification_id, idempotency_key, request_hash, canonical_json(config_ids),
                 len(config_ids) * (QUALIFICATION_FE_PER_CONFIG if scope == "base" else NUMERIC_POLICY_FE_PER_CONFIG),
                 max_seconds, os.getpid(), psutil.Process().create_time(), _now(), scope,
                 canonical_json(snapshot) if snapshot else None, base_environment, binding_hash),
            )
            return qualification_id, True

    @staticmethod
    def _qualification_request_hash(config_ids, max_seconds, scope, snapshot):
        if scope == "base":
            return digest([config_ids, max_seconds])
        if snapshot is None:
            raise ApiError(409, "IDEMPOTENCY_CONFLICT", "snapshot آزمون با درخواست قبلی مطابقت ندارد.")
        request = {"scope": scope, "config_ids": config_ids, "max_seconds": max_seconds,
                   "policy_hash": snapshot["policy_hash"],
                   "numeric_runtime_fingerprint_sha256": snapshot["numeric_runtime_fingerprint_sha256"]}
        if "reservation_binding_version" in snapshot:
            if snapshot["reservation_binding_version"] != RESERVATION_BINDING_VERSION:
                raise ApiError(409, "CATALOG_QUALIFICATION_RESERVATION_MISMATCH", "نسخهٔ اتصال رزرو آزمون پشتیبانی نمی‌شود.")
            request["reservation_binding_version"] = RESERVATION_BINDING_VERSION
        return digest(request)

    def _batch_row(self, connection, qualification_id):
        row = connection.execute(
            "SELECT * FROM qualification_runs WHERE qualification_id=?", (qualification_id,),
        ).fetchone()
        if row is None:
            raise ApiError(404, "CATALOG_QUALIFICATION_NOT_FOUND", "آزمون سازگاری پیدا نشد.")
        return row

    def batch(self, qualification_id: str) -> dict:
        with self._connect(write=True) as connection:
            self._reconcile(connection)
            row = self._batch_row(connection, qualification_id)
            report_table = "qualification_reports" if row["scope"] == "base" else "numeric_policy_qualification_reports"
            checks, reports = connection.execute(
                "SELECT * FROM qualification_checks WHERE qualification_id=? ORDER BY rowid", (qualification_id,),
            ).fetchall(), connection.execute(
                f"SELECT * FROM {report_table} WHERE qualification_id=? ORDER BY config_id", (qualification_id,),
            ).fetchall()
        results = [json.loads(check["result"]) for check in checks if check["result"]]
        return {
            "schema_version": "2.0",
            "scope": row["scope"],
            **{key: row[key] for key in ("qualification_id", "status", "max_evaluations", "max_seconds", "created_at", "finished_at")},
            "config_ids": json.loads(row["config_ids"]), "cancel_requested": bool(row["cancel_requested"]),
            "checks_completed": len(results), "started_evaluations": sum(result["started_evaluations"] for result in results),
            "failure_code": row["failure_code"],
            "charged_unknown": sum(result["charged_unknown"] for result in results) + (
                sum(check["reserved_evaluations"] for check in checks if not check["result"])
                if row["status"] in {"interrupted", "failed", "timed_out", "cancelled"} else 0
            ),
            "reports": [json.loads(report["payload"]) for report in reports],
            "report_hashes": {report["config_id"]: report["report_hash"] for report in reports}
                if row["scope"] != "base" else {},
            "reserved_evaluations": sum(check["reserved_evaluations"] for check in checks),
            "reserved_active": sum(check["reserved_evaluations"] for check in checks if not check["result"])
                if row["status"] == "running" else 0,
            "unused": sum(check["reserved_evaluations"] - json.loads(check["result"])["started_evaluations"]
                          - json.loads(check["result"])["charged_unknown"] for check in checks if check["result"]),
        }

    def cancel_batch(self, qualification_id: str) -> dict:
        with self._connect(write=True) as connection:
            self._batch_row(connection, qualification_id)
            connection.execute(
                "UPDATE qualification_runs SET cancel_requested=1 WHERE qualification_id=? AND status='running'",
                (qualification_id,),
            )
        return self.batch(qualification_id)

    @staticmethod
    def _bad_reservation():
        return ApiError(409, "CATALOG_QUALIFICATION_RESERVATION_MISMATCH", "رزرو آزمون با پیکربندی یا مجوز ثبت‌شده مطابقت ندارد.")

    def _bound_reservation(self, run, scope, *, allow_legacy=False):
        config_ids = json.loads(run["config_ids"])
        serialized_snapshot = run["numeric_policy_snapshot"]
        snapshot = json.loads(serialized_snapshot) if serialized_snapshot is not None else None
        expected_per_config = QUALIFICATION_FE_PER_CONFIG if scope == "base" else NUMERIC_POLICY_FE_PER_CONFIG
        if (scope not in {"base", "budget_horizon.v1"} or scope != run["scope"] or not isinstance(config_ids, list)
                or not 1 <= len(config_ids) <= MAX_QUALIFICATION_CONFIGS
                or any(not isinstance(config_id, str) for config_id in config_ids)
                or config_ids != sorted(set(config_ids))
                or run["max_evaluations"] != len(config_ids) * expected_per_config
                or not 1 <= run["max_seconds"] <= MAX_QUALIFICATION_SECONDS
                or (scope == "base" and serialized_snapshot is not None)
                or (scope != "base" and (not isinstance(snapshot, dict) or run["base_environment"] is not None))):
            raise self._bad_reservation()
        request_hash = self._qualification_request_hash(config_ids, run["max_seconds"], scope, snapshot)
        # Migration from v5 did not invent the two new binding fields.
        legacy = (allow_legacy and (snapshot is None or "reservation_binding_version" not in snapshot)
                  and run["binding_hash"] is None and run["base_environment"] is None)
        if request_hash != run["request_hash"] or (
            not legacy and digest([request_hash, run["base_environment"], snapshot]) != run["binding_hash"]
        ):
            raise self._bad_reservation()
        return config_ids, snapshot

    def _reserved_configurations(self, connection, run, *, expected_scope=None, allow_legacy=False):
        scope = expected_scope or run["scope"]
        config_ids, snapshot = self._bound_reservation(run, scope, allow_legacy=allow_legacy)
        configs = []
        current_library = current_library_version()
        for config_id in config_ids:
            row = connection.execute(
                "SELECT * FROM solver_configurations WHERE config_id=?", (config_id,),
            ).fetchone()
            if row is None:
                raise self._bad_reservation()
            config = self._decode_configuration(row)
            if config.library_version != current_library or config.adapter_version != ADAPTER_VERSION:
                raise DomainError("NUMERIC_POLICY_ENVIRONMENT_MISMATCH", "محیط پیکربندی رزروشده تغییر کرده است.")
            configs.append(config)
        if snapshot is None:
            if run["base_environment"] != environment_id() and not (allow_legacy and run["base_environment"] is None):
                raise DomainError("NUMERIC_POLICY_ENVIRONMENT_MISMATCH", "محیط آزمون پایهٔ رزروشده تغییر کرده است.")
            return configs, None
        from p_mc_optimizer.catalog.budget_policy import (
            ALLOWLIST, POLICY_DEFINITION, POLICY_HASH, numeric_runtime_fingerprint, numeric_runtime_fingerprint_hash,
        )

        base_configs = snapshot["base_configurations"]
        reports = snapshot["base_qualification_reports"]
        if (set(base_configs) != set(config_ids) or set(reports) != set(config_ids)
                or snapshot["policy_hash"] != POLICY_HASH or snapshot["policy_definition"] != POLICY_DEFINITION
                or snapshot["policy_id"] != scope or snapshot["qualification_profile_id"] != "budget_horizon_checks.v1"
                or snapshot["check_matrix"] != numeric_check_matrix() or len(configs) > 2
                or any(config.implementation_id not in ALLOWLIST for config in configs)):
            raise self._bad_reservation()
        if (snapshot["numeric_runtime_fingerprint"] != numeric_runtime_fingerprint()
                or snapshot["numeric_runtime_fingerprint_sha256"] != numeric_runtime_fingerprint_hash()):
            raise DomainError("NUMERIC_POLICY_ENVIRONMENT_MISMATCH", "محیط آزمون با snapshot یکسان نیست.")
        for config in configs:
            config_id = config.config_id
            evidence = reports[config_id]
            report = QualificationReport.model_validate_json(canonical_json(evidence["report"]))
            if (base_configs[config_id] != config.model_dump(mode="json") or report.config_id != config_id
                    or report.status != "qualified" or report.environment != environment_id()
                    or evidence["report_hash"] != digest(evidence["report"])):
                raise self._bad_reservation()
            self._validate_passed_checks(report.checks, self._qualification_quota_matrix())
        return configs, snapshot

    @staticmethod
    def _qualification_quota_matrix(snapshot=None):
        if snapshot is None:
            return {name: QUALIFICATION_FE_PER_CHECK for name, *_ in QUALIFICATION_CASES}
        return {entry["check_id"]: entry["evaluation_quota"] for entry in snapshot["check_matrix"]}

    def _validate_passed_checks(self, checks, quotas, *, expected_counts=None):
        if tuple(check.check for check in checks) != tuple(quotas):
            raise self._bad_reservation()
        targets = quotas if expected_counts is None else expected_counts
        if any(check.status != "passed" or check.charged_unknown != 0 or check.history_sha256 is None
               or check.started_evaluations != (1 if check.check == "controlled_failure" else targets[check.check])
               for check in checks):
            raise self._bad_reservation()

    def _validate_check_ledger(self, connection, qualification_id, config_id, status, pilot_compatible, checks,
                               *, config=None, snapshot=None):
        quotas = self._qualification_quota_matrix(snapshot)
        rows = connection.execute(
            """SELECT check_id,reserved_evaluations,result FROM qualification_checks
               WHERE qualification_id=? AND config_id=? ORDER BY rowid""", (qualification_id, config_id),
        ).fetchall()
        if (status not in {"qualified", "rejected", "cancelled"} or pilot_compatible is not (status == "qualified")
                or len(rows) != len(checks)
                or tuple(row["check_id"] for row in rows) != tuple(quotas)[:len(rows)]):
            raise self._bad_reservation()
        for row, check in zip(rows, checks, strict=True):
            if (row["result"] is None or row["check_id"] != check.check
                    or row["reserved_evaluations"] != quotas[check.check]
                    or QualificationCheck.model_validate_json(row["result"]) != check
                    or check.started_evaluations + check.charged_unknown > row["reserved_evaluations"]):
                raise self._bad_reservation()
        if status != "qualified":
            return
        expected = None
        if snapshot is not None:
            from p_mc_optimizer.catalog.budget_policy import derive_effective_configuration

            expected = {
                name: derive_effective_configuration(
                    config, quota, snapshot["policy_definition"], snapshot["policy_hash"],
                    snapshot["numeric_runtime_fingerprint"],
                )["derivation"]["expected_started_without_error"] for name, quota in quotas.items()
            }
            if any(expected[name] != quotas[name] for name in ("sphere_2d", "sphere_2d_replay", "shifted_30d")):
                raise self._bad_reservation()
        self._validate_passed_checks(checks, quotas, expected_counts=expected)

    def _validate_qualification_report(self, connection, qualification_id, config, report, snapshot, base_environment):
        saved = connection.execute("SELECT * FROM solver_configurations WHERE config_id=?", (config.config_id,)).fetchone()
        if saved is None or self._decode_configuration(saved) != config:
            raise self._configuration_error()
        if snapshot is None:
            if (not isinstance(report, QualificationReport) or report.environment != base_environment
                    or report.config_id != config.config_id or environment_id() != base_environment):
                raise self._bad_reservation()
            status, pilot_compatible, checks = report.status, report.pilot_500_compatible, report.checks
        else:
            identity = {
                "schema_version": "1.0", "qualification_id": qualification_id, "base_config_id": config.config_id,
                "implementation_id": config.implementation_id, "policy_id": snapshot["policy_id"],
                "policy_hash": snapshot["policy_hash"], "numeric_runtime_fingerprint": snapshot["numeric_runtime_fingerprint"],
                "numeric_runtime_fingerprint_sha256": snapshot["numeric_runtime_fingerprint_sha256"],
            }
            quota_domain = {"exclusive_minimum": 1 + config.kwargs()["pop_size"], "rule": "Q>1+P"}
            if (not isinstance(report, dict) or any(report.get(key) != val for key, val in identity.items())
                    or report.get("quota_domain") != quota_domain):
                raise self._bad_reservation()
            from p_mc_optimizer.catalog.budget_policy import numeric_runtime_fingerprint_hash

            if numeric_runtime_fingerprint_hash() != snapshot["numeric_runtime_fingerprint_sha256"]:
                raise self._bad_reservation()
            status, pilot_compatible = report["status"], report["pilot_500_compatible"]
            if not isinstance(report["checks"], list):
                raise self._bad_reservation()
            checks = tuple(QualificationCheck.model_validate_json(canonical_json(check)) for check in report["checks"])
        self._validate_check_ledger(connection, qualification_id, config.config_id, status, pilot_compatible, checks,
                                    config=config, snapshot=snapshot)

    def run_batch(self, qualification_id: str) -> None:
        with self._connect() as connection:
            if self._batch_row(connection, qualification_id)["status"] != "running":
                return
        status = "failed"
        failure_code = None

        def cancelled():
            with self._connect() as connection:
                return bool(self._batch_row(connection, qualification_id)["cancel_requested"])

        def bound_run(connection):
            current = self._batch_row(connection, qualification_id)
            fields = ("request_hash", "config_ids", "scope", "numeric_policy_snapshot", "base_environment", "binding_hash")
            if current["status"] != "running" or any(current[field] != row[field] for field in fields):
                raise self._bad_reservation()
            return current

        try:
            with self._connect() as connection:
                connection.execute("BEGIN")
                row = self._batch_row(connection, qualification_id)
                if row["cancel_requested"]:
                    status = "cancelled"
                    return
                configs, snapshot = self._reserved_configurations(connection, row)
            deadline = monotonic() + row["max_seconds"]
            for config in configs:
                if cancelled() or monotonic() >= deadline:
                    break

                def reserve(check_id: str, quota: int):
                    with self._connect(write=True) as connection:
                        run = bound_run(connection)
                        if run["cancel_requested"]:
                            raise ApiError(409, "CATALOG_QUALIFICATION_CANCELLED", "آزمون لغو شد.")
                        if environment_id() != row["base_environment"]:
                            raise self._bad_reservation()
                        connection.execute(
                            """INSERT INTO qualification_checks(qualification_id,config_id,check_id,reserved_evaluations)
                               VALUES(?,?,?,?)""", (qualification_id, config.config_id, check_id, quota),
                        )

                def finish(check: QualificationCheck):
                    with self._connect(write=True) as connection:
                        updated = connection.execute(
                            """UPDATE qualification_checks SET result=? WHERE qualification_id=? AND config_id=?
                               AND check_id=? AND result IS NULL AND reserved_evaluations >= ?""",
                            (check.model_dump_json(), qualification_id, config.config_id, check.check,
                             check.started_evaluations + check.charged_unknown),
                        )
                        if updated.rowcount != 1:
                            raise self._bad_reservation()

                if snapshot is None:
                    report = qualify_configuration(
                        config, history_directory=self.artifact_root / qualification_id / config.config_id,
                        deadline=deadline, cancelled=cancelled, reserve=reserve, finish=finish,
                    )
                else:
                    report = qualify_numeric_policy(
                        config, snapshot=snapshot, qualification_id=qualification_id,
                        history_directory=self.artifact_root / qualification_id / config.config_id,
                        deadline=deadline, cancelled=cancelled, finish=finish,
                        reserve=lambda entry, request: self._reserve_numeric_check(qualification_id, config, snapshot, entry, request),
                    )
                with self._connect(write=True) as connection:
                    bound_run(connection)
                    self._validate_qualification_report(
                        connection, qualification_id, config, report, snapshot, row["base_environment"],
                    )
                    if snapshot is None:
                        connection.execute(
                            """INSERT INTO qualification_reports(qualification_id,config_id,environment,payload,created_at)
                               VALUES(?,?,?,?,?)""",
                            (qualification_id, config.config_id, report.environment, report.model_dump_json(), _now()),
                        )
                    else:
                        connection.execute(
                            """INSERT INTO numeric_policy_qualification_reports
                               (qualification_id,config_id,policy_hash,environment,report_hash,payload,created_at)
                               VALUES(?,?,?,?,?,?,?)""",
                            (qualification_id, config.config_id, snapshot["policy_hash"], snapshot["numeric_runtime_fingerprint_sha256"],
                             digest(report), canonical_json(report), report["created_at_utc"]),
                        )
            status = "cancelled" if cancelled() else ("timed_out" if monotonic() >= deadline else "completed")
        except ApiError as exc:
            if exc.error_code == "CATALOG_QUALIFICATION_CANCELLED":
                status = "cancelled"
            else:
                failure_code = exc.error_code
        except DomainError as exc:
            failure_code = exc.code
        except (KeyError, TypeError, ValueError):
            failure_code = "CATALOG_QUALIFICATION_RESERVATION_MISMATCH"
        finally:
            with self._connect(write=True) as connection:
                connection.execute(
                    "UPDATE qualification_runs SET status=?,finished_at=?,failure_code=? WHERE qualification_id=?",
                    (status, _now(), failure_code, qualification_id),
                )

    def _reserve_numeric_check(self, qualification_id, config, snapshot, entry, request):
        from p_mc_optimizer.catalog.budget_policy import (
            POLICY_DEFINITION, POLICY_HASH, _NumericQualificationAuthority, numeric_runtime_fingerprint_hash,
        )
        from p_mc_optimizer.problems.registry import freeze_problem
        from p_mc_optimizer.domain.models import ProblemInput
        from p_mc_optimizer.selection.policies import derive_seed
        from p_mc_optimizer.catalog.adapter import seed_identity

        with self._connect(write=True) as connection:
            run = self._batch_row(connection, qualification_id)
            if run["cancel_requested"]:
                raise ApiError(409, "CATALOG_QUALIFICATION_CANCELLED", "آزمون لغو شد.")
            frozen = json.loads(run["numeric_policy_snapshot"] or "null")
            if (snapshot["qualification_profile_id"] != "budget_horizon_checks.v1"
                    or snapshot["check_matrix"] != numeric_check_matrix()
                    or snapshot["policy_definition"] != POLICY_DEFINITION or snapshot["policy_hash"] != POLICY_HASH):
                raise DomainError("NUMERIC_POLICY_ENVIRONMENT_MISMATCH", "تعریف اجرایی آزمون با snapshot یکسان نیست.")
            base = snapshot["base_qualification_reports"].get(config.config_id)
            if (run["status"] != "running" or run["scope"] != "budget_horizon.v1" or frozen != snapshot
                    or entry not in snapshot["check_matrix"] or base is None
                    or base["report_hash"] != digest(base["report"]) or base["report"]["status"] != "qualified"
                    or config.model_dump(mode="json") != snapshot["base_configurations"].get(config.config_id)):
                raise DomainError("NUMERIC_POLICY_AUTHORIZATION_INVALID", "مجوز آزمون با رزرو پایدار مطابقت ندارد.")
            if numeric_runtime_fingerprint_hash() != snapshot["numeric_runtime_fingerprint_sha256"]:
                raise DomainError("NUMERIC_POLICY_ENVIRONMENT_MISMATCH", "محیط آزمون با snapshot یکسان نیست.")
            revision = freeze_problem(ProblemInput.model_validate(entry["problem_specification"]))
            seed = derive_seed(1405, revision.problem_math_hash, "budget_policy_qualification", seed_identity(config.implementation_id), 0)
            if (request.revision.problem_math_hash != revision.problem_math_hash or request.seed != seed
                    or request.phase != entry["phase"] or request.evaluation_quota != entry["evaluation_quota"]
                    or request.trial.replicate_index != entry["replicate_index"]):
                raise DomainError("NUMERIC_POLICY_AUTHORIZATION_INVALID", "درخواست با ماتریس آزمون یکسان نیست.")
            connection.execute(
                """INSERT INTO qualification_checks(qualification_id,config_id,check_id,reserved_evaluations)
                   VALUES(?,?,?,?)""", (qualification_id, config.config_id, entry["check_id"], request.evaluation_quota),
            )
            return _NumericQualificationAuthority(
                qualification_id=qualification_id, check_id=entry["check_id"], execution_id=request.execution_id,
                base_config_id=config.config_id, policy_hash=snapshot["policy_hash"],
                numeric_runtime_fingerprint_sha256=snapshot["numeric_runtime_fingerprint_sha256"],
                evaluation_quota=request.evaluation_quota, phase=request.phase,
                request_hash=digest(request.model_dump(mode="json")),
            )
