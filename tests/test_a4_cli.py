"""Exercise the headless and research clients with isolated, offline fixtures."""
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

import pytest

from p_mc_optimizer import __main__ as cli
from p_mc_optimizer.agent import storage
from p_mc_optimizer.agent.engine import unresolved_compute
from p_mc_optimizer.domain.models import ExecutionError, ExecutionResult
from p_mc_optimizer.persistence import Repository
from p_mc_optimizer.workflow import graph


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"


@pytest.fixture
def manifest(tmp_path):
    """A single local fixture. Never load or start the research matrix."""
    data = json.loads((EXAMPLES / "benchmark_smoke.json").read_bytes())
    instance = data["instances"][0]
    filename = instance["problem"]
    (tmp_path / filename).write_bytes((EXAMPLES / filename).read_bytes())
    (tmp_path / "reference.json").write_text(json.dumps({instance["instance_id"]: {"f_star": 0}}))
    data.update(instances=[instance], master_seeds=[1405], policy_ids=["fixed_solver"],
                reference_file="reference.json", suite_id="a4-offline-fixture")
    path = tmp_path / "manifest.json"
    path.write_text(json.dumps(data))
    return path


@pytest.fixture
def preflight(monkeypatch):
    """Keep real CLI, queue, workflow and exports. Stop before doing any numerical work."""
    requests = []

    def stop(request, *, history_path, **kwargs):
        assert request.phase == "preflight"
        requests.append(request)
        history_path.write_bytes(b"")
        return ExecutionResult(
            job_id=request.job_id, execution_id=request.execution_id, phase=request.phase,
            execution_status="failed", termination_reason="execution_error", best=None,
            started_evaluations=0, successful_evaluations=0, failed_evaluations=0, rejected_proposals=0,
            elapsed_compute_seconds=0., overshoot_seconds=0., history_complete=True,
            history_sha256=sha256(b"").hexdigest(), profile_features=None, validation=None,
            error=ExecutionError(error_code="SOLVER_EXECUTION_FAILED", message_fa="TEST FIXTURE"),
            fingerprint={"fixture": "A4"},
        )

    monkeypatch.setattr(graph, "run_execution", stop)
    monkeypatch.setattr(graph, "invoke_role", lambda *a, **kw: pytest.fail("unexpected model dispatch"))
    return requests


@pytest.mark.parametrize("command", ["solve", "benchmark"])
@pytest.mark.parametrize("status", ["reserved", "outcome_unknown"])
def test_pending_agent_compute_blocks_headless_until_reconciled(tmp_path, capsys, preflight, manifest,
                                                              command, status):
    repo = Repository(tmp_path / "store")
    job, invocation = str(uuid4()), str(uuid4())
    state = "running" if status == "reserved" else "interrupted"
    payload = storage.dump({"job_id": job, "status": state})
    with repo.transaction() as conn:
        conn.execute("INSERT INTO agent_jobs VALUES(?,?,?)", (job, state, payload))
        conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)", (
            invocation, job, "message", "pair", "run_solver", "{}", status, 10., 0, None, "now"))
        before = tuple(conn.execute("SELECT * FROM agent_invocations WHERE id=?", (invocation,)).fetchone())
        assert unresolved_compute(conn)
    args = [command, "--data-dir", str(repo.data_dir)]
    args += ["--problem", str(EXAMPLES / "sphere_2d.json")] if command == "solve" else ["--manifest", str(manifest)]
    code = cli.main(args)
    streams = capsys.readouterr()
    assert (code, len(preflight), len(repo.list_jobs())) == (3, 0, 0)
    assert "AGENT_COMPUTE_UNRESOLVED" in streams.err and not streams.out
    assert not (repo.data_dir / "benchmarks").exists()
    with repo.transaction() as conn:
        assert tuple(conn.execute("SELECT * FROM agent_invocations WHERE id=?", (invocation,)).fetchone()) == before
        assert tuple(conn.execute("SELECT * FROM agent_jobs WHERE id=?", (job,)).fetchone()) == (job, state, payload)
        # Simulate a settled worker. Real reconciliation is exercised in test_a3_cancel.
        conn.execute("UPDATE agent_invocations SET status='failed', reserved=0 WHERE id=?", (invocation,))
        assert not unresolved_compute(conn)
    assert cli.main(args) == 4  # The synthetic preflight error now reaches the CLI.
    data = json.loads(capsys.readouterr().out)
    row = data if command == "solve" else data["runs"][0]
    assert len(preflight) == len(repo.list_jobs()) == 1
    assert row["job_id"] == preflight[0].job_id and row["job_status"] == "failed"


