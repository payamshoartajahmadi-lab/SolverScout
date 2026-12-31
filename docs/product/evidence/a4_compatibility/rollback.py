"""Run from the A4 checkout with A3_TREE pointing to the published A3 checkout.

Two disposable SQLite stores. No server, HTTP requests, model, solver or upgrades.
Each step imports its own checkout in a separate process, without user credentials.
"""
from contextlib import closing
from hashlib import sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4


def stamp(root):
    """Fingerprint complete job records, ledgers, events and schema, excluding runtime heartbeats."""
    tables = ("jobs", "problem_drafts", "problem_revisions", "events", "idempotency_records",
              "stage_executions", "trials", "trial_attempts", "reports", "artifacts", "llm_calls",
              "agent_jobs", "agent_messages", "agent_events", "agent_model_calls", "agent_invocations",
              "agent_refs", "agent_unadmitted")
    def digest(rows):
        return sha256(repr(list(rows)).encode()).hexdigest()

    with closing(sqlite3.connect((root / "state.sqlite3").as_uri() + "?mode=ro", uri=True)) as db:
        assert db.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert not db.execute("PRAGMA foreign_key_check").fetchall()
        result = {t: digest(db.execute(f"SELECT * FROM {t} ORDER BY rowid")) for t in tables}
        result["version"] = db.execute("PRAGMA user_version").fetchone()[0]
        result["schema"] = digest(db.execute("SELECT type,name,sql FROM sqlite_schema ORDER BY type,name"))
        for table in ("llm_calls", "agent_model_calls", "agent_invocations", "trials", "trial_attempts"):
            assert db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0
    return result


def seed(app):
    from p_mc_optimizer.agent.contracts import CreateJob as AgentRequest
    from p_mc_optimizer.agent.compute.settings import ComputeSettings, save_compute_settings
    from p_mc_optimizer.domain.models import CreateJob
    from p_mc_optimizer.problems.registry import freeze_problem
    import test_persistence_acceptance as fixture

    assert Path(fixture.__file__).resolve().parent == Path.cwd() / "tests"
    request = CreateJob.model_validate(fixture.payload.__wrapped__())
    repo, service = app.state.repo, app.state.service
    archive = service.create_job(request, "archive")["job_id"]
    owner = str(uuid4())
    assert repo.claim_job(owner)["job_id"] == archive
    repo.freeze_problem(archive, freeze_problem(request.input.problem), worker_id=owner)
    execution = repo.start_execution(archive, "preflight", 8, 5.0, worker_id=owner)
    # Synthetic pre-existing usage, not an objective evaluation.
    assert repo.record_started(execution["execution_id"], sequence=1, worker_id=owner)
    assert repo.recover_expired_jobs(force=True) == [archive]

    legacy = service.create_job(request, "pending")["job_id"]
    repo.put_draft(legacy, {"ambiguities": [{"question_id": str(uuid4())}]})
    repo.update_job(legacy, job_status="needs_input")
    save_compute_settings(repo.data_dir, ComputeSettings(backend="local_process"))
    engine = app.state.agent
    profile = {"profile_id": str(uuid4()), "revision": 1, "model": "offline-fixture",
               "credential_generation": 1, "legacy_connection_test_status": "not_tested"}
    with patch.object(engine.gateway, "agent_profile", return_value=profile):
        agent = engine.create(AgentRequest(message="نمونهٔ صف", search_allowed=False), "fixture",
                              idempotency_key="pending")
    assert len({legacy, archive, agent}) == 3


