"""Deadline-bound numeric operations called only from the trusted tool dispatcher."""

from __future__ import annotations

import json
import math
import os
import subprocess
import sys
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep

import psutil
from pydantic import ValidationError

from p_mc_optimizer.execution.supervisor import _CHILD_ENV_FIXED, _CHILD_ENV_KEYS

from . import mealpy_solver, scipy_solver, structured_solver
from .expressions import NumericError
from .models import MAX_CONSTRAINTS, MAX_VARIABLES, AgentProblem
from .ownership import NumericOwnership, reconcile
from .worker import MAX_RESULT_BYTES


def capabilities(problem=None, *, data_dir=None, include_catalog=True):
    if problem is not None and not isinstance(problem, AgentProblem):
        problem = AgentProblem.model_validate(problem)
    results = mealpy_solver.capabilities(problem, data_dir, include_catalog=include_catalog)
    try:
        scipy_version = version("scipy")
    except PackageNotFoundError:
        scipy_version = None
    for solver, parameters in scipy_solver.PARAMETERS.items():
        reason = "DEPENDENCY_UNAVAILABLE" if scipy_version is None else (
            scipy_solver.compatibility(problem, solver) if problem else None
        )
        permitted_types = ["real", "integer", "binary"] if solver == scipy_solver.MILP else ["real"]
        results.append({
            "id": solver, "kind": "registered_solver", "available": reason is None,
            "reason_code": reason, "version": scipy_version, "parameter_schema": parameters.model_json_schema(),
            "supports": {
                "variables": permitted_types, "objectives": 1, "constraints": ["le", "eq", "ge"],
                "linear_only": solver != scipy_solver.SLSQP, "unbounded_variables": True,
                "min_dimension": 1, "max_dimension": MAX_VARIABLES, "max_constraints": MAX_CONSTRAINTS,
                "evaluation_accounting": "metered" if solver == scipy_solver.SLSQP else "unmetered",
            },
        })
    return results


def structured_capabilities():
    try:
        installed = version("ortools")
    except PackageNotFoundError:
        installed = None
    reason = structured_solver.dependency_reason(installed)
    return [{"id": solver, "kind": "registered_solver", "available": reason is None,
             "reason_code": reason, "version": installed, "parameter_schema": params.model_json_schema(),
             "supports": {"variables": ["structured_json"], "objectives": 1,
                          "constraints": ["predicate"], "evaluation_accounting": "unmetered"}}
            for solver, params in structured_solver.PARAMETERS.items()]


def _failure(status, code, message, details=None):
    return {"status": status, "data": None,
            "error": {"code": code, "message_fa": message, "details": details or {}, "retryable": False}}


def _usage(result, start, evaluations, accounting, cleanup=0.0):
    result["usage"] = {"compute_seconds": monotonic() - start, "cleanup_seconds": cleanup,
                       "objective_evaluations": evaluations, "evaluation_accounting": accounting}
    return result


def _stop(worker):
    start = monotonic()
    if worker.poll() is None:
        worker.terminate()
    try:
        worker.wait(timeout=0.25)
    except subprocess.TimeoutExpired:
        worker.kill()
        try:
            worker.wait(timeout=1.75)
        except subprocess.TimeoutExpired:
            return False, monotonic() - start
    return True, monotonic() - start


def _poll(worker, deadline, cancelled):
    while worker.poll() is None:
        if cancelled():
            return "cancelled"
        if monotonic() >= deadline:
            return "timed_out"
        sleep(min(0.020, max(0.0, deadline - monotonic())))
    return None


def _recorded_count(path):
    try:
        return int(path.read_text(encoding="ascii"))
    except FileNotFoundError:
        # The trusted worker writes this record before starting objective evaluation.
        return 0


