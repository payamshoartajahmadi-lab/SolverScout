"""Runtime-generated process ownership used to reconcile interrupted calculations."""

import json
from pathlib import Path
from uuid import UUID

import psutil


def _record_path(data_dir, invocation_id):
    identity = UUID(invocation_id)
    if str(identity) != invocation_id or identity.version != 4:
        raise ValueError("Invalid invocation ID")
    return Path(data_dir) / "agent-runtime" / "numeric" / f"{identity}.json"


def _identity(pid):
    try:
        return {"pid": pid, "started": psutil.Process(pid).create_time()}
    except psutil.NoSuchProcess:
        return None


def _active(entry):
    if entry is None:
        return False
    try:
        process = psutil.Process(entry["pid"])
        return (abs(process.create_time() - entry["started"]) < 0.01
                and process.status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False
    except (psutil.AccessDenied, ValueError, TypeError, KeyError):
        return True


class NumericOwnership:
    def __init__(self, data_dir, invocation_id):
        self.path = _record_path(data_dir, invocation_id)
        parent = psutil.Process()
        self.record = {"parent": {"pid": parent.pid, "started": parent.create_time()},
                       "child": None, "dispatch_ended": False}
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        # Reject repeated process admission at the owner boundary as well as
        # in SQLite. The first admitted process owns this ID and its outcome.
        with self.path.open("x", encoding="utf-8") as output:
            json.dump(self.record, output)

    def _save(self):
        pending = self.path.with_suffix(".pending")
        pending.write_text(json.dumps(self.record), encoding="utf-8")
        pending.replace(self.path)

    def child_started(self, pid):
        self.record["child"] = _identity(pid)
        self._save()

    def dispatch_ended(self):
        self.record["dispatch_ended"] = True
        self._save()


def reconcile(data_dir, invocation_id):
    try:
        path = _record_path(data_dir, invocation_id)
        state = json.loads(path.read_text(encoding="utf-8"))
        if set(state) != {"parent", "child", "dispatch_ended"}:
            return False
        if not state["dispatch_ended"] and _active(state["parent"]):
            return False
        return not _active(state["child"])
    except FileNotFoundError:
        # No child can be dispatched until the owner record is created.
        return True
    except (OSError, TypeError, KeyError, ValueError):
        return False
