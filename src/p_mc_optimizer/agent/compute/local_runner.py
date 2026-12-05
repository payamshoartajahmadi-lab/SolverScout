"""Run explicitly trusted Python in the application interpreter, with process ownership."""
from __future__ import annotations

import base64
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
import json
import math
import os
from pathlib import Path, PurePosixPath
import platform
import secrets
import shutil
import stat
import subprocess
import sys
from time import monotonic, sleep

from filelock import FileLock, Timeout
import psutil

from p_mc_optimizer.domain.models import strict_json_loads

from . import runtime_helper as helper
from .docker_runner import (
    MAX_ARTIFACT, MAX_ARTIFACTS_BYTES, MAX_CODE, MAX_LOG, MAX_MESSAGE, MAX_RESULT,
    MEDIA, READY_LIBRARIES, ExportContractError, _decode_export, _stage_inputs, missing_result_details,
)
from .local_worker import CLEANUP_SECONDS, DIAGNOSTIC_FILE, DIAGNOSTIC_MESSAGES, POLL_SECONDS, write_marker

WORKER = Path(__file__).with_name("local_worker.py")
KEEP_ENV = frozenset({"SYSTEMROOT", "WINDIR", "SYSTEMDRIVE", "COMSPEC", "PATHEXT",
                      "LANG", "LC_ALL", "LC_CTYPE"})
BUILD_BACKEND = "local_process"
SAFE_DIAGNOSTICS = {kind.__name__: message for kind, message in DIAGNOSTIC_MESSAGES.items()}


def _binding(data_dir: Path | None) -> str:
    location = "" if data_dir is None else str(Path(data_dir).resolve())
    account = str(os.getuid()) if hasattr(os, "getuid") else os.environ.get("USERNAME", "")
    return sha256("\0".join((BUILD_BACKEND, platform.system(), platform.node(),
                             platform.machine(), account, location)).encode()).hexdigest()


def health(data_dir: Path | None = None) -> dict:
    versions = {}
    for name in READY_LIBRARIES:
        try:
            versions[name] = version(name)
        except PackageNotFoundError:
            continue
    ready = bool(sys.executable and Path(sys.executable).is_file()
                 and WORKER.is_file() and os.name in {"posix", "nt"})
    return {
        "backend": BUILD_BACKEND, "available": ready,
        "reason_code": None if ready else "LOCAL_PROCESS_UNAVAILABLE",
        "runtime_binding": _binding(data_dir) if ready else None,
        "architecture": f"{platform.system().lower()}/{platform.machine()}",
        "python_version": platform.python_version(), "sandbox": False,
        "image_id": None, "libraries": versions,
    }