def _execute_child(operation, model, args, start, timeout, cancelled, ownership):
    deadline = start + timeout
    metered = (operation == "verify_solution" and not args.get("registered_input")) or args.get("solver_id") == scipy_solver.SLSQP
    with TemporaryDirectory(prefix="solverscout-agent-numeric-") as temporary:
        directory = Path(temporary)
        # No request credentials, keyring paths or app secrets are passed as env.
        env = {name: val for name, val in os.environ.items() if name.upper() in _CHILD_ENV_KEYS}
        env.update(_CHILD_ENV_FIXED)
        env["PYTHONPATH"] = str(Path(__file__).resolve().parents[3])
        (directory / "request.json").write_text(json.dumps({
            "operation": operation, "problem": model if isinstance(model, dict) else model.model_dump(), "args": args, "deadline": deadline,
            "parent_pid": os.getpid(), "parent_started": psutil.Process().create_time(),
        }, ensure_ascii=False, allow_nan=False), encoding="utf-8")
        if cancelled() or monotonic() >= deadline:
            if cancelled():
                result = _failure("cancelled", "USER_CANCELLED", "درخواست پیش از آغاز پردازه لغو شد.")
            else:
                result = _failure("timed_out", "COMPUTE_TIMEOUT", "مهلت پیش از آغاز پردازه پایان یافت.")
            if operation == "run_solver":
                result["data"] = {"solver_id": args["solver_id"], "parameters": args.get("parameters", {}),
                                  "seed": args.get("seed"), "backend_status": "unknown", "optimality_status": "unknown",
                                  "termination_reason": result["status"], "candidates": [],
                                  "evaluation_limit": args.get("evaluation_limit"), "worker_started": False}
            return _usage(result, start, 0, "not_applicable")
        worker = subprocess.Popen(
            [sys.executable, "-m", "p_mc_optimizer.agent.problems.worker", str(directory)],
            env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            if ownership is not None:
                ownership.child_started(worker.pid)
            (directory / "admitted").touch()
            stopped_for = _poll(worker, deadline, cancelled)
        except BaseException:
            _stop(worker)
            raise
        cleanup = 0.0
        if stopped_for is not None:
            settled, cleanup = _stop(worker)
            if not settled:
                result = _failure("outcome_unknown", "NUMERICAL_OUTCOME_UNKNOWN", "پایان پردازهٔ عددی مشاهده نشد.")
                return _usage(result, start, None, "unmetered", cleanup)
        output = directory / "result.json"
        count = _recorded_count(directory / "evaluations") if metered else None
        if stopped_for == "cancelled":
            result = _failure("cancelled", "USER_CANCELLED", "پردازهٔ عددی لغو شد.")
        elif stopped_for == "timed_out":
            result = _failure("timed_out", "COMPUTE_TIMEOUT", "پردازهٔ عددی در مهلت تعیین‌شده پایان نیافت.")
        elif worker.returncode != 0 or not output.is_file() or output.stat().st_size > MAX_RESULT_BYTES:
            result = _failure("failed", "NUMERICAL_WORKER_FAILED", "پردازهٔ عددی نتیجهٔ معتبر ثبت نکرد.")
        else:
            result = json.loads(output.read_bytes())
        if result["status"] == "rejected":
            count, accounting = 0, "not_applicable"
        else:
            accounting = "metered" if metered else "unmetered"
        if operation == "run_solver" and result.get("data") is None and result["status"] != "rejected":
            result["data"] = {
                "solver_id": args["solver_id"], "parameters": args.get("parameters", {}),
                "seed": args.get("seed"), "backend_status": "unknown", "optimality_status": "unknown",
                "termination_reason": result["status"], "candidates": [],
            }
        if operation == "run_solver" and result.get("data") is not None:
            result["data"]["evaluation_limit"] = args.get("evaluation_limit")
        return _usage(result, start, count, accounting, cleanup)


def execute(operation, problem, args, timeout, cancelled=lambda: False, *,
            data_dir=None, history_path=None, invocation_id=None, catalog_binding=None):
    start = monotonic()
    ownership = None
    try:
        if not math.isfinite(timeout) or timeout <= 0:
            raise NumericError("BUDGET_EXHAUSTED", "زمان محاسبات کافی نیست.")
        if operation not in {"run_solver", "verify_solution"}:
            raise NumericError("UNKNOWN_NUMERIC_OPERATION", "عملیات عددی ثبت نشده است.")
        if cancelled():
            return _usage(_failure("cancelled", "USER_CANCELLED", "درخواست پیش از شروع لغو شد."),
                          start, 0, "not_applicable")
        structured = isinstance(problem, dict) and problem.get("schema_version") == "agent.executable_problem/1"
        model = problem if structured else AgentProblem.model_validate(problem)
        if structured:
            if not isinstance(args.get("registered_input"), dict):
                raise NumericError("UNSUPPORTED_PROBLEM_REPRESENTATION", "مدل اجرایی به ورودی بررسی‌شدهٔ آداپتور ثبت‌شده نیاز دارد.")
            quota = args.get("evaluation_limit")
            if quota is not None or args.get("hard_fe"):
                raise NumericError("BUDGET_POLICY_INCOMPATIBLE", "این مسیر شمارش کامل ارزیابی تابع ندارد.")
            if operation == "run_solver":
                solver = args.get("solver_id")
                if solver not in structured_solver.PARAMETERS:
                    raise NumericError("SOLVER_NOT_REGISTERED", "روش ساختاری ثبت نشده است.")
                reason = structured_solver.dependency_reason()
                if reason:
                    raise NumericError(reason, "افزونهٔ ثبت‌شده در محیط موجود در دسترس نیست.")
                binding = args["registered_input"]
                reason = structured_solver.compatibility(model, solver, checker_binding=binding["checker_binding"],
                                                         input_path=Path(binding["path"]))
                if reason:
                    raise NumericError(reason, "مدل یا محیط با آداپتور ثبت‌شده سازگار نیست.")
        if invocation_id is not None:
            if data_dir is None:
                raise ValueError("Numerical invocation ID requires a data directory")
            ownership = NumericOwnership(data_dir, invocation_id)
        if operation == "run_solver" and not structured:
            solver = args.get("solver_id")
            if args.get("config_id") is not None and not mealpy_solver.is_catalog_solver(solver):
                mealpy_solver.bind_catalog_configuration(args, data_dir)
            quota = args.get("evaluation_limit")
            if quota is not None and (type(quota) is not int or quota <= 0):
                raise NumericError("INVALID_EVALUATION_LIMIT", "سقف ارزیابی باید عدد صحیح مثبت باشد.")
            if mealpy_solver.recognizes(solver):
                result = mealpy_solver.solve(
                    model, args, timeout - (monotonic() - start), cancelled,
                    data_dir=data_dir, history_path=history_path, ownership=ownership, catalog_binding=catalog_binding,
                )
                result["usage"]["compute_seconds"] = monotonic() - start
                return result
            if solver not in scipy_solver.PARAMETERS:
                raise NumericError("SOLVER_NOT_REGISTERED", "روش در رجیستری ثبت نشده است.")
            if quota is not None and solver in (scipy_solver.LP, scipy_solver.MILP):
                raise NumericError("BUDGET_POLICY_INCOMPATIBLE", "این روش شمارش کامل ارزیابی تابع ندارد.")
        return _execute_child(operation, model, args, start, timeout, cancelled, ownership)
    except ValidationError as error:
        issue = error.errors(include_input=False, include_url=False)[0]
        result = _failure("rejected", issue["type"], issue["msg"], {"path": list(issue["loc"]), **issue.get("ctx", {})})
    except NumericError as error:
        result = _failure("rejected", error.code, str(error), error.details)
    except FileExistsError:
        result = _failure("outcome_unknown", "NUMERICAL_INVOCATION_EXISTS", "این اجرای عددی قبلاً صاحب پردازه شده است.")
    except OSError as error:
        result = _failure("failed", "NUMERICAL_RUNTIME_ERROR", "فرایند محاسبات محلی قابل اجرا نیست.",
                          {"error_type": type(error).__name__})
    finally:
        if ownership is not None:
            ownership.dispatch_ended()
    return _usage(result, start, 0, "not_applicable")
