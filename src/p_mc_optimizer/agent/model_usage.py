"""Project trusted model provenance without reclassifying historical records."""
import json

from . import storage as db

MODES = {"live_api", "offline_fixture", "replay", "unknown_legacy"}


def provenance(metadata, status=None):
    mode = metadata.get("execution_mode")
    if not isinstance(mode, str) or mode not in MODES:
        mode = "unknown_legacy"
    dispatch = metadata.get("dispatch_started")
    received = metadata.get("response_received")
    return {
        "execution_mode": mode,
        "dispatch_started": dispatch if isinstance(dispatch, bool) else None,
        "response_received": received if isinstance(received, bool) else status in {"processed", "received"},
    }


def model_counts(records):
    dispatches = [provenance(json.loads(row["metadata"]), row["status"]) for row in records]
    return {
        "model_call_records": len(dispatches),
        "live_api_attempts": sum(row["execution_mode"] == "live_api" and row["dispatch_started"] is True
                                 for row in dispatches),
        "offline_model_calls": sum(row["execution_mode"] == "offline_fixture" and row["dispatch_started"] is True
                                   for row in dispatches),
        "unknown_model_calls": sum(row["execution_mode"] == "unknown_legacy" for row in dispatches),
        "replay_model_calls": sum(row["execution_mode"] == "replay" for row in dispatches),
        "responses_received": sum(row["response_received"] for row in dispatches),
    }


def update_provenance(conn, call_id, **changes):
    row = conn.execute("SELECT metadata FROM agent_model_calls WHERE id=?", (call_id,)).fetchone()
    metadata = json.loads(row["metadata"])
    conn.execute("UPDATE agent_model_calls SET metadata=? WHERE id=?",
                 (db.dump({**metadata, **changes}), call_id))
