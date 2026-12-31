"""Bridge qualified MEALPY configurations to the existing numerical supervisor."""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from uuid import uuid4

from pydantic import ValidationError

from p_mc_optimizer.application.errors import ApiError
from p_mc_optimizer.catalog.configuration import canonical_json, digest
from p_mc_optimizer.domain.models import DomainError, ExecutionRequest, ProblemInput
from p_mc_optimizer.execution.supervisor import run_execution
from p_mc_optimizer.problems.registry import freeze_problem
from p_mc_optimizer.solvers.registry import MEALPY_VERSION, solver_cards, trial_request

from .. import catalog_inventory
from .expressions import NumericError


_LEGACY_CARDS = {card["algorithm_id"]: card for card in solver_cards()}


def _installed_version():
    try:
        return version("mealpy")
    except PackageNotFoundError:
        return None


def compatible_problem_input(problem):
    if (
        not problem.deterministic or problem.constraints or len(problem.objectives) != 1
        or not 2 <= len(problem.variables) <= 30
        or any(v.type != "real" or v.lower is None or v.upper is None or v.lower == v.upper for v in problem.variables)
        or any(isinstance(value, list) for value in problem.parameters.values())
    ):
        raise NumericError("UNSUPPORTED_PROBLEM_CAPABILITY", "آداپتور MEALPY به مدل تک‌هدفه، حقیقی و کراندار سازگار با مسیر ثبت‌شده نیاز دارد.")
    objective = problem.objectives[0]
    try:
        return ProblemInput.model_validate({
            "schema_version": "1.0",
            "deterministic": True,
            "variables": [v.model_dump() for v in problem.variables],
            "objective": {"sense": objective.sense, "source": {"kind": "expression", "expression": objective.expression}},
            "parameters": problem.parameters, "constraints": [],
        })
    except ValidationError:
        raise NumericError(
            "UNSUPPORTED_PROBLEM_CAPABILITY",
            "عبارت یا دامنهٔ مدل با آداپتور MEALPY موجود سازگار نیست.",
        ) from None


def _catalog_store(data_dir):
    from p_mc_optimizer.catalog.store import CatalogStore
    return CatalogStore(Path(data_dir) / "state.sqlite3")


def _parameters_match(provided, configured):
    return isinstance(provided, dict) and all(
        name in configured and type(value) is type(configured[name]) and value == configured[name]
        for name, value in provided.items()
    )


def _parameter_schema(parameters):
    return {"type": "object", "properties": {
        name: {"const": value, "default": value} for name, value in parameters.items()
    }, "additionalProperties": False}


def _compatibility(problem):
    if problem is None:
        return None
    try:
        compatible_problem_input(problem)
    except NumericError as error:
        return error.code
    return None


def capabilities(problem, data_dir, *, include_catalog=True):
    installed = _installed_version()
    reason = "SOLVER_VERSION_MISMATCH" if installed != MEALPY_VERSION else _compatibility(problem)
    support = {"variables": ["real"], "objectives": 1, "constraints": [],
               "requires_finite_bounds": True, "min_dimension": 2, "max_dimension": 30,
               "evaluation_accounting": "metered"}
    rows = [{
        "id": solver, "kind": "registered_solver", "available": reason is None,
        "reason_code": reason, "supports": support, "version": installed,
        "parameter_schema": _parameter_schema(card["configuration_snapshot"]),
    } for solver, card in sorted(_LEGACY_CARDS.items())]
    if not include_catalog or data_dir is None or installed != MEALPY_VERSION or not (Path(data_dir) / "state.sqlite3").is_file():
        return rows
    from p_mc_optimizer.catalog.configuration_exclusions import catalog_exclusion

    store = _catalog_store(data_dir)
    inventory = store.list_configurations(limit=None)
    for item in inventory["items"]:
        parameters = {row["name"]: row["value"] for row in item["configuration"]["parameters"]}
        item_reason = catalog_exclusion(item) or reason
        report = item.get("qualification")
        certificate = item.get("budget_policy_qualification") or {}
        rows.append({
            "id": item["implementation_id"], "kind": "registered_solver", "available": item_reason is None,
            "reason_code": item_reason, "supports": support, "version": installed,
            "config_id": item["config_id"], "configuration_status": item["status"],
            "is_default": item["is_default"], "parameters": parameters, "catalog_hash": inventory["catalog_hash"],
            "parameter_schema": _parameter_schema(parameters),
            "qualification_sha256": digest(report) if report else None,
            "certificate_hash": certificate.get("certificate_hash"),
            "pilot_500_compatible": item.get("pilot_500_compatible"),
        })
    return rows


def is_catalog_solver(solver):
    return isinstance(solver, str) and solver.startswith("mealpy:")


