"""Child process entry point. Receives validated JSON and evaluates bounded math."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from threading import Thread
from time import monotonic, sleep

import psutil
from pydantic import ValidationError

from .expressions import NumericError
from .models import AgentProblem
from .scipy_solver import EvaluationLimit, solve
from .verification import verify


MAX_RESULT_BYTES = 32 * 1024 * 1024


class Telemetry:
    def __init__(self, path: Path, limit=None):
        self.path = path
        self.limit = limit
        self.count = 0

    def begin_objective(self):
        if self.limit is not None and self.count >= self.limit:
            raise EvaluationLimit
        self.count += 1
        pending = self.path.with_suffix(".pending")
        pending.write_text(str(self.count), encoding="ascii")
        pending.replace(self.path)


def _watch_parent(parent_pid, parent_start):
    while True:
        try:
            parent = psutil.Process(parent_pid)
            if abs(parent.create_time() - parent_start) > 0.05 or parent.status() == psutil.STATUS_ZOMBIE:
                break
        except psutil.Error:
            break
        sleep(0.10)
    os._exit(86)


def _failure(code, message, details=None, *, status="failed"):
    return {"status": status, "data": None,
            "error": {"code": code, "message_fa": message, "details": details or {}, "retryable": False}}


def main(directory):
    directory = Path(directory)
    request = json.loads((directory / "request.json").read_text(encoding="utf-8"))
    Thread(target=_watch_parent, args=(request["parent_pid"], request["parent_started"]),
           daemon=True, name="agent-numeric-parent").start()
    # The child waits until the parent records its process identity. A
    # parent that dies during startup cannot leave an untracked calculation.
    while not (directory / "admitted").is_file():
        if monotonic() >= request["deadline"]:
            return
        sleep(0.005)
    telemetry = Telemetry(directory / "evaluations", request["args"].get("evaluation_limit"))
    try:
        if monotonic() >= request["deadline"]:
            result = _failure("COMPUTE_TIMEOUT", "مهلت پردازهٔ عددی تمام شد.", status="timed_out")
        else:
            problem = AgentProblem.model_validate(request["problem"])
            if request["operation"] == "verify_solution":
                data = verify(problem, request["args"], telemetry.begin_objective)
            else:
                data = solve(problem, request["args"], request["deadline"], telemetry)
            backend = data.get("backend_status")
            if backend == "solver_error":
                result = _failure("SOLVER_EXECUTION_FAILED", "حل‌گر خطای عددی گزارش کرد.")
                result["data"] = data
            else:
                status = "partial" if backend in {"solver_stopped", "limit_reached"} else "succeeded"
                result = {"status": status, "data": data, "error": None}
    except NumericError as error:
        result = _failure(error.code, str(error), error.details, status="failed" if telemetry.count else "rejected")
    except ValidationError as error:
        detail = error.errors(include_input=False, include_url=False)[0]
        result = _failure(detail["type"], detail["msg"], {"path": list(detail["loc"]), **detail.get("ctx", {})},
                          status="rejected")
    except EvaluationLimit:
        result = _failure("BUDGET_EXHAUSTED", "بودجهٔ ارزیابی تابع تمام شد.", status="partial")
    except (ArithmeticError, ValueError, ImportError, RuntimeError) as error:
        result = _failure("NUMERICAL_EXECUTION_FAILED", "عملیات عددی به علت خطای پردازه متوقف شد.",
                          {"error_type": type(error).__name__})

    contents = json.dumps(result, ensure_ascii=False, allow_nan=False).encode("utf-8")
    if len(contents) > MAX_RESULT_BYTES:
        contents = json.dumps(_failure("NUMERICAL_RESULT_TOO_LARGE", "جزئیات عددی از سقف خروجی پردازه بیشتر است.")).encode()
    pending = directory / "result.pending"
    pending.write_bytes(contents)
    pending.replace(directory / "result.json")


if __name__ == "__main__":
    main(sys.argv[1])
