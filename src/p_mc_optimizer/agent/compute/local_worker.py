"""Private supervisor for explicitly trusted local Python. Not a security sandbox."""
from __future__ import annotations

import json
import os
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import threading
from time import monotonic, sleep

import psutil

LOG_LIMIT = 256 * 1024
POLL_SECONDS = 0.02
CLEANUP_SECONDS = 2.0
DIAGNOSTIC_FILE = "python-error.json"
DIAGNOSTIC_MESSAGES = {
    NameError: "Python could not resolve a name on this line.",
    UnboundLocalError: "A local name was used before it was assigned.",
    ImportError: "Python could not resolve this import.",
    ModuleNotFoundError: "Python could not find a module required by this import.",
    SyntaxError: "Python could not parse the generated code.",
    IndentationError: "Python found inconsistent or missing indentation.",
    TabError: "Python found inconsistent use of tabs and spaces.",
    TypeError: "An operation received an incompatible type, argument, or object.",
    ValueError: "An operation rejected a value.",
    KeyError: "A mapping does not contain a requested key.",
    IndexError: "A sequence index is out of range.",
    AttributeError: "An object does not have the requested attribute.",
    ZeroDivisionError: "An operation divided by zero.",
    RuntimeError: "Python raised a runtime error.",
}


def parent_alive(identity: dict) -> bool:
    try:
        process = psutil.Process(identity["pid"])
        return (abs(process.create_time() - identity["started"]) < 0.01
                and process.status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False


def write_marker(path: Path, payload: dict) -> None:
    temporary = path.with_suffix(".pending")
    with temporary.open("x", encoding="utf-8") as file:
        json.dump(payload, file, allow_nan=False)
        file.flush()
        os.fsync(file.fileno())
    temporary.replace(path)


def stop_reason(directory: Path, request: dict) -> str | None:
    if monotonic() >= request["deadline"]:
        return "timed_out"
    if (directory / "cancel").exists() or not parent_alive(request["parent"]):
        return "cancelled"
    return None


class LogCapture:
    def __init__(self, pipe):
        self.body = bytearray()
        self.truncated = False
        self.thread = threading.Thread(target=self._read, args=(pipe,), daemon=True)
        self.thread.start()

    def _read(self, pipe):
        with pipe:
            try:
                while chunk := pipe.read1(65536):
                    remaining = LOG_LIMIT - len(self.body)
                    self.body.extend(chunk[:remaining])
                    self.truncated |= len(chunk) > remaining
            except OSError:
                self.truncated = True

    def finish(self, path: Path, deadline: float) -> tuple[bool, bool]:
        self.thread.join(timeout=max(0.0, deadline - monotonic()))
        drained = not self.thread.is_alive()
        path.write_bytes(bytes(self.body))
        return drained, self.truncated or not drained


def process_exited(child: subprocess.Popen) -> bool:
    if os.name == "nt":
        return child.poll() is not None
    # Keep the unreaped child PID allocated until its process group is cleaned.
    try:
        return psutil.Process(child.pid).status() == psutil.STATUS_ZOMBIE
    except psutil.NoSuchProcess:
        return True


def session_members(session: int):
    for process in psutil.process_iter():
        try:
            if os.getsid(process.pid) == session and process.status() != psutil.STATUS_ZOMBIE:
                yield process
        except (OSError, psutil.NoSuchProcess, psutil.AccessDenied):
            continue


def cleanup(child: subprocess.Popen, job, deadline: float) -> bool:
    if job is not None:
        job.terminate()
        while job.active() and monotonic() < deadline:
            sleep(POLL_SECONDS)
        settled = job.active() == 0
    elif os.name == "posix":
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            # On macOS killpg can return EPERM when the only member is a zombie.
            pass
        live = list(session_members(child.pid))
        while live and monotonic() < deadline:
            # The original unreaped leader prevents this session ID from
            # being reused. Also stop children that moved to another group
            # inside the same session.
            for process in live:
                try:
                    if os.getsid(process.pid) == child.pid:
                        process.kill()
                except (ProcessLookupError, PermissionError, psutil.NoSuchProcess, psutil.AccessDenied):
                    pass
            sleep(POLL_SECONDS)
            live = list(session_members(child.pid))
        settled = not live
    else:
        # Windows pre-admission failure. The bootstrap never ran the script.
        child.kill()
        settled = True
    if not settled:
        return False
    try:
        child.wait(timeout=max(0.0, deadline - monotonic()))
    except subprocess.TimeoutExpired:
        return False
    return True


def supervise(directory: Path, receipt: dict, request: dict) -> None:
    while not (directory / "admitted").is_file():
        if reason := stop_reason(directory, request):
            receipt.update(reason=reason, settled=True)
            return
        sleep(POLL_SECONDS)
    if reason := stop_reason(directory, request):
        receipt.update(reason=reason, settled=True)
        return
    work = directory / "work"
    launch = [sys.executable, "-I", "-B", __file__, "--bootstrap", str(directory)]
    job = None
    if os.name == "nt":
        # Assign Job membership before this bootstrap can run user code.
        job = WindowsJob()
    child = None
    assigned = False
    stdout = stderr = None
    receipt["reason"] = "launch_failed"
    try:
        (directory / "launching").touch(exist_ok=False)
        child = subprocess.Popen(
            launch, cwd=work, shell=False, env=dict(os.environ),
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            start_new_session=os.name == "posix",
        )
        if job is not None:
            job.assign(child.pid)
            assigned = True
            (directory / "run_gate").touch(exist_ok=False)
        receipt["launched"] = True
        stdout, stderr = LogCapture(child.stdout), LogCapture(child.stderr)
        while not process_exited(child):
            if reason := stop_reason(directory, request):
                receipt["reason"] = reason
                break
            sleep(POLL_SECONDS)
        else:
            receipt["reason"] = "finished"
    except (OSError, psutil.Error):
        receipt["reason"] = "launch_failed"
    finally:
        started = monotonic()
        deadline = started + CLEANUP_SECONDS
        try:
            receipt["settled"] = child is None or cleanup(child, job if assigned else None, deadline)
            if child is not None:
                receipt["returncode"] = child.returncode
            captures = [(stdout, "stdout"), (stderr, "stderr")]
            for capture, name in captures:
                if capture is not None:
                    drained, truncated = capture.finish(directory / f"{name}.log", deadline)
                    receipt[f"{name}_truncated"] = truncated
                    receipt["settled"] &= drained
        except (OSError, psutil.Error):
            receipt["settled"] = False
        finally:
            if job is not None:
                job.close()
            receipt["cleanup_seconds"] = monotonic() - started


def windows_run_gate(directory: Path) -> bool:
    # Wait for Job membership before loading the generated code.
    parent = psutil.Process(os.getppid())
    request = json.loads((directory / "request.json").read_text(encoding="utf-8"))
    owner = {"pid": parent.pid, "started": parent.create_time()}
    while not (directory / "run_gate").is_file():
        if not parent_alive(owner) or stop_reason(directory, request):
            return False
        sleep(POLL_SECONDS)
    return parent_alive(owner) and not stop_reason(directory, request)


def record_diagnostic(directory: Path, source: str, error: Exception) -> None:
    if type(error) not in DIAGNOSTIC_MESSAGES:
        return
    line = None
    evaluator = str(directory / "inputs" / "evaluator.py")
    if isinstance(error, SyntaxError) and error.filename in {source, evaluator}:
        line = error.lineno
        source = error.filename
    else:
        frame = error.__traceback__
        while frame is not None:
            filename = frame.tb_frame.f_code.co_filename
            if filename in {source, evaluator}:
                line = frame.tb_lineno
                source = filename
            frame = frame.tb_next
    # Exception strings and source text can contain imported data or secrets.
    # Pass only the built-in type and generated-file line to the host.
    write_marker(directory / DIAGNOSTIC_FILE,
                 {"error_type": type(error).__name__, "line": line, "source": Path(source).name})


def bootstrap(directory: Path) -> None:
    if os.name == "nt" and not windows_run_gate(directory):
        return
    source = str(directory / "inputs" / "main.py")
    sys.argv[:] = [source]
    try:
        runpy.run_path(source, run_name="__main__")
    except Exception as error:
        try:
            record_diagnostic(directory, source, error)
        except OSError:
            pass
        raise SystemExit(1) from None


def main(directory: Path) -> None:
    request = json.loads((directory / "request.json").read_text(encoding="utf-8"))
    receipt = {"version": 1, "nonce": request["nonce"], "settled": False, "launched": False,
               "reason": "launch_failed", "returncode": None, "cleanup_seconds": 0.0,
               "stdout_truncated": False, "stderr_truncated": False}
    try:
        supervise(directory, receipt, request)
    except (OSError, psutil.Error):
        receipt["settled"] = not (directory / "launching").exists()
    write_marker(directory / "completion.json", receipt)


if os.name == "nt":
    import ctypes as c
    from ctypes import wintypes as wt

    class _BasicLimits(c.Structure):
        _fields_ = [("PerProcessUserTimeLimit", c.c_longlong), ("PerJobUserTimeLimit", c.c_longlong),
                    ("LimitFlags", wt.DWORD), ("MinimumWorkingSetSize", c.c_size_t),
                    ("MaximumWorkingSetSize", c.c_size_t), ("ActiveProcessLimit", wt.DWORD),
                    ("Affinity", c.c_size_t), ("PriorityClass", wt.DWORD), ("SchedulingClass", wt.DWORD)]

    class _IoCounters(c.Structure):
        _fields_ = [(name, c.c_ulonglong) for name in (
            "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
            "ReadTransferCount", "WriteTransferCount", "OtherTransferCount",
        )]

    class _ExtendedLimits(c.Structure):
        _fields_ = [("BasicLimitInformation", _BasicLimits), ("IoInfo", _IoCounters),
                    ("ProcessMemoryLimit", c.c_size_t), ("JobMemoryLimit", c.c_size_t),
                    ("PeakProcessMemoryUsed", c.c_size_t), ("PeakJobMemoryUsed", c.c_size_t)]

    class _BasicAccounting(c.Structure):
        _fields_ = [("TotalUserTime", c.c_longlong), ("TotalKernelTime", c.c_longlong),
                    ("ThisPeriodTotalUserTime", c.c_longlong), ("ThisPeriodTotalKernelTime", c.c_longlong),
                    ("TotalPageFaultCount", wt.DWORD), ("TotalProcesses", wt.DWORD),
                    ("ActiveProcesses", wt.DWORD), ("TotalTerminatedProcesses", wt.DWORD)]

    _kernel = c.WinDLL("kernel32", use_last_error=True)
    _API = {
        "CreateJobObjectW": ([c.c_void_p, wt.LPCWSTR], wt.HANDLE),
        "SetInformationJobObject": ([wt.HANDLE, c.c_int, c.c_void_p, wt.DWORD], wt.BOOL),
        "AssignProcessToJobObject": ([wt.HANDLE, wt.HANDLE], wt.BOOL),
        "TerminateJobObject": ([wt.HANDLE, wt.UINT], wt.BOOL),
        "QueryInformationJobObject": ([wt.HANDLE, c.c_int, c.c_void_p, wt.DWORD, c.c_void_p], wt.BOOL),
        "OpenProcess": ([wt.DWORD, wt.BOOL, wt.DWORD], wt.HANDLE),
        "CloseHandle": ([wt.HANDLE], wt.BOOL),
    }
    for _name, (_args, _result) in _API.items():
        _function = getattr(_kernel, _name)
        _function.argtypes = _args
        _function.restype = _result

    def _checked(result):
        if not result:
            raise c.WinError(c.get_last_error())
        return result

    class WindowsJob:
        def __init__(self):
            self.handle = _checked(_kernel.CreateJobObjectW(None, None))
            limits = _ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
            try:
                _checked(_kernel.SetInformationJobObject(self.handle, 9, c.byref(limits), c.sizeof(limits)))
            except BaseException:
                self.close()
                raise

        def assign(self, pid):
            handle = _checked(_kernel.OpenProcess(0x0001 | 0x0100, False, pid))  # TERMINATE | SET_QUOTA
            try:
                _checked(_kernel.AssignProcessToJobObject(self.handle, handle))
            finally:
                _kernel.CloseHandle(handle)

        def terminate(self):
            if self.active():
                _checked(_kernel.TerminateJobObject(self.handle, 1))

        def active(self):
            counts = _BasicAccounting()
            _checked(_kernel.QueryInformationJobObject(self.handle, 1, c.byref(counts), c.sizeof(counts), None))
            return counts.ActiveProcesses

        def close(self):
            _kernel.CloseHandle(self.handle)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--bootstrap":
        bootstrap(Path(sys.argv[2]))
    else:
        main(Path(sys.argv[1]))