def test_headless_respects_computation_lock(tmp_path, capsys, preflight):
    from p_mc_optimizer.agent.engine import computation_lock

    repo = Repository(tmp_path / "store")
    args = ["solve", "--data-dir", str(repo.data_dir), "--problem", str(EXAMPLES / "sphere_2d.json")]
    with computation_lock(repo):
        assert cli.main(args) == 3
    assert "INSTANCE_ALREADY_RUNNING" in capsys.readouterr().err
    assert not preflight and not repo.list_jobs()


@pytest.mark.parametrize("policy", ["fixed_solver", "random_solver", "rule_based", "pilot_only"])
def test_headless_policies_stay_in_legacy_history(tmp_path, capsys, preflight, manifest, policy):
    from p_mc_optimizer.application.jobs import ApplicationService
    from p_mc_optimizer.benchmarks import load_manifest, plan_jobs

    repo = Repository(tmp_path / "store")
    # A queued UI job must not be claimed merely because the CLI shares its repository.
    (_, request), = plan_jobs(load_manifest(manifest)[0], manifest.parent)
    earlier = ApplicationService(repo).create_job(request, "previous")
    args = ["--data-dir", str(repo.data_dir), "solve", "--problem", str(EXAMPLES / "sphere_2d.json"),
            "--policy", policy, "--budget", "7002", "--seed", "1406"]
    assert cli.main(args) == 4
    result = json.loads(capsys.readouterr().out)
    job = result["job_id"]
    assert len(preflight) == 1 and preflight[0].job_id == job
    reopened = Repository(repo.data_dir)
    assert {row["job_id"] for row in reopened.list_jobs()} == {earlier["job_id"], job}
    assert reopened.get_job(earlier["job_id"]) == earlier
    entry = reopened.get_job(job)
    assert entry["policy"]["policy_version"] == "1.0" and entry["policy"]["selection_policy"] == policy
    assert entry["policy"]["fixed_algorithm_id"] == ("de.original" if policy == "fixed_solver" else None)
    assert entry["policy"]["master_seed"] == 1406 and entry["policy"]["max_objective_evaluations"] == 7002
    assert entry["llm_profile"] is None and not entry["policy"]["explain_via_llm"]
    events = [event["event_type"] for event in reopened.list_events(job)]
    assert events[:2] == ["job_queued", "job_claimed"] and events[-1] == "job_finished"
    output = reopened.get_report(job)
    report = output["report"]
    assert report["job_id"] == job and report["llm_calls"] == []
    assert report["error"]["error_code"] == result["error"]["error_code"] == "SOLVER_EXECUTION_FAILED"
    assert report["budget"]["known_started"] == result["budget"]["known_started"] == 0
    assert report["solution_status"] == "no_valid_solution" and result["objective_raw"] is None
    files = {row["kind"]: reopened.artifact_path(row["artifact_id"]) for row in output["artifacts"]}
    assert set(files) == {"report_json", "report_html", "trials_csv"}
    assert set(files.values()) == {Path(p) for p in result["artifacts"]}
    assert json.loads(files["report_json"].read_bytes()) == report
    with repo.connect() as conn:
        assert not conn.execute("SELECT 1 FROM agent_jobs").fetchone()
        assert not conn.execute("SELECT 1 FROM agent_model_calls").fetchone()


