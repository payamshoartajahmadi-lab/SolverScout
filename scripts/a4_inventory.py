"""Offline A4 inventory for a quiescent store. Never open Repository or run a migration."""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import closing
from datetime import UTC, datetime
import json
from pathlib import Path
import sqlite3


LEGACY_STATES = {"queued", "running", "needs_input", "needs_configuration", "completed", "failed", "cancelled"}
AGENT_STATES = {"queued", "running", "waiting_user", "waiting_review", "interrupted", "completed", "failed", "cancelled"}
VERSIONS = {"1.0", "2.0", "2.1"}
EXPORTS = {"report_json", "report_html", "trials_csv", "sources_csv", "research_json",
           "evaluation_history", "numeric_diagnostic"}


def _stamp(path):
    # immutable SQLite deliberately ignores sidecars. Never ignore outstanding writes.
    for suffix in ("-wal", "-journal"):
        sidecar = path.with_name(path.name + suffix)
        if sidecar.exists() and sidecar.stat().st_size:
            raise ValueError("Use a consistent, offline SQLite snapshot without pending journal data.")
    stat = path.stat()
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def _counts(conn, sql, known):
    # Do not echo arbitrary labels, user input, job IDs, file names or credentials.
    return dict(sorted(Counter(label if label in known else "other" for label, in conn.execute(sql)).items()))


def inventory(directory: Path) -> dict:
    try:
        path = (directory / "state.sqlite3").resolve(strict=True)
    except RuntimeError:
        # Python 3.12 reports a symlink loop as RuntimeError and embeds the private path.
        raise ValueError("Invalid inventory path.") from None
    stamp = _stamp(path)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA trusted_schema=OFF")
        tables = {name for name, in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        required = {"jobs", "reports", "artifacts", "stage_executions", "trial_attempts"}
        if not required <= tables:
            raise ValueError("The legacy tables are incomplete or unrecognized.")
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        if version not in range(1, 7):
            raise ValueError("Unsupported schema version for A4 inventory.")
        legacy = {
            "jobs": _counts(conn, "SELECT job_status FROM jobs", LEGACY_STATES),
            "policy_versions": _counts(conn, "SELECT json_extract(policy,'$.policy_version') FROM jobs", VERSIONS),
            "reports": _counts(conn, "SELECT json_extract(payload,'$.schema_version') FROM reports", VERSIONS),
            "artifacts": _counts(conn, "SELECT kind FROM artifacts", EXPORTS),
            "active_leases": conn.execute(
                "SELECT count(*) FROM jobs WHERE lease_expires_at > ?", (datetime.now(UTC).isoformat(),)
            ).fetchone()[0],
            "running_qualifications": conn.execute(
                "SELECT count(*) FROM qualification_runs WHERE status='running'"
            ).fetchone()[0] if "qualification_runs" in tables else None,
            "unsettled_executions": sum(conn.execute(
                f"SELECT count(*) FROM {table} WHERE reserved_active > 0 OR execution_status='running'"
            ).fetchone()[0] for table in ("stage_executions", "trial_attempts")),
        }
        agent = None
        agent_tables = {"agent_jobs", "agent_invocations", "agent_model_calls"}
        if version >= 5 or agent_tables & tables:
            if not agent_tables <= tables:
                raise ValueError("The agent tables are incomplete.")
            agent = {
                "jobs": _counts(conn, "SELECT status FROM agent_jobs", AGENT_STATES),
                "reports": conn.execute(
                    "SELECT count(*) FROM agent_jobs WHERE json_type(document,'$.report')='object'"
                ).fetchone()[0],
                "unsettled_invocations": conn.execute(
                    "SELECT count(*) FROM agent_invocations WHERE status IN ('reserved','outcome_unknown')"
                ).fetchone()[0],
                "reserved_model_calls": conn.execute(
                    "SELECT count(*) FROM agent_model_calls WHERE status='reserved'"
                ).fetchone()[0],
            }
    if stamp != _stamp(path):
        raise ValueError("The database changed during inspection.")
    return {"sqlite_user_version": version, "legacy": legacy, "agent": agent}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, required=True, help="Stopped store or consistent offline copy")
    try:
        print(json.dumps(inventory(parser.parse_args().data_dir), sort_keys=True, indent=2))
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(2, f"Inventory unavailable ({type(exc).__name__}). Check the path, schema and offline snapshot.\n")