def _configuration_error(code, message, solver, config_id):
    return NumericError(code, message, field_path="config_id", solver_id=solver, config_id=config_id,
                        repair_hint="list_capabilities را برای همین روش بخوان و config_id یک ردیف مجاز را کپی کن.")


def bind_catalog_configuration(args, data_dir, *, connection=None, approved=None, job_id=None):
    """Authorize the exact card from the current inventory, preserving an approved binding."""
    solver = args["solver_id"]
    requested = args.get("config_id")
    if not is_catalog_solver(solver):
        if requested is not None:
            raise NumericError("UNEXPECTED_CONFIG_ID", "config_id فقط برای حل‌گر Catalog مجاز است.",
                               field_path="config_id", repair_hint="config_id را از این درخواست حذف کن.")
        return None
    if data_dir is None:
        raise _configuration_error("CATALOG_QUALIFICATION_REQUIRED",
                                   "پیکربندی تأییدشدهٔ محلی برای این روش لازم است.", solver, requested)
    from p_mc_optimizer.catalog.configuration_exclusions import configuration_exclusion, certificate_exclusion
    store = _catalog_store(data_dir)
    try:
        snapshot, defaults = store.read_execution_catalog(connection)
        certificates = store.numeric_execution_snapshot(snapshot)["certificates"]
        inventory = None
        if job_id is not None:
            inventory = catalog_inventory.frozen(connection, job_id, store, current=(snapshot, defaults),
                                                 certificates=certificates)
            defaults = inventory["defaults"]
    except DomainError as exc:
        raise _configuration_error(exc.code, str(exc), solver, requested) from None
    except ApiError as exc:
        raise _configuration_error(exc.error_code, exc.message_fa, solver, requested) from None
    if approved is not None:
        _check_binding_digest(approved)
    config_id = (approved["config_id"] if approved else
                 requested if requested is not None else defaults.get(solver))
    if config_id is None:
        raise _configuration_error("CATALOG_DEFAULT_UNAVAILABLE",
                                   "پیش‌فرض تأییدشدهٔ این روش موجود نیست.", solver, requested)
    if approved and (approved["implementation_id"] != solver or requested not in (None, config_id)):
        raise _configuration_error("CATALOG_CONFIGURATION_CHANGED",
                                   "پیکربندی درخواست با بازبینی ذخیره‌شده تطبیق ندارد.", solver, requested)
    try:
        card = snapshot.get(solver, config_id)
    except DomainError as exc:
        code = "CATALOG_CONFIGURATION_CHANGED" if approved else (
            "CATALOG_DEFAULT_UNAVAILABLE" if requested is None else "CATALOG_QUALIFICATION_REQUIRED")
        raise _configuration_error(code, str(exc), solver, config_id) from None
    certificate = certificates.get(config_id)
    reason = configuration_exclusion(card.configuration, card.qualified_report) or certificate_exclusion(
        solver, config_id, certificate)
    if reason:
        raise _configuration_error(reason, "گواهی روش یا محیط عددی با این تنظیم سازگار نیست.", solver, config_id)
    if inventory is not None and not catalog_inventory.allows(inventory, card, certificate):
        raise _configuration_error("CATALOG_CONFIGURATION_CHANGED",
                                   "این پیکربندی با فهرست مجاز زمان تصمیم یکسان نیست.", solver, config_id)
    if approved and approved.get("certificate_hash") != (certificate or {}).get("certificate_hash"):
        raise _configuration_error("CATALOG_CONFIGURATION_CHANGED",
                                   "گواهی تنظیم انتخاب‌شده با گواهی ذخیره‌شده یکسان نیست.", solver, config_id)
    configuration = card.model_dump(mode="json")
    if approved and configuration != approved["card"]:
        raise _configuration_error("CATALOG_CONFIGURATION_CHANGED",
                                   "مجوز پیکربندی بازبینی‌شده تغییر کرده است.", solver, config_id)
    if not _parameters_match(args.get("parameters", {}), card.configuration.kwargs()):
        raise NumericError("INVALID_SOLVER_PARAMETERS", "پارامترها باید با پیکربندی تأییدشدهٔ روش برابر باشند.",
                           field_path="parameters", config_id=config_id,
                           repair_hint="parameters را خالی بگذار یا فقط مقدارهای همان تنظیم را وارد کن.")
    if approved is not None:
        return approved
    binding = {
        "implementation_id": solver, "config_id": config_id,
        "catalog_hash": inventory["catalog_hash"] if inventory else snapshot.catalog_hash,
        "certificate_hash": (certificate or {}).get("certificate_hash"),
        "selection_origin": "explicit" if requested is not None else "catalog_default", "card": configuration,
    }
    return {**binding, "binding_sha256": digest(binding)}


