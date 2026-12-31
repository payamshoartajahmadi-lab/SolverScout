"""Both job APIs share one temporary database. No live transport or numerical worker."""
from contextlib import contextmanager
from hashlib import sha256
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

from p_mc_optimizer.agent import storage
from p_mc_optimizer.api import create_app
from p_mc_optimizer.domain.models import CreateJob
from p_mc_optimizer.problems.registry import freeze_problem
from test_llm_gateway import checked, save_profile, set_key, start_formulator
from test_persistence_acceptance import TEST_HEADERS, TEST_TOKEN, payload


@contextmanager
def _open(path):
    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected external request during compatibility checks")

    app = create_app(path, TEST_TOKEN, agent_autostart=False, transport=httpx.MockTransport(forbidden),
                     research_search=forbidden, research_fetch=forbidden)
    headers = {**TEST_HEADERS, "X-PMC-Agent-Session": "a4-fixture-local-session-001"}
    with TestClient(app, headers=headers) as client:
        yield client, app.state.repo, app.state.agent
        with app.state.repo.connect() as conn:
            for table in ("agent_invocations", "llm_calls", "agent_model_calls"):
                assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def _both_jobs(client, payload):
    # Intentionally reuse the same submission key in two distinct operation scopes.
    checked(set_key(client, save_profile(client)))
    legacy = checked(client.post("/jobs", json=payload), 202)["job_id"]
    agent = checked(client.post("/agent/jobs", json={"message": "نمونه", "search_allowed": False}), 202)["job_id"]
    assert legacy != agent
    return legacy, agent


def _isolation(client, legacy, agent):
    assert [j["job_id"] for j in checked(client.get("/jobs"))] == [legacy]
    assert [j["job_id"] for j in checked(client.get("/agent/jobs"))["jobs"]] == [agent]
    for url, error in [(f"/jobs/{agent}", "JOB_NOT_FOUND"), (f"/agent/jobs/{legacy}", "AGENT_JOB_NOT_FOUND")]:
        for suffix in ("", "/report", "/events"):
            assert checked(client.get(url + suffix), 404)["error_code"] == error
        for suffix in ("/resume", "/cancel"):
            assert checked(client.post(url + suffix, json={"expected_job_version": 1}), 404)["error_code"] == error


@pytest.mark.parametrize("mode", ["textual_answers", "structured_completion"])
def test_legacy_pending_draft_and_agent_submission_survive_reopen(tmp_path, payload, mode):
    with _open(tmp_path) as (client, repo, engine):
        legacy, agent = _both_jobs(client, payload)
        saved = engine.get(agent)
        question = str(uuid4())
        draft = repo.put_draft(legacy, {"ambiguities": [{"question_id": question}]})
        pending = repo.update_job(legacy, job_status="needs_input")
    with _open(tmp_path) as (client, repo, engine):
        assert not repo.recover_expired_jobs(force=True)
        engine.recover()
        _isolation(client, legacy, agent)
        assert checked(client.post("/jobs", json=payload), 202)["job_id"] == legacy
        assert checked(client.post("/agent/jobs", json={"message": "نمونه", "search_allowed": False}), 202)["job_id"] == agent
        url = f"/jobs/{legacy}"
        assert checked(client.get(url + "/problem"))["draft"] == draft
        assert checked(client.get(url))["job_status"] == "needs_input"
        answer = {"mode": mode, "expected_job_version": pending["version"],
                  "expected_draft_version": draft["draft_version"]}
        if mode == "textual_answers":
            answer["answers"] = [{"question_id": question, "answer": "بازه از منفی پنج تا پنج"}]
        else:
            answer["problem"] = payload["input"]["problem"]
        stale = {**answer, "expected_draft_version": draft["draft_version"] + 1}
        assert checked(client.post(url + "/answers", json=stale), 409)["error_code"] == "STALE_VERSION"
        assert repo.get_job(legacy) == pending
        queued = checked(client.post(url + "/answers", json=answer), 202)
        assert queued["job_id"] == legacy and queued["job_status"] == "queued"
        assert checked(client.post(url + "/answers", json=answer), 409)["error_code"] == "STALE_VERSION"
        assert checked(client.get(url + "/problem"))["draft"]["draft_version"] == draft["draft_version"] + 1
        assert [e["event_type"] for e in repo.list_events(legacy)].count("answers_submitted") == 1
        assert not repo.list_executions(legacy) and engine.get(agent) == saved


