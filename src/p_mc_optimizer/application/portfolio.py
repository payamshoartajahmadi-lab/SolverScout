"""Opt-in preparation of a bounded, reviewable portfolio of installed methods."""
from __future__ import annotations

import json
import platform
import re
from collections import defaultdict
from contextlib import ExitStack
from datetime import UTC, datetime
from itertools import zip_longest
from threading import Thread
from uuid import uuid4

from filelock import FileLock, Timeout

from p_mc_optimizer.application.errors import ApiError
from p_mc_optimizer.catalog.adapter import current_library_version, environment_id
from p_mc_optimizer.catalog.budget_policy import ALLOWLIST, POLICY_HASH, numeric_runtime_fingerprint
from p_mc_optimizer.catalog.configuration import canonical_json, digest
from p_mc_optimizer.catalog.configuration_exclusions import catalog_exclusion
from p_mc_optimizer.catalog.qualification import QUALIFICATION_FE_PER_CONFIG, NUMERIC_POLICY_FE_PER_CONFIG
from p_mc_optimizer.catalog.registration import registered_configuration
from p_mc_optimizer.catalog.store import MAX_QUALIFICATION_CONFIGS, MAX_QUALIFICATION_SECONDS, CatalogStore
from p_mc_optimizer.domain.models import DomainError


def _stale():
    return ApiError(409, "STALE_CATALOG", "موجودی یا مصرف تغییر کرده است. پیش‌نمایش تازه بگیرید.")


def _environment():
    fingerprint = numeric_runtime_fingerprint()
    return dict(python=platform.python_version(), mealpy=current_library_version(),
                environment_id=environment_id(), numeric_runtime_fingerprint=fingerprint,
                numeric_runtime_fingerprint_sha256=digest(fingerprint), policy_hash=POLICY_HASH)


def _pages(reader, catalog_hash):
    rows = []
    total = None
    while total is None or len(rows) < total:
        page = reader(limit=100, offset=len(rows))
        if (page["catalog_hash"] != catalog_hash or total is not None and total != page["total"]
                or not page["items"] and page["total"] or len(rows) + len(page["items"]) > page["total"]):
            raise _stale()
        total = page["total"]
        rows.extend(page["items"])
    return rows


def _usage(batches):
    totals = {"started_evaluations": 0, "charged_unknown": 0, "reserved_active": 0}
    for batch in batches:
        totals["reserved_active"] += batch["reserved_active"]
        for item in batch["config_usage"].values():
            for key, value in item.items():
                totals[key] += value
    return totals


def _counts(rows):
    ready = [row for row in rows if row["eligible"]]
    return {"implementations": len({r["implementation_id"] for r in ready}),
            "families": len({r["family_id"] for r in ready}),
            "configurations": len(ready),
            "pilot_compatible": sum(r["pilot_500_compatible"] is True for r in ready)}


def _summary(row):
    keys = ("implementation_id", "class_name", "family_id", "config_id", "is_default", "status",
            "budget_policy_status", "pilot_500_compatible")
    reason = catalog_exclusion(row)
    return {key: row[key] for key in keys} | {
        "eligible": reason is None, "reason": reason,
        "qualification_sha256": digest(row["qualification"]) if row["qualification"] else None,
        "certificate_sha256": (row["budget_policy_qualification"] or {}).get("certificate_hash"),
    }


def _priority(rows, suggested):
    """Reuse ready options, then cover suggested methods and independent families.

    Round robin over installed modules, preferring original variants. This
    determines preparation order only and never ranks candidates for a job.
    """
    groups = defaultdict(list)
    for row in rows:
        identity = row["implementation_id"]
        key = (not row["eligible"], identity not in suggested,
               not row["class_name"].startswith("Original"), identity.split(".", 1)[0])
        groups[key].append(row)
    for rank in sorted({key[:-1] for key in groups}):
        buckets = [sorted(groups[key], key=lambda r: (r["implementation_id"], not r["is_default"], r["config_id"]))
                   for key in sorted(groups) if key[:-1] == rank]
        for group in zip_longest(*buckets):
            yield from (row for row in group if row is not None)