def _check_binding_digest(binding):
    fields = {key: value for key, value in binding.items() if key != "binding_sha256"}
    if binding.get("binding_sha256") != digest(fields):
        raise NumericError("CATALOG_CONFIGURATION_CHANGED", "هش مجوز پیکربندی ذخیره‌شده تطبیق ندارد.")


def _trial(revision, args, quota, timeout, data_dir, seed, *, catalog_binding=None):
    solver_id = args["solver_id"]
    supplied = args.get("parameters", {})
    trial_args = {
        "job_id": str(uuid4()), "trial_id": str(uuid4()), "attempt_id": str(uuid4()),
        "idempotency_key": str(uuid4()), "seed": seed, "phase": "main", "replicate_index": 0,
        "evaluation_quota": quota, "deadline_seconds": timeout,
    }
    if solver_id in _LEGACY_CARDS:
        bind_catalog_configuration(args, data_dir)
        configuration = _LEGACY_CARDS[solver_id]["configuration_snapshot"]
        if not _parameters_match(supplied, configuration):
            raise NumericError("INVALID_SOLVER_PARAMETERS", "پارامترها باید با پیکربندی ثبت‌شدهٔ روش برابر باشند.")
        return trial_request(revision, algorithm_id=solver_id, **trial_args)

    if not is_catalog_solver(solver_id):
        raise NumericError("SOLVER_NOT_REGISTERED", "روش در رجیستری ثبت نشده است.")
    from p_mc_optimizer.catalog.adapter import environment_id
    from p_mc_optimizer.catalog.models import ADAPTER_VERSION, SolverCardV2
    from p_mc_optimizer.catalog.trials import _request_for_configuration

    # Admission and dispatch are different transactions. Re-check revocations
    # here, even when an approved binding was handed to the numeric worker.
    binding = bind_catalog_configuration(args, data_dir, approved=catalog_binding)
    card = SolverCardV2.model_validate_json(canonical_json(binding["card"]))
    if (card.implementation_id != solver_id or binding["implementation_id"] != solver_id
            or card.config_id != binding["config_id"] or args.get("config_id") not in (None, card.config_id)):
        raise NumericError("CATALOG_CONFIGURATION_CHANGED", "پیکربندی فراخوانی با کارت ذخیره‌شده تطبیق ندارد.")
    if (card.library_version != _installed_version() or card.adapter_version != ADAPTER_VERSION
            or card.qualified_report.environment != environment_id()):
        raise NumericError("SOLVER_CONFIGURATION_MISMATCH", "محیط عددی با پیکربندی تأییدشده سازگار نیست.")
    if not card.min_dimension <= len(revision.spec.variables) <= card.max_dimension:
        raise NumericError("CATALOG_QUALIFICATION_REQUIRED", "پیکربندی برای بُعد این مسئله تأیید نشده است.")
    if not _parameters_match(supplied, card.configuration.kwargs()):
        raise NumericError("INVALID_SOLVER_PARAMETERS", "پارامترها باید با پیکربندی تأییدشدهٔ روش برابر باشند.")
    trial = _request_for_configuration(revision, configuration=card.configuration,
                                       catalog_hash=binding["catalog_hash"], **trial_args)
    if binding.get("certificate_hash") is None:
        return trial
    from p_mc_optimizer.catalog.budget_models import JobCertificateAuthorization
    from p_mc_optimizer.catalog.models import CatalogSnapshot, cards_hash
    from p_mc_optimizer.catalog.trials import apply_budget_configuration

    single = CatalogSnapshot(catalog_hash=cards_hash((card,)), cards=(card,))
    numeric = _catalog_store(data_dir).numeric_execution_snapshot(single)
    certificate = numeric["certificates"].get(card.config_id)
    if not certificate or certificate["certificate_hash"] != binding["certificate_hash"]:
        raise NumericError("CATALOG_CONFIGURATION_CHANGED", "گواهی مجاز این تنظیم دیگر معتبر نیست.")
    authorization = JobCertificateAuthorization(kind="job_certificate",
        qualification_id=certificate["certificate"]["qualification_id"], **certificate)
    return apply_budget_configuration(trial, numeric, authorization)


def recognizes(solver):
    return isinstance(solver, str) and (solver in _LEGACY_CARDS or is_catalog_solver(solver))