def test_restart_before_dispatch_separates_requeue_from_explicit_agent_resume(tmp_path, payload):
    with _open(tmp_path) as (client, repo, engine):
        legacy, agent = _both_jobs(client, payload)
        owner = str(uuid4())
        assert repo.claim_job(owner)["job_id"] == legacy
        # Crash between the agent queue claim and the first provider dispatch.
        with repo.transaction() as conn:
            job = storage.get_job(conn, agent)
            storage.update_job(conn, dict(job, status="running"))
    with _open(tmp_path) as (client, repo, engine):
        engine.recover()
        assert repo.get_job(legacy)["job_status"] == "running"
        assert repo.recover_expired_jobs(force=True) == [legacy]
        assert not repo.recover_expired_jobs(force=True) and not repo.renew_lease(legacy, owner)
        assert engine.get(agent)["status"] == "interrupted"
        assert not engine.run_one()  # the queued legacy row is not an agent task
        url = f"/agent/jobs/{agent}"
        queued = repo.get_job(legacy)
        assert queued["job_status"] == "queued"
        assert checked(client.post(url + "/resume"), 202)["status"] == "queued"
        assert client.post(url + "/resume").status_code == 409
        assert checked(client.post(url + "/cancel"), 202)["status"] == "cancelled"
        assert repo.get_job(legacy) == queued
        assert repo.claim_job(str(uuid4()), job_id=agent) is None
        assert repo.claim_job(str(uuid4()))["job_id"] == legacy
        assert not repo.list_executions(legacy)
        assert checked(client.get(url + "/report"))["usage"]["model_calls"] == 0


@pytest.mark.parametrize("cancelled", [False, True])
def test_lost_worker_quota_settled_once_and_exports_immutable(tmp_path, payload, cancelled):
    with _open(tmp_path) as (client, repo, engine):
        legacy, agent = _both_jobs(client, payload)
        owner = str(uuid4())
        repo.claim_job(owner)
        repo.freeze_problem(legacy, freeze_problem(CreateJob.model_validate(payload).input.problem), worker_id=owner)
        execution = repo.start_execution(legacy, "preflight", 8, 5., worker_id=owner)["execution_id"]
        assert repo.record_started(execution, sequence=1, worker_id=owner)  # simulated start, no evaluation
        url = f"/jobs/{legacy}"
        if cancelled:
            request = {"expected_job_version": repo.get_job(legacy)["version"]}
            assert checked(client.post(url + "/cancel", json=request), 202)["cancel_requested"]
        before = engine.get(agent)
    with _open(tmp_path) as (client, repo, engine):
        assert repo.recover_expired_jobs(force=True) == [legacy]
        engine.recover()
        assert engine.get(agent) == before
        assert not repo.claim_job(str(uuid4()))
        settled = repo.get_job(legacy)
        assert settled["job_status"] == ("cancelled" if cancelled else "failed")
        item, = repo.list_executions(legacy)
        assert item["execution_id"] == execution and item["execution_status"] == "unknown_outcome"
        assert (item["known_started"], item["charged_unknown"], item["reserved_active"]) == (1, 7, 0)
        report = checked(client.get(url + "/report"))
        assert report["partial"] and not report["complete"] and report["report"]["best_x"] is None
        assert report["report"]["budget"]["charged_unknown"] == 7
        events = checked(client.get(url + "/events"))
    with _open(tmp_path) as (client, repo, engine):
        assert not repo.recover_expired_jobs(force=True)
        _isolation(client, legacy, agent)
        request = {"expected_job_version": settled["version"]}
        assert client.post(url + "/resume", json=request).status_code == 409
        assert client.post(url + "/cancel", json=request).status_code == (200 if cancelled else 409)
        assert checked(client.get(url + "/report")) == report
        assert {a["kind"] for a in report["artifacts"]} == {"report_json", "report_html", "trials_csv"}
        for artifact in report["artifacts"]:
            response = client.get(f"/artifacts/{artifact['artifact_id']}")
            assert response.status_code == 200 and sha256(response.content).hexdigest() == artifact["sha256"]
        assert checked(client.get(url + "/events")) == events
        assert repo.get_job(legacy) == settled and repo.list_executions(legacy) == [item]
        assert engine.get(agent) == before


def test_legacy_configuration_resume_keeps_job_identity_and_checks_readiness(tmp_path, monkeypatch):
    # The stored test receipt is synthetic. No request to the connection-test route.
    def receipt(conn, snapshot, generation):
        return {"status": "succeeded", "finished_at": "2025-01-01T00:00:00+00:00"}

    with _open(tmp_path) as (client, repo, engine):
        settings = save_profile(client)
        checked(set_key(client, settings))
        monkeypatch.setattr(engine.gateway, "_latest_test", receipt)
        legacy = start_formulator(client, repo, settings)
        pending = repo.update_job(legacy, job_status="needs_configuration", blocked_reason="PROVIDER_AUTH_FAILED")
        request = {"expected_job_version": pending["version"]}
    with _open(tmp_path) as (client, repo, engine):
        url = f"/jobs/{legacy}/resume"
        assert client.post(url, json=request).status_code == 422
        assert repo.get_job(legacy) == pending
        current = checked(client.get("/settings/llm/profile", params={"job_id": legacy}))
        checked(set_key(client, current, job_id=legacy))
        monkeypatch.setattr(engine.gateway, "_latest_test", receipt)
        queued = checked(client.post(url, json=request), 202)
        assert queued["job_id"] == legacy and queued["job_status"] == "queued"
        assert queued["phase"] == pending["phase"] and queued["budget"] == pending["budget"]
        assert client.post(url, json=request).status_code == 409
        assert repo.get_job(legacy)["workflow"]["resume_count"] == 1
        assert not repo.list_executions(legacy)
        assert not checked(client.get("/agent/jobs"))["jobs"] and not engine.run_one()
