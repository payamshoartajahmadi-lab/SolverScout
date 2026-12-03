"""Run the Python child and export a bounded response from local tmpfs."""
from __future__ import annotations

import base64
import json
import os
from pathlib import PurePosixPath
import selectors
import signal
import stat
import subprocess
import sys
from time import monotonic

MiB = 1024 * 1024
LOG_LIMIT = MiB // 4
RESULT_LIMIT = 4 * MiB
ARTIFACT_LIMIT = 5 * MiB
ARTIFACT_TOTAL = 8 * MiB
MESSAGE_LIMIT = 16 * MiB
SUFFIX_MEDIA = {
    ".json": "application/json", ".csv": "text/csv", ".tsv": "text/tab-separated-values",
    ".txt": "text/plain", ".md": "text/markdown", ".png": "image/png",
}


def read_member(root_fd: int, path: str, cap: int) -> bytes:
    """Open path components relative to directory FDs, without following links."""
    parts = PurePosixPath(path).parts
    if (not path or len(path) > 240 or path.startswith("/") or "\\" in path
            or not parts or any(part in ("..", "/") for part in parts)):
        raise ValueError("invalid artifact path")
    directory = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            child = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=directory)
            os.close(directory)
            directory = child
        file_fd = os.open(parts[-1], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
        with os.fdopen(file_fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > cap:
                raise ValueError("irregular or oversized artifact")
            data = stream.read(cap + 1)
            if len(data) > cap:
                raise ValueError("oversized artifact")
            return data
    finally:
        os.close(directory)


def drain_logs(child: subprocess.Popen) -> tuple[list[bytearray], list[bool]]:
    logs = [bytearray(), bytearray()]
    truncated = [False, False]
    with selectors.DefaultSelector() as pipes:
        pipes.register(child.stdout, selectors.EVENT_READ, 0)
        pipes.register(child.stderr, selectors.EVENT_READ, 1)
        while pipes.get_map() and child.poll() is None:
            for key, _ in pipes.select(timeout=0.05):
                append_log(pipes, key, logs, truncated)
        child.wait()
        # After the main child exits, stop its same-session descendants before
        # reading output files. The container scope ends remaining processes.
        try:
            os.killpg(child.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        deadline = monotonic() + 0.2
        while pipes.get_map() and monotonic() < deadline:
            pending = pipes.select(timeout=0.05)
            if not pending:
                break
            for key, _ in pending:
                append_log(pipes, key, logs, truncated)
        for key in pipes.get_map().values():
            truncated[key.data] = True
    return logs, truncated


def append_log(pipes, key, logs, truncated) -> None:
    chunk = os.read(key.fd, 16 * 1024)
    if not chunk:
        pipes.unregister(key.fileobj)
        return
    index = key.data
    free = LOG_LIMIT - len(logs[index])
    logs[index].extend(chunk[:free])
    truncated[index] |= len(chunk) > free


def reject_constant(value: str) -> None:
    raise ValueError("non-finite JSON constant")


def collect_result() -> tuple[dict | None, list, list[str]]:
    root_fd = os.open("/work", os.O_RDONLY | os.O_DIRECTORY)
    try:
        try:
            data = json.loads(read_member(root_fd, "result.json", RESULT_LIMIT),
                              parse_constant=reject_constant)
            if not isinstance(data, dict):
                raise ValueError("invalid result object")
            targets = data.pop("artifacts")
            if not isinstance(targets, list) or len(targets) > 8:
                raise ValueError("invalid artifact count")
        except (OSError, ValueError, RecursionError, KeyError):
            return None, [], ["INVALID_RESULT_FILE"]
        files = []
        errors = []
        available = ARTIFACT_TOTAL
        seen = set()
        for target in targets:
            try:
                if not isinstance(target, dict) or set(target) != {"path", "media_type", "title"}:
                    raise ValueError("invalid artifact descriptor")
                path, media, title = (target[key] for key in ("path", "media_type", "title"))
                if (not all(isinstance(item, str) for item in (path, media, title))
                        or path in seen or len(title) > 256 or not media
                        or SUFFIX_MEDIA.get(PurePosixPath(path).suffix.lower()) != media):
                    raise ValueError("invalid artifact metadata")
                seen.add(path)
                buf = read_member(root_fd, path, min(ARTIFACT_LIMIT, available))
                available -= len(buf)
                files.append({**target, "content_b64": base64.b64encode(buf).decode("ascii")})
            except (ValueError, OSError):
                errors.append("ARTIFACT_REJECTED")
        return data, files, errors
    finally:
        os.close(root_fd)


def main() -> None:
    with subprocess.Popen([sys.executable, "-I", "-B", "/inputs/main.py"], cwd="/work",
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          start_new_session=True) as child:
        logs, truncated = drain_logs(child)
        returncode = child.wait()
    result, artifacts, errors = collect_result()
    response = {
        "protocol": "agent.python_export/1",
        "returncode": returncode,
        "result": result,
        "artifacts": artifacts,
        "errors": errors,
        "stdout_b64": base64.b64encode(logs[0]).decode("ascii"),
        "stderr_b64": base64.b64encode(logs[1]).decode("ascii"),
        "stdout_truncated": truncated[0],
        "stderr_truncated": truncated[1],
    }
    try:
        payload = json.dumps(response, ensure_ascii=False, allow_nan=False,
                             separators=(",", ":")).encode("utf-8")
    except (ValueError, RecursionError, UnicodeError):
        payload = b""
    if len(payload) > MESSAGE_LIMIT or not payload:
        response.update(result=None, artifacts=[], errors=["EXPORT_LIMIT_OR_INVALID_JSON"])
        payload = json.dumps(response, separators=(",", ":")).encode("utf-8")
    sys.stdout.buffer.write(payload)


if __name__ == "__main__":
    main()
