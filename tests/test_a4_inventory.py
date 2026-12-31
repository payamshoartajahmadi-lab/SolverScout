"""Inspect only stopped, synthetic stores. The inspector never initializes or upgrades them."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

import pytest

from p_mc_optimizer.persistence import Repository
from p_mc_optimizer.persistence.schema import BASE_SCHEMA, SCHEMA_VERSION
from scripts.a4_inventory import inventory


def snapshot(folder):
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir() if p.is_file()}


def test_cli_rejects_loop_without_printing_private_path(tmp_path):
    directory = tmp_path / "private-store-name"
    directory.mkdir()
    link = directory / "state.sqlite3"
    try:
        link.symlink_to(link.name)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"Symlinks unavailable on this filesystem ({type(exc).__name__})")
    script = Path(__file__).resolve().parents[1] / "scripts" / "a4_inventory.py"
    result = subprocess.run([sys.executable, "-B", str(script), "--data-dir", str(directory)],
                            capture_output=True, text=True, timeout=10)
    assert result.returncode == 2 and result.stdout == ""
    assert "Inventory unavailable" in result.stderr
    assert "Traceback" not in result.stderr and directory.name not in result.stderr
    assert list(directory.iterdir()) == [link] and link.readlink() == Path(link.name)


def test_legacy_tables_do_not_require_agent_or_migration(tmp_path):
    with closing(sqlite3.connect(tmp_path / "state.sqlite3")) as conn:
        conn.executescript(BASE_SCHEMA + "\nPRAGMA user_version=4;")
    before = snapshot(tmp_path)
    data = inventory(tmp_path)
    assert data["sqlite_user_version"] == 4 and data["agent"] is None
    assert not data["legacy"]["jobs"] and data["legacy"]["unsettled_executions"] == 0
    assert snapshot(tmp_path) == before


def test_pending_counts_do_not_export_private_content(tmp_path):
    repo = Repository(tmp_path)
    with repo.transaction() as conn:
        conn.execute("""INSERT INTO agent_jobs VALUES
            ('private-id','waiting_review','{"input":"private-value"}'),
            ('private-id2','private-state','{"report":{"text":"private-note"}}')""")
        for status in ("reserved", "outcome_unknown", "failed"):
            conn.execute("""INSERT INTO agent_invocations VALUES
                (?, 'private-id', 'msg', ?, 'run_solver', '{}', ?, 0, 0, NULL, 'now')""", (status, status, status))
        conn.execute("""INSERT INTO agent_model_calls VALUES
            ('id','private-id','test','reserved','private-prompt',NULL,'{}','now')""")
    before = snapshot(tmp_path)
    data = inventory(tmp_path)
    assert data["sqlite_user_version"] == SCHEMA_VERSION
    assert data["agent"] == {"jobs": {"waiting_review": 1, "other": 1}, "reports": 1,
                             "unsettled_invocations": 2, "reserved_model_calls": 1}
    assert data["legacy"]["active_leases"] == data["legacy"]["running_qualifications"] == 0
    assert "private" not in json.dumps(data)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("suffix", ["-wal", "-journal"])
def test_incomplete_snapshot_is_not_silently_counted(tmp_path, suffix):
    Repository(tmp_path)
    (tmp_path / ("state.sqlite3" + suffix)).write_bytes(b"pending")
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="offline SQLite"):
        inventory(tmp_path)
    assert snapshot(tmp_path) == before


def test_missing_and_unrecognized_stores_are_never_initialized(tmp_path):
    with pytest.raises(FileNotFoundError):
        inventory(tmp_path)
    assert not list(tmp_path.iterdir())
    path = tmp_path / "state.sqlite3"
    with closing(sqlite3.connect(path)) as conn:
        conn.executescript("CREATE TABLE unrelated(id TEXT);")
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="legacy tables"):
        inventory(tmp_path)
    assert snapshot(tmp_path) == before


def test_partial_agent_tables_are_not_reported_as_no_pending_work(tmp_path):
    with closing(sqlite3.connect(tmp_path / "state.sqlite3")) as conn:
        conn.executescript(BASE_SCHEMA + "\nPRAGMA user_version=4; CREATE TABLE agent_jobs(id TEXT);")
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match="agent tables"):
        inventory(tmp_path)
    assert snapshot(tmp_path) == before


@pytest.mark.parametrize("version,reason", [(5, "agent tables"), (6, "agent tables"), (7, "Unsupported")])
def test_missing_agent_schema_or_unknown_version_is_not_an_empty_archive(tmp_path, version, reason):
    with closing(sqlite3.connect(tmp_path / "state.sqlite3")) as conn:
        conn.executescript(BASE_SCHEMA + f"\nPRAGMA user_version={version};")
    before = snapshot(tmp_path)
    with pytest.raises(ValueError, match=reason):
        inventory(tmp_path)
    assert snapshot(tmp_path) == before