def test_benchmark_archive_is_keyed_to_legacy_job_without_oracle_input(tmp_path, capsys, preflight, manifest):
    store = tmp_path / "isolated"
    assert cli.main(["benchmark", "--data-dir", str(store), "--manifest", str(manifest)]) == 4
    result = json.loads(capsys.readouterr().out)
    file = Path(result.pop("benchmark_artifact"))
    assert file.parent == store.resolve() / "benchmarks" and json.loads(file.read_bytes()) == result
    assert result["manifest_sha256"] == sha256(manifest.read_bytes()).hexdigest()
    assert result["run_count"] == result["failed_runs"] == 1
    row, = result["runs"]
    request, = preflight
    assert row["job_id"] == request.job_id and row["started_evaluations"] == row["llm_calls"] == 0
    assert row["f_star"] == 0 and row["absolute_error"] is None
    assert row["objective_raw"] is None and result["summary"][0]["validated"] == 0
    repo = Repository(store)
    assert repo.get_report(row["job_id"])["report"]["job_status"] == row["job_status"] == "failed"
    for payload in (repo.get_job(row["job_id"])["input"], request.model_dump(mode="json")):
        assert "f_star" not in json.dumps(payload) and "x_star" not in json.dumps(payload)


def test_headless_model_manifest_is_rejected_before_submission(tmp_path, manifest, capsys, preflight):
    data = json.loads(manifest.read_bytes())
    data.update(policy_ids=["fixed_solver", "llm_only"],
                provider_profile_revision={"profile_id": str(uuid4()), "revision": 1})
    manifest.write_text(json.dumps(data))
    store = tmp_path / "isolated"
    assert cli.main(["benchmark", "--data-dir", str(store), "--manifest", str(manifest)]) == 2
    assert "CLI" in capsys.readouterr().err
    assert not preflight and not Repository(store).list_jobs() and not (store / "benchmarks").exists()


def test_legacy_research_recovers_lost_submit_reply_and_opens_its_job(tmp_path, monkeypatch):
    """The research tab submits to /jobs. A repeated submission reuses the original idempotency key."""
    from unittest.mock import Mock

    from p_mc_optimizer.application.jobs import ApplicationService
    from p_mc_optimizer.domain.models import CreateJob
    from p_mc_optimizer.ui import research

    class State(dict):
        __setattr__ = dict.__setitem__

    repo = Repository(tmp_path)
    profile = {"profile_id": str(uuid4()), "revision": 2}
    service = ApplicationService(repo, profile_snapshot=lambda key, rev: {"profile_id": key, "revision": rev})
    ui = Mock(session_state=State())
    ui.selectbox.side_effect = lambda label, options, **kw: options[0]
    ui.multiselect.side_effect = lambda label, options, default: default
    posts, opened = [], []
    ui.button.side_effect = lambda label, **kw: (kw.get("type") == "primary" or (
        kw.get("key") == "research-" + posts[-1][1] and len(posts) == 3))
    monkeypatch.setattr(research, "st", ui)

    def attempt(method, route, data=None, **kwargs):
        if route == "/settings/llm/profile":
            return {"profile": {**profile, "test_status": "passed", "model": "fixture",
                                "base_url": "https://example.invalid"}, "credential_status": {"available": True}}
        if method == "POST":
            assert route == "/jobs"
            key = kwargs["idempotency_key"]
            result = service.create_job(CreateJob.model_validate(data), key)
            posts.append((key, result["job_id"]))
            return None if len(posts) == 2 else result
        assert method == "GET" and route.startswith("/jobs/")
        return repo.get_job(route.split("/")[-1])

    research.research(attempt, open_execution=opened.append)
    assert len(posts) == 2 and len(ui.session_state["research_comparison"]["jobs"]) == 1
    research.research(attempt, open_execution=opened.append)
    assert len(posts) == 3 and posts[0][0] != posts[1][0] and posts[1] == posts[2]
    assert opened == [posts[1][1]]
    assert len(repo.list_jobs()) == 2
    base, advisor = (repo.get_job(id_) for _, id_ in posts[:2])
    assert base["job_status"] == advisor["job_status"] == "queued"
    assert base["policy"]["selection_policy"] == "fixed_solver" and base["llm_profile"] is None
    assert advisor["policy"]["selection_policy"] == "llm_only" and advisor["llm_profile"] == profile
    assert base["input"] == advisor["input"] and base["policy"]["master_seed"] == advisor["policy"]["master_seed"]
    assert "keys" not in json.loads(ui.download_button.call_args.args[1])
    with repo.connect() as conn:
        assert not conn.execute("SELECT 1 FROM agent_jobs").fetchone()
        assert not conn.execute("SELECT 1 FROM agent_model_calls").fetchone()