def _select(rows, implementations, ledger):
    unavailable = {}
    for batch in ledger["batches"].values():
        for config, item in batch["config_usage"].items():
            if batch["status"] == "running":
                unavailable[config] = "RESERVATION_ACTIVE"
            elif item["charged_unknown"]:
                unavailable[config] = "CHARGED_UNKNOWN"
    suggested = {r["implementation_id"] for r in implementations if r["suggested"]}
    eligible, exclusions = [], []

    def exclude(identity, config, reason):
        exclusions.append({"implementation_id": identity, "config_id": config, "reason": reason})

    known = {r["implementation_id"] for r in rows}
    for record in implementations:
        if record["implementation_id"] not in known:
            exclude(record["implementation_id"], None, record["reason"] or "CONFIGURATION_MISSING")
    for row in rows:
        identity, config = row["implementation_id"], row["config_id"]
        if config in unavailable:
            exclude(identity, config, unavailable[config])
        elif row["status"] not in ("qualified", "discovered") or row["reason"] not in (
                None, "NUMERIC_POLICY_QUALIFICATION_REQUIRED", "CATALOG_QUALIFICATION_REQUIRED"):
            exclude(identity, config, row["reason"] or row["status"])
        elif row["status"] == "discovered" and not row["is_default"]:
            exclude(identity, config, "CUSTOM_CONFIGURATION_REQUIRES_SELECTION")
        else:
            eligible.append(row)
    targets, identities, families = [], set(), set()
    for row in _priority(eligible, suggested):
        identity, config, family = row["implementation_id"], row["config_id"], row["family_id"]
        if identity in identities:
            exclude(identity, config, "ALREADY_REPRESENTED")
            continue
        if family in families:
            exclude(identity, config, "FAMILY_REPRESENTED")
            continue
        if len(targets) >= 30:
            exclude(identity, config, "PORTFOLIO_LIMIT")
            continue
        if row["status"] == "discovered":
            try:
                if registered_configuration(identity, {}).config_id != config:
                    raise _stale()
            except DomainError as exc:
                exclude(identity, config, exc.code)
                continue
        action = "ready" if row["eligible"] else "certificate" if row["status"] == "qualified" else (
            "base+certificate" if identity in ALLOWLIST else "base"
        )
        targets.append(row | {"action": action})
        identities.add(identity)
        families.add(family)
    return targets, exclusions


def _batches(targets, request_id):
    batches = []
    for scope, prefix, cost, size in [
        ("base", "base", QUALIFICATION_FE_PER_CONFIG, MAX_QUALIFICATION_CONFIGS),
        ("budget_horizon.v1", "certificate", NUMERIC_POLICY_FE_PER_CONFIG, 1),
    ]:
        ids = [row["config_id"] for row in targets if prefix in row["action"].split("+")]
        for index in range(0, len(ids), size):
            configs = sorted(ids[index:index + size])
            batches.append({"scope": scope, "config_ids": configs, "max_seconds": MAX_QUALIFICATION_SECONDS,
                            "max_evaluations": cost * len(configs),
                            "idempotency_key": f"portfolio:{request_id}:{len(batches)}"})
    return batches