def solve(problem, args, timeout, cancelled, *, data_dir=None, history_path=None, ownership=None, catalog_binding=None):
    start = monotonic()
    if _installed_version() != MEALPY_VERSION:
        raise NumericError("SOLVER_VERSION_MISMATCH", "نسخهٔ لازم MEALPY در محیط محلی وجود ندارد.")
    legacy = compatible_problem_input(problem)
    revision = freeze_problem(legacy)
    quota = args.get("evaluation_limit")
    seed = args.get("seed")
    # Unspecified FE is limited by the requested time and the registered
    # finite epoch count. Use an implementation sentinel beyond that horizon.
    if quota is None:
        quota = 2**53 - 1
    if seed is None:
        seed = 1405
    remaining = timeout - (monotonic() - start)
    if remaining <= 0:
        raise NumericError("COMPUTE_TIMEOUT", "مهلت اجرای عددی پیش از راه‌اندازی پایان یافت.")
    if is_catalog_solver(args["solver_id"]) and catalog_binding is None:
        catalog_binding = bind_catalog_configuration(args, data_dir)
    try:
        trial = _trial(revision, args, quota, remaining, data_dir, seed, catalog_binding=catalog_binding)
    except DomainError as error:
        raise NumericError(error.code, str(error)) from None
    request = ExecutionRequest(
        job_id=trial.job_id, execution_id=trial.attempt_id, phase=trial.phase,
        revision=revision, seed=seed, evaluation_quota=quota,
        deadline_seconds=remaining, trial=trial,
    )
    def bind_process(identity):
        if ownership is not None:
            ownership.child_started(identity["identity"]["pid"])

    try:
        if history_path is None:
            with TemporaryDirectory(prefix="solverscout-agent-mealpy-") as tmp:
                result = run_execution(request, history_path=Path(tmp) / "evaluations.jsonl", cancelled=cancelled, on_identity=bind_process)
        else:
            result = run_execution(request, history_path=history_path, cancelled=cancelled, on_identity=bind_process)
    except DomainError as error:
        raise NumericError(error.code, str(error)) from None

    candidates = []
    if result.best is not None:
        candidates.append({
            "values": {v.name: val for v, val in zip(problem.variables, result.best.x, strict=True)},
            "reported_objective_values": [result.best.objective_raw],
        })
    status = {
        "completed": "succeeded", "cancelled": "cancelled", "timed_out": "timed_out",
        "unknown_outcome": "outcome_unknown", "failed": "failed",
    }[result.execution_status]
    if result.error is not None:
        error = {"code": result.error.error_code, "message_fa": result.error.message_fa,
                 "details": {}, "retryable": False}
    elif status in {"timed_out", "cancelled"}:
        error = {
            "code": "COMPUTE_TIMEOUT" if status == "timed_out" else "USER_CANCELLED",
            "message_fa": "اجرای عددی متوقف شد.", "details": {}, "retryable": False,
        }
    else:
        error = None
    configuration_evidence = {}
    if catalog_binding is not None:
        numeric = getattr(trial, "numeric_execution", None)
        effective = numeric.effective_config_hash if numeric else trial.config_id
        configuration_evidence = {
            "implementation_id": trial.implementation_id, "config_id": trial.config_id,
            "config_hash": trial.config_hash, "catalog_hash": trial.catalog_hash,
            "base_config_id": trial.config_id, "effective_config_id": effective,
            "effective_config_hash": effective,
            "qualification_sha256": digest(catalog_binding["card"]["qualified_report"]),
            "certificate_hash": catalog_binding.get("certificate_hash"),
            "configuration_origin": "base_catalog",
            "configuration_selection": catalog_binding["selection_origin"],
            "phase": trial.phase, "catalog_trial_id": trial.trial_id, "qualification_environment":
                catalog_binding["card"]["qualified_report"]["environment"],
        }
        if numeric:
            configuration_evidence.update(effective_parameters=numeric.effective_configuration.kwargs(),
                                          numeric_policy_id=numeric.policy_id, numeric_policy_hash=numeric.policy_hash,
                                          numeric_runtime_fingerprint_sha256=numeric.numeric_runtime_fingerprint_sha256)
    return {
        "status": status,
        "data": {
            "solver_id": trial.algorithm_id, "solver_version": trial.library_version,
            "adapter_version": trial.adapter_version, "seed": seed, "parameters": trial.configuration_snapshot,
            "termination_reason": result.termination_reason, "candidates": candidates,
            "backend_status": "best_found" if candidates else "no_feasible_found",
            "optimality_status": "not_proven", "evaluation_limit": args.get("evaluation_limit"),
            "history_complete": result.history_complete, "history_sha256": result.history_sha256,
            "successful_evaluations": result.successful_evaluations,
            "mip_gap": None, "objective_bound": None, "iterations": None, "nodes": None,
            **configuration_evidence,
        },
        "error": error,
        "usage": {"objective_evaluations": result.started_evaluations, "evaluation_accounting": "metered",
                  "compute_seconds": monotonic() - start},
    }