def step(root, initialize):
    import httpx
    import p_mc_optimizer
    from p_mc_optimizer.api import create_app
    from p_mc_optimizer.llm import credentials
    from p_mc_optimizer.agent import storage

    assert Path(p_mc_optimizer.__file__).resolve().parent == Path.cwd() / "src/p_mc_optimizer"
    assert root.parent == Path.home().resolve() and root.parent.name.startswith("ss-rollback-")
    assert (root.parent / "session").read_text() == os.environ["SS_ROLLBACK_SESSION"]
    assert root.name == "fixture" and root.exists() != initialize
    before = None if initialize else stamp(root)

    def forbidden(*args, **kwargs):
        raise AssertionError("External operation attempted")

    with patch.object(credentials, "_keyring_backend", return_value=None):
        app = create_app(root, "offline-fixture-only", transport=httpx.MockTransport(forbidden),
                         agent_autostart=False, research_search=forbidden, research_fetch=forbidden)
        if initialize:
            seed(app)
            before = stamp(root)
        repo, engine = app.state.repo, app.state.agent
        assert not repo.recover_expired_jobs(force=True)
        engine.recover()

        jobs = repo.list_jobs()
        assert len(jobs) == 2
        pending, = (j for j in jobs if j["job_status"] == "needs_input")
        assert repo.get_problem(pending["job_id"])["draft"]["draft_version"] == 1
        assert pending["budget"]["allocated"] == 0
        archived, = (j for j in jobs if j["job_status"] == "failed")
        report = repo.get_report(archived["job_id"])
        assert report["partial"] and report["report"]["budget"] == archived["budget"]
        budget = archived["budget"]
        assert (budget["known_started"], budget["charged_unknown"], budget["reserved_active"]) == (1, 7, 0)
        formats = sorted(a["kind"] for a in report["artifacts"])
        assert formats == ["report_html", "report_json", "trials_csv"]
        for item in report["artifacts"]:
            assert sha256(repo.artifact_path(item["artifact_id"]).read_bytes()).hexdigest() == item["sha256"]
        with repo.connect() as conn:
            (agent_id,), = conn.execute("SELECT id FROM agent_jobs")
            job = storage.get_job(conn, agent_id)
            usage = engine.usage(conn, job)
            assert job["status"] == "queued" and job["python_backend"] == "local_process"
            assert usage["tool_invocations"] == usage["model_calls"] == usage["known_objective_evaluations"] == 0
            assert len(storage.messages(conn, agent_id)) == 1
        assert not list((root / "backups").glob("*.sqlite3"))
        assert stamp(root) == before
    return before


def main():
    trees = {"A3": Path(os.environ["A3_TREE"]).resolve(), "A4": Path.cwd().resolve()}
    assert trees["A3"] != trees["A4"]
    def sha(tree):
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=tree, text=True).strip()

    commits = {label: sha(tree) for label, tree in trees.items()}
    deps = [p for p in os.environ.get("PYTHONPATH", "").split(os.pathsep) if Path(p).name == "site-packages"]
    cases = []
    for order in [("A3", "A4", "A3"), ("A4", "A3", "A4")]:
        with TemporaryDirectory(prefix="ss-rollback-") as home:
            env = {k: v for k, v in os.environ.items() if k in
                   ("PATH", "LANG", "LC_ALL", "OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "SYSTEMROOT")}
            session = str(uuid4())
            (Path(home) / "session").write_text(session)
            env.update(HOME=home, USERPROFILE=home, SS_ROLLBACK_SESSION=session, GIT_OPTIONAL_LOCKS="0",
                       PYTHONNOUSERSITE="1", STREAMLIT_BROWSER_GATHER_USAGE_STATS="false")
            states = []
            for i, label in enumerate(order):
                tree = trees[label]
                env["PYTHONPATH"] = os.pathsep.join([str(tree / p) for p in ("src", "tests", "tests/agent", ".")] + deps)
                command = [sys.executable, "-B", str(Path(__file__).resolve()), "seed" if not i else "read"]
                value = subprocess.check_output(command, cwd=tree, env=env, text=True, timeout=60)
                states.append(json.loads(value))
            assert states[0] == states[1] == states[2]
            cases.append({"order": order, "status": "PASS", "schema_version": states[0]["version"],
                          "same_schema": True, "same_jobs_events_and_ledger": True,
                          "legacy_pending": "needs_input", "agent_pending": "queued",
                          "archive": {"status": "failed", "artifacts_checked": ["json", "html", "csv"],
                                      "fixture_known": 1, "fixture_unknown": 7, "reserved": 0}})
    assert all(sha(tree) == commits[label] for label, tree in trees.items())
    return {"status": "PASS", "scope": "synthetic_same_schema_rollback", "commits": commits,
            "distinct_commits": commits["A3"] != commits["A4"], "cases": cases,
            "fresh_model_calls": 0, "new_tool_invocations": 0, "fresh_objective_evaluations": 0}


if __name__ == "__main__":
    if not __debug__:
        raise RuntimeError("Assertions required")
    if len(sys.argv) == 1:
        print(json.dumps(main(), indent=2))
    elif sys.argv[1:] in (["seed"], ["read"]):
        print(json.dumps(step(Path.home().resolve() / "fixture", sys.argv[1] == "seed")))
    else:
        raise ValueError("Run without arguments")
