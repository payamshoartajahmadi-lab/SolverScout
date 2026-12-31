"""A4 review on disposable stores. Run with Python 3.12 from an intact repository."""
from contextlib import closing
import ast
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from scripts.a4_inventory import inventory
from p_mc_optimizer import __main__ as cli
from p_mc_optimizer.persistence import Repository
from p_mc_optimizer.agent.engine import COMPUTE, computation_lock
from p_mc_optimizer.agent import storage


def git(*args):
    return subprocess.check_output(["git", *args], text=True).strip()


def extract(rev, file, name):
    """Parse historical schema literals without executing historical code."""
    source = git("show", rev + ":src/p_mc_optimizer/" + file + ".py")

    def literal(expr):
        if isinstance(expr, ast.BinOp) and isinstance(expr.op, ast.Add):
            return literal(expr.left) + literal(expr.right)
        if isinstance(expr, ast.Name):
            return extract(rev, file, expr.id)
        return ast.literal_eval(expr)

    return next(literal(x.value) for x in ast.parse(source).body if isinstance(x, ast.Assign)
                and getattr(x.targets[0], "id", "") == name)


def historical(rev):
    version = extract(rev, "persistence/schema", "SCHEMA_VERSION")
    catalog = version >= 3 or rev == "7685600"
    with TemporaryDirectory() as root:
        root = Path(root)
        path = root / "state.sqlite3"
        with closing(sqlite3.connect(path)) as db:
            db.executescript(extract(rev, "persistence/schema", "BASE_SCHEMA"))
            if catalog:
                db.executescript(extract(rev, "catalog/store", "CATALOG_SCHEMA"))
            if version >= 5:
                db.executescript(extract(rev, "agent/storage", "SCHEMA"))
                db.execute("""INSERT INTO agent_jobs VALUES
                    ('private-job', 'waiting_user', '{"report":{"content":"private"}}')""")
            db.execute("PRAGMA user_version=" + str(version))
            db.execute("""INSERT INTO jobs(job_id,input,policy,job_status,phase,created_at,updated_at)
                VALUES ('private-id','{"text":"secret"}','{"policy_version":"1.0"}','needs_input','intake','a','a')""")
            db.execute("""INSERT INTO reports VALUES ('private-id','{"schema_version":"1.0","text":"secret"}','[]','a')""")
            db.commit()
        before = path.read_bytes()
        result = inventory(root)
        assert result["sqlite_user_version"] == version
        assert result["legacy"]["jobs"] == {"needs_input": 1}
        assert result["legacy"]["reports"] == {"1.0": 1}
        assert result["legacy"]["running_qualifications"] == (0 if catalog else None)
        if version >= 5:
            assert result["agent"]["jobs"] == {"waiting_user": 1} and result["agent"]["reports"] == 1
        else:
            assert result["agent"] is None
        assert before == path.read_bytes() and list(root.iterdir()) == [path]
        assert not any(private in json.dumps(result) for private in ("private", "secret"))
        return dict(revision=git("rev-parse", rev), version=version, catalog=catalog, status="PASS")


def admitted(*args, **kwargs):
    # The dispatcher reached the callback. No actual solve, benchmark or job.
    raise ValueError("PROBE_ADMITTED")


def cli_cases(root):
    results = []
    args = {"solve": ["--problem", "examples/sphere_2d.json"], "benchmark": ["--manifest", "unused.json"]}
    with patch.object(cli, "solve", side_effect=admitted) as solve, \
            patch("p_mc_optimizer.benchmarks.run_benchmark", side_effect=admitted) as bench:
        for tool in [*sorted(COMPUTE), "read_data"]:
            for state in ("reserved", "outcome_unknown", "failed"):
                repo = Repository(root / str(uuid4()))
                job = str(uuid4())
                with repo.transaction() as conn:
                    conn.execute("INSERT INTO agent_jobs VALUES (?,?,?)", (
                        job, "interrupted", storage.dump({"job_id": job, "status": "interrupted"})))
                    conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                                 (str(uuid4()), job, "msg", "call", tool, "{}", state, 0, 0, None, "now"))
                for name, callback in (("solve", solve), ("benchmark", bench)):
                    callback.reset_mock()
                    blocked = tool != "read_data" and state != "failed"
                    code = cli.main(["--data-dir", str(repo.data_dir), name, *args[name]])
                    assert (code, callback.call_count) == ((3, 0) if blocked else (2, 1))
                    assert not repo.list_jobs()
                    results.append(dict(command=name, tool=tool, reservation=state, blocked=blocked, status="PASS"))
        repo = Repository(root / "other-process")
        child = """import sys
from pathlib import Path
from types import SimpleNamespace
from p_mc_optimizer.agent.engine import computation_lock
with computation_lock(SimpleNamespace(data_dir=Path(sys.argv[1]))):
    print('ready', flush=True)
    sys.stdin.readline()
"""
        with subprocess.Popen([sys.executable, "-B", "-c", child, str(repo.data_dir)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as held:
            try:
                assert held.stdout.readline().strip() == "ready"
                for name, callback in (("solve", solve), ("benchmark", bench)):
                    callback.reset_mock()
                    assert cli.main(["--data-dir", str(repo.data_dir), name, *args[name]]) == 3
                    assert not callback.called and not repo.list_jobs()
                    results.append(dict(command=name, reservation="lock_in_another_process", blocked=True, status="PASS"))
            finally:
                held.communicate(input="\n", timeout=20)
        assert held.returncode == 0
        with computation_lock(repo):
            pass
    return results


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    versions = [historical(key) for key in ("ba296dc", "e67a610", "7685600", "d7298f0", "9646518", "6a50e38", "0c0f09a")]
    with TemporaryDirectory() as directory:
        cmds = cli_cases(Path(directory))
    assert len(cmds) == 32
    print(json.dumps(dict(head=git("rev-parse", "HEAD"), historical=versions, cli=cmds, status="PASS",
                          script_sha256=sha256(Path(__file__).read_bytes()).hexdigest()), indent=2))