class PortfolioPreparation:
    def __init__(self, catalog: CatalogStore):
        self.catalog = catalog
        self.directory = catalog.db_path.parent / "portfolio-preparation"

    def _plan(self, request_id):
        discovered = self.catalog.discover()
        catalog_hash = discovered["catalog_hash"]
        ledger = self.catalog.qualification_ledger()
        methods = _pages(self.catalog.list_implementations, catalog_hash)
        rows = list(map(_summary, _pages(self.catalog.list_configurations, catalog_hash)))
        if (len({r["config_id"] for r in rows}) != len(rows)
                or len({r["implementation_id"] for r in methods}) != len(methods)
                or self.catalog.qualification_ledger()["revision"] != ledger["revision"]):
            raise _stale()
        targets, exclusions = _select(rows, methods, ledger)
        batches = _batches(targets, request_id)
        return {"schema_version": "portfolio-preparation.v1", "request_id": request_id,
                "catalog_hash": catalog_hash, "revision": ledger["revision"], "environment": _environment(),
                "discovered_count": len(methods), "inventory": rows,
                "counts": _counts(rows), "selected_counts": _counts(targets),
                "previous_usage": _usage(ledger["batches"].values()), "targets": targets,
                "exclusions": exclusions, "batches": batches,
                "max_evaluations": sum(batch["max_evaluations"] for batch in batches),
                "max_seconds": sum(batch["max_seconds"] for batch in batches)}

    def _path(self, plan_id):
        if not re.fullmatch("[a-f0-9]{64}", plan_id):
            raise ApiError(422, "PORTFOLIO_ID_INVALID", "شناسهٔ طرح معتبر نیست.")
        return self.directory / f"{plan_id}.json"

    def _save(self, state):
        path = self._path(state["plan_id"])
        temporary = path.with_suffix(".part")
        temporary.write_text(canonical_json(state), encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(path)

    def preview(self):
        plan = self._plan(str(uuid4()))
        state = {"plan_id": digest(plan), "plan": plan, "status": "preview",
                 "created_at": datetime.now(UTC).isoformat()}
        self.directory.mkdir(mode=0o700, exist_ok=True)
        self._save(state)
        return {**plan, "plan_id": state["plan_id"], "status": state["status"], "usage": _usage([])}

    def _load(self, plan_id):
        try:
            state = json.loads(self._path(plan_id).read_text(encoding="utf-8"))
            if state["plan_id"] == plan_id == digest(state["plan"]):
                return state
        except FileNotFoundError:
            raise ApiError(404, "PORTFOLIO_NOT_FOUND", "طرح آماده‌سازی پیدا نشد.") from None
        except (KeyError, ValueError, TypeError):
            pass
        raise ApiError(409, "PORTFOLIO_CORRUPT", "هش طرح آماده‌سازی با محتوای آن سازگار نیست.")

    def _lock(self, plan_id):
        return FileLock(str(self._path(plan_id)) + ".lock")

    def _worker(self, plan_id):
        # The OS releases this lock after an abrupt process exit. Approval is
        # acquired on the request thread and may finish on the worker thread.
        return FileLock(str(self._path(plan_id)) + ".worker", thread_local=False, timeout=0)

    @staticmethod
    def _record(batch, ledger):
        record = ledger["batches"].get(digest(batch["idempotency_key"]))
        if record and (any(batch[k] != record[k] for k in ("scope", "max_seconds", "max_evaluations"))
                       or sorted(record["config_usage"]) != batch["config_ids"]):
            raise ApiError(409, "PORTFOLIO_RESERVATION_MISMATCH", "مشخصات رزرو با طرح یکسان نیست.")
        return record

    def _read(self, state):
        plan = state["plan"]
        ledger = self.catalog.qualification_ledger()
        results, reservations = [], []
        for batch in plan["batches"]:
            record = self._record(batch, ledger)
            problems = {}
            if record:
                reservations.append(record)
                if record["status"] != "running":
                    details = self.catalog.batch(record["qualification_id"])
                    reports = {r.get("config_id", r.get("base_config_id")): r for r in details["reports"]}
                    for config_id in batch["config_ids"]:
                        report = reports.get(config_id, {})
                        if report.get("status") != "qualified":
                            checks = report.get("checks", [])
                            problems[config_id] = (checks[-1]["outcome"] if checks else
                                                   record["failure_code"] or record["status"])
                results.append({**batch, **record, "usage": _usage([record]), "problems": problems})
            else:
                reason = state.get("skipped", {}).get(batch["idempotency_key"])
                results.append({**batch, "status": "skipped" if reason else "pending", "usage": _usage([]),
                                "config_usage": {}, "qualification_id": None, "failure_code": reason,
                                "problems": {c: reason for c in batch["config_ids"]} if reason else {}})
        usage = _usage(reservations)
        if sum(usage.values()) > plan["max_evaluations"]:
            raise ApiError(409, "PORTFOLIO_BUDGET_EXCEEDED", "مجموع رزرو و مصرف از سقف طرح بیشتر است.")
        current_hash = self.catalog.list_configurations(limit=1)["catalog_hash"]
        inventory = list(map(_summary, _pages(self.catalog.list_configurations, current_hash)))
        by_id = {row["config_id"]: row for row in inventory}
        targets = [row | by_id.get(row["config_id"], {"eligible": False, "reason": "NOT_INSTALLED",
                                                        "status": "missing"}) for row in plan["targets"]]
        return {**plan, **{k: v for k, v in state.items() if k != "plan"},
                "usage": usage, "initial_catalog_hash": plan["catalog_hash"], "catalog_hash": current_hash,
                "inventory": inventory, "counts": _counts(inventory), "targets": targets,
                "selected_counts": _counts(targets), "batches": results}

    def status(self, plan_id):
        with self._lock(plan_id):
            state = self._load(plan_id)
            if state["status"] == "running":
                try:
                    with self._worker(plan_id):
                        state["status"] = "paused"
                        self._save(state)
                except Timeout:
                    pass
        return self._read(state)

    def cancel(self, plan_id):
        with self._lock(plan_id):
            state = self._load(plan_id)
            if state["status"] in ("preview", "running", "paused"):
                state["status"] = "cancelled"
                self._save(state)
                ledger = self.catalog.qualification_ledger()
                for batch in state["plan"]["batches"]:
                    record = self._record(batch, ledger)
                    if record and record["status"] == "running":
                        self.catalog.cancel_batch(record["qualification_id"])
        return self._read(state)

    def approve(self, plan_id, *, max_evaluations, max_seconds, background=False):
        locks = ExitStack()
        with self._lock(plan_id):
            state = self._load(plan_id)
            plan = state["plan"]
            if (type(max_evaluations) is not int or type(max_seconds) is not int
                    or max_evaluations != plan["max_evaluations"] or max_seconds != plan["max_seconds"]):
                raise ApiError(409, "PORTFOLIO_APPROVAL_MISMATCH", "سقف ارزیابی و زمان باید با پیش‌نمایش یکسان باشد.")
            if state["status"] not in ("preview", "paused", "running"):
                return self._read(state)
            try:
                locks.enter_context(self._worker(plan_id))
            except Timeout:
                return self._read(state)
            try:
                # A second preview may propose the same settings under a different
                # key. Hold the catalog-wide lease across every batch and gap.
                try:
                    locks.enter_context(FileLock(self.directory / "execution.lock", thread_local=False, timeout=0))
                except Timeout:
                    raise ApiError(409, "PORTFOLIO_BUSY", "آماده‌سازی یک سبد دیگر هنوز تمام نشده است.") from None
                if state["status"] == "preview":
                    if digest(self._plan(plan["request_id"])) != plan_id:
                        raise _stale()
                    state["approved_at"] = datetime.now(UTC).isoformat()
                if (_environment() != plan["environment"]
                        or _batches(plan["targets"], plan["request_id"]) != plan["batches"]):
                    raise _stale()
                state.update(status="running", error_code=None)
                self._save(state)
                if background:
                    Thread(target=self._execute, args=(plan_id, locks), daemon=True,
                           name="catalog-portfolio").start()
            except BaseException:
                locks.close()
                raise
        if not background:
            self._execute(plan_id, locks)
        return self.status(plan_id)

    def _reserve(self, state, batch):
        """Only a newly created reservation may start. Recover by key, never by position."""
        plan = state["plan"]
        key = batch["idempotency_key"]
        ledger = self.catalog.qualification_ledger()
        existing = self._record(batch, ledger)
        if existing:
            if state.get("reservations", {}).get(key, existing["qualification_id"]) != existing["qualification_id"]:
                raise ApiError(409, "PORTFOLIO_RESERVATION_MISMATCH", "شناسهٔ رزرو با طرح یکسان نیست.")
            if existing["status"] == "running":
                raise ApiError(409, "CATALOG_QUALIFICATION_RUNNING", "رزرو قبلی همچنان فعال است.")
            return None
        if key in state.get("reservations", {}):
            raise ApiError(409, "PORTFOLIO_RESERVATION_MISMATCH", "سابقهٔ رزرو ثبت‌شده در کاتالوگ پیدا نشد.")
        if key in state.get("skipped", {}):
            return None
        if _environment() != plan["environment"]:
            raise _stale()
        requested = set(batch["config_ids"])
        for previous in ledger["batches"].values():
            if previous["status"] == "running":
                raise ApiError(409, "CATALOG_QUALIFICATION_RUNNING", "یک رزرو دیگر همچنان فعال است.")
            for config_id in requested.intersection(previous["config_usage"]):
                if previous["config_usage"][config_id]["charged_unknown"]:
                    if batch["scope"] != "base":
                        state.setdefault("skipped", {})[key] = "BASE_UNKNOWN_CHARGE"
                        self._save(state)
                        return None
                    raise ApiError(409, "PORTFOLIO_UNKNOWN_CHARGE", "مصرف نامشخص دوباره خرج نمی‌شود.")

        current_hash = self.catalog.list_configurations(limit=1)["catalog_hash"]
        current = {row["config_id"]: row for row in _pages(self.catalog.list_configurations, current_hash)}
        targets = {row["config_id"]: row for row in plan["targets"]}
        for config_id in batch["config_ids"]:
            row = current.get(config_id)
            target = targets[config_id]
            if not row or row["implementation_id"] != target["implementation_id"]:
                raise _stale()
            if batch["scope"] == "base":
                if target != (_summary(row) | {"action": target["action"]}):
                    raise _stale()
                registration = self.catalog.register_configuration(row["implementation_id"], {})
                if registration["config_id"] != config_id or registration["status"] != "discovered":
                    raise _stale()
            elif catalog_exclusion(row) != "NUMERIC_POLICY_QUALIFICATION_REQUIRED":
                # A rejected/interrupted base check never authorizes its certificate.
                state.setdefault("skipped", {})[key] = "BASE_QUALIFICATION_UNAVAILABLE"
                self._save(state)
                return None

        qualification_id, created = self.catalog.reserve_batch(
            batch["config_ids"], scope=batch["scope"], max_seconds=batch["max_seconds"], idempotency_key=key,
        )
        state.setdefault("reservations", {})[key] = qualification_id
        self._save(state)
        return qualification_id if created else None

    def _execute(self, plan_id, locks):
        try:
            for batch in self._load(plan_id)["plan"]["batches"]:
                with self._lock(plan_id):
                    state = self._load(plan_id)
                    if state["status"] != "running":
                        return
                    qualification_id = self._reserve(state, batch)
                if qualification_id is not None:
                    self.catalog.run_batch(qualification_id)
            with self._lock(plan_id):
                state = self._load(plan_id)
                if state["status"] == "running":
                    result = self._read(state)
                    complete = result["selected_counts"]["implementations"] == len(result["targets"])
                    state["status"] = "completed" if complete and len(result["targets"]) >= 20 else "partial"
                    self._save(state)
        except Exception as exc:
            with self._lock(plan_id):
                state = self._load(plan_id)
                if state["status"] == "running":
                    state["status"] = "paused" if isinstance(exc, OSError) else "blocked"
                    state["error_code"] = getattr(exc, "error_code", "PORTFOLIO_PREPARATION_INTERRUPTED")
                    self._save(state)
        finally:
            locks.close()