def _location(data_dir: Path, job: str, invocation: str) -> Path:
    key = sha256(json.dumps([job, invocation], separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    return Path(data_dir).resolve() / "agent-runtime" / "local-python" / key


def _environment(directory: Path) -> dict:
    env = {name: value for name, value in os.environ.items() if name.upper() in KEEP_ENV}
    home = directory / "home"
    temporary = directory / "tmp"
    for path in (home, temporary):
        path.mkdir(mode=0o700)
    env.update({
        "PATH": os.pathsep.join((str(Path(sys.executable).parent), os.defpath)),
        "HOME": str(home), "USERPROFILE": str(home), "APPDATA": str(home), "LOCALAPPDATA": str(home),
        "TMPDIR": str(temporary), "TMP": str(temporary), "TEMP": str(temporary),
        "MPLCONFIGDIR": str(temporary / "matplotlib"), "MPLBACKEND": "Agg",
        "OMP_NUM_THREADS": "1", "OPENBLAS_NUM_THREADS": "1", "MKL_NUM_THREADS": "1",
        "SOLVERSCOUT_INPUTS": str(directory / "inputs"),
        "SOLVERSCOUT_WORK": str(directory / "work"),
        "SOLVERSCOUT_CONTEXT": str(directory / "inputs" / "context.json"),
    })
    return env


def _regular_file(root: Path, relative: str, cap: int) -> bytes:
    candidate = PurePosixPath(relative)
    if (candidate.is_absolute() or not candidate.parts or ".." in candidate.parts
            or "\\" in relative or ":" in relative or len(relative) > 240):
        raise ValueError("Invalid relative path")
    metadata = root.lstat()
    if (not stat.S_ISDIR(metadata.st_mode) or getattr(metadata, "st_file_attributes", 0) & 0x400
            or root.resolve() != root):
        raise ValueError("Invalid artifact root")
    path = root
    for part in candidate.parts:
        path = path / part
        metadata = path.lstat()
        if path.is_symlink() or getattr(metadata, "st_file_attributes", 0) & 0x400:
            raise ValueError("Links and Windows reparse points are not valid artifacts")
    if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size > cap:
        raise ValueError("Irregular or oversized artifact")
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("Artifact leaves its work directory")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        metadata = os.fstat(stream.fileno())
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_size > cap:
            raise ValueError("Irregular or oversized artifact")
        data = stream.read(cap + 1)
    if len(data) > cap:
        raise ValueError("Artifact exceeds size limit")
    return data


def _result_files(work: Path, diagnostics=None) -> tuple[dict | None, list, list]:
    try:
        result = strict_json_loads(_regular_file(work, "result.json", MAX_RESULT), limit=MAX_RESULT)
    except (OSError, ValueError, UnicodeError, RecursionError) as exc:
        if diagnostics is not None:
            diagnostics.update(missing_result_details(definite=isinstance(exc, FileNotFoundError)))
        return None, [], ["INVALID_RESULT_FILE"]
    details = None
    metadata = None
    if not isinstance(result, dict):
        details = helper.issue(("result.json",), "JSON object", helper.type_name(result))
    elif "artifacts" not in result:
        details = helper.issue(("artifacts",), "required field", "missing", "missing_field")
    else:
        metadata = result.pop("artifacts")
        if not isinstance(metadata, list):
            details = helper.issue(("artifacts",), "array", helper.type_name(metadata))
        elif len(metadata) > 8:
            details = helper.issue(("artifacts",), "size within contract limits", "array", "size_limit")
    if details:
        if diagnostics is not None:
            diagnostics.update(details)
        return None, [], ["INVALID_RESULT_FILE"]
    exported = []
    errors = []
    remaining = MAX_ARTIFACTS_BYTES
    seen = set()
    for entry in metadata:
        try:
            if not isinstance(entry, dict) or set(entry) != {"path", "title", "media_type"}:
                raise ValueError("Invalid descriptor")
            name, title, media = (entry[key] for key in ("path", "title", "media_type"))
            if not all(isinstance(value, str) for value in (name, title, media)):
                raise ValueError("Invalid descriptor")
            path = PurePosixPath(name)
            if path in seen or len(title) > 256 or not media or MEDIA.get(path.suffix.lower()) != media:
                raise ValueError("Invalid descriptor")
            data = _regular_file(work, name, min(remaining, MAX_ARTIFACT))
            remaining -= len(data)
            seen.add(path)
            exported.append({**entry, "content_b64": base64.b64encode(data).decode("ascii")})
        except (OSError, ValueError):
            errors.append("ARTIFACT_REJECTED")
    return result, exported, errors


def _error(code: str, details=None) -> dict:
    messages = {
        "COMPUTE_RUNTIME_UNAVAILABLE": "پردازهٔ Python محلی آماده نیست.",
        "PYTHON_INPUT_REJECTED": "کد یا فایل ورودی شرایط اجرا را ندارد.",
        "PYTHON_LAUNCH_FAILED": "پردازهٔ Python محلی راه‌اندازی نشد.",
        "PYTHON_TIMEOUT": "مهلت اجرای پردازهٔ Python به پایان رسید.",
        "PYTHON_CANCELLED": "اجرای پردازهٔ Python لغو شد.",
        "PYTHON_EXPORT_INVALID": "خروجی Python با قرارداد فایل نتیجه سازگار نیست.",
        "PYTHON_PARTIAL": "بخشی از خروجی Python قابل ارائه است.",
        "PYTHON_CHILD_FAILED": "کد Python با خطا خاتمه یافت.",
        "TOOL_OUTCOME_UNKNOWN": "پایان قطعی پردازهٔ Python هنوز احراز نشده است.",
    }
    return {"code": code, "message_fa": messages[code], "details": details or {}, "retryable": False}


def _response(start, status, code=None, cleanup=0.0, launched=False, details=None, **extra):
    return {"backend": BUILD_BACKEND, "status": status, "result": None, "artifacts": [],
            "stdout": "", "stderr": "", "stdout_truncated": False, "stderr_truncated": False,
            "elapsed_seconds": monotonic() - start, "cleanup_seconds": cleanup,
            "error": _error(code, details) if code else None, "image_id": None,
            "objective_evaluations": None, "evaluation_accounting": "unmetered" if launched else "not_applicable",
            **extra}


def _export(directory: Path, receipt: dict, allowed_aliases) -> dict:
    diagnostics = {}
    result, artifacts, errors = _result_files(directory / "work", diagnostics)
    if diagnostics:
        raise ExportContractError(diagnostics)
    logs = {}
    for name in ("stdout", "stderr"):
        try:
            content = _regular_file(directory, name + ".log", MAX_LOG)
        except FileNotFoundError:
            content = b""
        logs[name + "_b64"] = base64.b64encode(content).decode("ascii")
        logs[name + "_truncated"] = receipt[name + "_truncated"]
    export = {"protocol": "agent.python_export/1", "returncode": receipt["returncode"],
              "result": result, "artifacts": artifacts, "errors": errors, **logs}
    payload = json.dumps(export, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
    if len(payload) > MAX_MESSAGE:
        raise ValueError("Python export exceeds limit")
    return _decode_export(payload, allowed_aliases)


def _receipt(directory: Path, nonce: str) -> dict | None:
    try:
        item = json.loads(_regular_file(directory, "completion.json", 4096))
        if (item["version"] != 1 or item["nonce"] != nonce
                or item["reason"] not in {"finished", "launch_failed", "cancelled", "timed_out"}
                or any(type(item[key]) is not bool for key in
                       ("settled", "launched", "stdout_truncated", "stderr_truncated"))
                or type(item["cleanup_seconds"]) not in (int, float)
                or not math.isfinite(item["cleanup_seconds"]) or item["cleanup_seconds"] < 0
                or (item["returncode"] is not None and type(item["returncode"]) is not int)):
            return None
        return item
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _child_failure_details(directory: Path, details: dict) -> dict:
    try:
        item = json.loads(_regular_file(directory, DIAGNOSTIC_FILE, 256))
        if not isinstance(item, dict) or set(item) != {"error_type", "line"}:
            return details
        error_type, line = item["error_type"], item["line"]
        if (not isinstance(error_type, str) or error_type not in SAFE_DIAGNOSTICS
                or (line is not None and (type(line) is not int or not 1 <= line <= MAX_CODE + 1))):
            return details
    except (OSError, ValueError):
        return details
    return dict(details, diagnostic={"error_type": error_type, "line": line,
                                     "message": SAFE_DIAGNOSTICS[error_type]})


def _finish(directory: Path, start: float, receipt: dict | None, allowed_aliases=()):
    if receipt is None or not receipt["settled"]:
        return _response(start, "outcome_unknown", "TOOL_OUTCOME_UNKNOWN",
                         receipt["cleanup_seconds"] if receipt else 0.0, launched=True)
    launched = receipt["launched"]
    cleanup = receipt["cleanup_seconds"]
    reason = receipt["reason"]
    status, code = {
        "finished": ("succeeded", None), "launch_failed": ("failed", "PYTHON_LAUNCH_FAILED"),
        "timed_out": ("timed_out", "PYTHON_TIMEOUT"), "cancelled": ("cancelled", "PYTHON_CANCELLED"),
    }[reason]
    if not launched:
        return _response(start, status, code, cleanup)
    try:
        export = _export(directory, receipt, allowed_aliases)
    except (OSError, ValueError, TypeError, RecursionError, UnicodeError) as exc:
        details = exc.details if isinstance(exc, ExportContractError) else (
            helper.issue(("result.json",), "valid result.json", "other", "invalid_result_file"))
        if receipt["returncode"]:
            details["child_exit_code"] = receipt["returncode"]
        if code is None:
            status = "failed"
            code = ("PYTHON_CHILD_FAILED" if receipt["returncode"] and details["issue"] == "missing_result_file"
                    else "PYTHON_EXPORT_INVALID")
        if code == "PYTHON_CHILD_FAILED":
            details = _child_failure_details(directory, details)
        return _response(start, status, code, cleanup, launched=True, details=details)
    details = None
    if reason == "finished":
        if export["returncode"] != 0:
            code = "PYTHON_CHILD_FAILED"
            details = _child_failure_details(directory, {"child_exit_code": export["returncode"]})
            export["stderr"] = ""
        elif export["result"] is None:
            code = "PYTHON_EXPORT_INVALID"
        elif export["export_errors"] or export["stdout_truncated"] or export["stderr_truncated"]:
            code = "PYTHON_PARTIAL"
        if code:
            status = "partial" if export["result"] is not None else "failed"
    return _response(start, status, code, cleanup, launched=True, details=details, **export)


def _cleanup_files(directory: Path) -> None:
    if directory.resolve() != directory:
        return

    def writable(function, name, exc):
        path = Path(name)
        if path.is_symlink():
            return
        try:
            path.chmod(stat.S_IWRITE | stat.S_IREAD)
            function(name)
        except OSError:
            pass

    for name in ("inputs", "work", "tmp", "home"):
        path = directory / name
        try:
            if path.is_symlink() or path.is_junction():
                path.unlink()
            elif path.exists():
                shutil.rmtree(path, onexc=writable)
        except OSError:
            continue
    for name in ("stdout.log", "stderr.log", DIAGNOSTIC_FILE, "python-error.pending"):
        try:
            (directory / name).unlink(missing_ok=True)
        except OSError:
            pass


def execute(*, code: str, artifacts: dict[str, Path], problem: dict | None, seed: int,
            timeout: float, cancelled, job_id: str, invocation_id: str, data_dir: Path,
            runtime_binding: str | None = None, artifact_aliases: dict[str, str] | None = None) -> dict:
    start = monotonic()
    runtime = health(data_dir)
    if not runtime["available"] or runtime_binding not in {None, runtime["runtime_binding"]}:
        return _response(start, "rejected", "COMPUTE_RUNTIME_UNAVAILABLE",
                         details={"reason_code": runtime["reason_code"] or "LOCAL_RUNTIME_CHANGED"})
    try:
        encoded = code.encode("utf-8")
        if not encoded or len(encoded) > MAX_CODE or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("Invalid execution input")
    except (ValueError, UnicodeError):
        return _response(start, "rejected", "PYTHON_INPUT_REJECTED")
    directory = _location(data_dir, job_id, invocation_id)
    try:
        directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    except FileExistsError:
        return _response(start, "outcome_unknown", "TOOL_OUTCOME_UNKNOWN",
                         details={"reason_code": "LOCAL_INVOCATION_EXISTS"})
    except OSError:
        return _response(start, "rejected", "PYTHON_INPUT_REJECTED")
    try:
        with FileLock(str(directory / "owner.lock"), timeout=0):
            result = _dispatch(directory, start, min(timeout, 60), cancelled, encoded, artifacts, problem, seed,
                               artifact_aliases)
            if result["status"] != "outcome_unknown":
                _cleanup_files(directory)
            return result
    except (OSError, Timeout):
        return _response(start, "outcome_unknown", "TOOL_OUTCOME_UNKNOWN")


def _dispatch(directory, start, timeout, cancelled, code, artifacts, problem, seed, artifact_aliases):
    nonce = secrets.token_hex(16)
    deadline = start + timeout
    work = directory / "work"
    try:
        work.mkdir(mode=0o700)
        _stage_inputs(directory / "inputs", code, artifacts, problem, seed, local_paths=True,
                      artifact_aliases=artifact_aliases)
        env = _environment(directory)
        request = {"nonce": nonce, "parent": {"pid": os.getpid(), "started": psutil.Process().create_time()},
                   "deadline": deadline}
        write_marker(directory / "request.json", request)
    except (OSError, ValueError, TypeError, psutil.Error):
        return _response(start, "rejected", "PYTHON_INPUT_REJECTED")
    if cancelled():
        return _response(start, "cancelled", "PYTHON_CANCELLED")
    if monotonic() >= deadline:
        return _response(start, "timed_out", "PYTHON_TIMEOUT")
    try:
        worker = subprocess.Popen([sys.executable, "-I", "-B", str(WORKER), str(directory)],
                                  shell=False, env=env, cwd=work, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        return _response(start, "failed", "PYTHON_LAUNCH_FAILED")
    try:
        # Keep generated code behind a durable hand-off marker until the
        # parent has saved the supervisor identity.
        identity = {"pid": worker.pid, "started": psutil.Process(worker.pid).create_time()}
        write_marker(directory / "supervisor.json", identity)
        (directory / "admitted").touch(exist_ok=False)
    except (OSError, psutil.Error):
        worker.kill()
        worker.wait()
        return _response(start, "failed", "PYTHON_LAUNCH_FAILED")
    stop_at = deadline + CLEANUP_SECONDS + 0.4
    while worker.poll() is None and monotonic() < stop_at:
        if cancelled():
            (directory / "cancel").touch()
            stop_at = min(stop_at, monotonic() + CLEANUP_SECONDS + 0.4)
        sleep(POLL_SECONDS)
    receipt = _receipt(directory, nonce)
    if receipt is None and worker.poll() is not None and not (directory / "launching").exists():
        return _response(start, "failed", "PYTHON_LAUNCH_FAILED")
    return _finish(directory, start, receipt, artifact_aliases or ())


def reconcile(*, job_id: str, invocation_id: str, data_dir: Path,
              runtime_binding: str | None = None) -> dict:
    """Reconcile receipt evidence without sending a signal to an unowned PID."""
    unknown = {"status": "outcome_unknown", "error": _error("TOOL_OUTCOME_UNKNOWN")}
    known = {"status": "reconciled", "result_recovered": False, "error": None}
    if runtime_binding not in {None, _binding(data_dir)}:
        return unknown
    directory = _location(data_dir, job_id, invocation_id)
    if not directory.exists():
        return known  # Admission creates the directory before spawning a supervisor.
    try:
        with FileLock(str(directory / "owner.lock"), timeout=0):
            if (directory / "admitted").exists():
                request = json.loads(_regular_file(directory, "request.json", 4096))
                (directory / "cancel").touch()
                limit = monotonic() + CLEANUP_SECONDS + 0.4
                while monotonic() < limit:
                    receipt = _receipt(directory, request["nonce"])
                    if receipt is not None and receipt["settled"]:
                        break
                    sleep(POLL_SECONDS)
                else:
                    # An interrupted supervisor may have failed before
                    # authorizing any child. Otherwise require its receipt.
                    if (directory / "launching").exists() or not (directory / "cancel").exists():
                        return unknown
                    from .local_worker import parent_alive
                    if parent_alive(json.loads(_regular_file(directory, "supervisor.json", 4096))):
                        return unknown
            _cleanup_files(directory)
            return known
    except (OSError, ValueError, TypeError, KeyError, Timeout, psutil.Error):
        return unknown
