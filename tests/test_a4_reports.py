"""A4 compatibility at the pre-Agent history and download boundary.

Seed an isolated report-only store from checked-in evidence. This is a reader
test, not a claim that we restored a complete historical execution ledger.
"""
from hashlib import sha256
from html import unescape
import json
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient
import httpx
import pytest

from p_mc_optimizer.api import create_app
from p_mc_optimizer.persistence.repository import Repository, json_text, utc_now
from p_mc_optimizer.reporting import html_bytes, json_bytes, trial_report_csv


ROOT = Path(__file__).resolve().parents[1]
CASES = [
    ("1.0", "artifacts/offline-acceptance/20261113T123609Z-37cd080/tie-full-final-01/report.json", "completed"),
    ("2.0", "docs/product/evidence/p3_1/campaign/A-report.json", "completed"),
    ("2.0", "docs/product/evidence/p3_1/prior/campaign/A-report.json", "failed"),
    ("2.1", "tests/fixtures/narrative_v3/F1.json", "completed"),
]


def _archive(repo, source, report):
    # The envelopes use the same persistence calls as the report replay script.
    job_id = report["job_id"]
    stamp = utc_now()
    with repo.transaction() as conn:
        conn.execute("INSERT INTO jobs(job_id,input,policy,job_status,phase,created_at,updated_at) "
                     "VALUES(?,?,?,'running','reporting',?,?)", (
                         job_id, json_text(report["input"]), json_text(report["policy"]), stamp, stamp))
    # Keep original bytes when present. The V1 and F1 fixtures ship only JSON.
    html = source.with_suffix(".html")
    files = {"report_json": (source.read_bytes(), "report.json"),
             "report_html": (html.read_bytes() if html.is_file() else html_bytes(report), "report.html"),
             "trials_csv": (trial_report_csv(report), "trials.csv")}
    if report.get("research") is not None:
        files["research_json"] = (json_bytes(report["research"]), "research.json")
    artifacts = [repo.save_artifact(job_id, name, content, Path(filename).suffix)
                 for name, (content, filename) in files.items()]
    repo.publish_report(job_id, report, [a["artifact_id"] for a in artifacts],
                        **{k: report[k] for k in ("job_status", "partial_result", "selection_status",
                                                   "solution_status", "optimality_status", "explanation_status")})
    return files


def _check_download(client, artifact, stored, report):
    original, filename = stored
    assert artifact["job_id"] == report["job_id"]
    assert artifact["sha256"] == sha256(original).hexdigest() and artifact["size"] == len(original)
    response = client.get("/artifacts/" + artifact["artifact_id"])
    assert response.status_code == 200 and filename in response.headers["content-disposition"]
    assert response.headers["cache-control"] == "no-store"
    if artifact["kind"] == "report_html":
        # Legacy templates bind the job via artifact metadata. Only some
        # include the UUID as visible text in addition to that link.
        if report["schema_version"] == "2.0":
            assert report["job_id"] in response.text
        else:
            for key in ("solution_status", "best_x", "objective_raw", "selected_algorithm_id"):
                assert f"<code>{report[key]}</code>" in response.text
    if report["schema_version"] != "2.1" or artifact["kind"] == "trials_csv":
        assert "x-solverscout-projection" not in response.headers
        assert response.content == original
    else:
        # F1 predates explicit redistribution grants. Authenticated local history
        # stays complete, while the outbound JSON and HTML must withhold excerpts.
        assert response.headers["x-solverscout-projection"] == "restricted-source"
        assert response.content != original
        assert all(e["text"] not in unescape(response.text) for e in report["research"]["evidence"])
        if artifact["kind"] == "report_html":
            assert "REDISTRIBUTION_NOT_ALLOWED" in response.text and "<code>withheld</code>" in response.text
        else:
            data = response.json()
            if artifact["kind"] == "report_json":
                for key in ("job_id", "best_x", "objective_raw", "selected_algorithm_id", "budget"):
                    assert data[key] == report[key]
                assert data["explanation_status"] == "withheld"
                data = data["research"]
            assert data["content_withheld"] == "REDISTRIBUTION_NOT_ALLOWED"
            assert [e["evidence_id"] for e in data["evidence"]] == [
                e["evidence_id"] for e in report["research"]["evidence"]]
            assert all("text" not in e for e in data["evidence"])
    return response.content


@pytest.mark.parametrize("version,relative,status", CASES, ids=["v1", "v2", "v2-failed", "v21-restricted"])
def test_archive_survives_restart_without_new_work(tmp_path, monkeypatch, version, relative, status):
    def forbidden(*args, **kwargs):
        pytest.fail("Opening an existing report must not dispatch work")

    monkeypatch.setattr("p_mc_optimizer.workflow.graph.run_execution", forbidden)
    source = ROOT / relative
    original = source.read_bytes()
    report = json.loads(original)
    assert report["schema_version"] == report["policy"]["policy_version"] == version
    assert report["job_status"] == status
    identity = report["job_id"]
    repo = Repository(tmp_path)
    files = _archive(repo, source, report)
    saved = repo.get_report(identity)
    assert saved["report"] == report and saved["partial"] is report["partial_result"]
    assert saved["complete"] is (status == "completed" and not report["partial_result"])
    events = repo.list_events(identity)
    before = repo.get_job(identity)
    downloads = []
    for _ in range(2):
        token = str(uuid4())
        app = create_app(tmp_path, token, transport=httpx.MockTransport(forbidden), agent_autostart=False)
        with TestClient(app) as client:
            url = "/jobs/" + identity
            assert client.get(url + "/report").status_code == 401
            assert client.get("/artifacts/" + saved["artifacts"][0]["artifact_id"]).status_code == 401
            client.headers["X-PMC-Internal-Token"] = token
            history, = client.get("/jobs?include_problem_summary=true").json()
            assert history["job_id"] == identity and history["problem_summary"]
            assert history["policy"]["policy_version"] == version and history["job_status"] == status
            assert client.get(url).json()["version"] == before["version"]
            assert client.get(url + "/report").json() == saved
            assert client.get(url + "/events").json() == events
            assert client.get("/agent/jobs").json()["jobs"] == []
            assert client.get("/agent" + url + "/report").status_code == 404
            downloads.append({a["kind"]: _check_download(client, a, files[a["kind"]], report)
                              for a in saved["artifacts"]})
            assert downloads[-1].keys() == files.keys()
    assert downloads[0] == downloads[1]
    reopened = Repository(tmp_path)
    assert reopened.get_job(identity) == before
    assert reopened.get_report(identity) == saved and reopened.list_events(identity) == events
    for a in saved["artifacts"]:
        assert reopened.artifact_path(a["artifact_id"]).read_bytes() == files[a["kind"]][0]
    with reopened.connect() as conn:
        for table in ("trials", "stage_executions", "llm_calls", "agent_model_calls", "agent_invocations"):
            assert conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 0
    assert source.read_bytes() == original
