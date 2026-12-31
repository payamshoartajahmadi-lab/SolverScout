"""Network fixtures with the real loopback worker and isolated numeric processes."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
from time import monotonic, sleep
from unittest.mock import Mock
from uuid import uuid4

import httpx

from p_mc_optimizer.research.contracts import SourceSnapshot
from p_mc_optimizer.research.fetch import DocumentFetcher
from p_mc_optimizer.research.publication import public_download
from p_mc_optimizer.research.transport import ResearchError, Response
from p_mc_optimizer.workflow.worker import run_claimed
from test_llm_gateway import _PROFILE_SETTINGS, _TEST_KEY, checked, completion
from test_llm_workflow import assert_empirical_explainer_context, configure, evidence_plan, local_api

SOURCE = {
    "source_id": "methods", "label": "TEST FIXTURE", "hostname": "methods.example.test",
    "path_prefixes": ["/manual"], "source_kind": "official_docs", "enabled": True,
}
SEARCH_KEY = "TEST_FIXTURE_SEARCH_CREDENTIAL"
PUBLISHABLE = {**SOURCE, "permissions": {
    "fetch": True, "store": True, "send_to_model": True, "redistribute": True,
}}
QUERY = "continuous bounded derivative free optimization swarm methods"


def keyed_post(client, route, value=None):
    return client.post(route, json=value, headers={"Idempotency-Key": str(uuid4())})


class SearchFixture:
    def __init__(self):
        self.calls = []
        self.failure = None

    def search(self, text, domains, count, timeout, credential, sanitize):
        assert credential == SEARCH_KEY
        assert domains == ("methods.example.test",)
        self.calls.append(text)
        if self.failure:
            raise ResearchError(self.failure)
        return [{"url": "https://methods.example.test/manual/solvers", "provider_rank": 1,
                 "title": "Test methodology", "snippet": "Unverified snippet"}]


class DocumentFixture:
    def __init__(self):
        self.urls = []

    def get(self, url, timeout, size, conditional):
        self.urls.append(url)
        if url.endswith("/robots.txt"):
            return Response(404, httpx.Headers(), b"")
        assert url == "https://methods.example.test/manual/solvers"
        return Response(200, httpx.Headers({"content-type": "text/html"}), b"""
            <html><head><title>Test methods</title></head><body><main>
            <p>Grey Wolf Optimization, Whale Optimization and Differential Evolution are
            derivative free methods for bounded, continuous optimization.</p>
            <p>Fixture evidence with escaped markup: &lt;script&gt;demo&lt;/script&gt;.</p>
            </main></body></html>
        """)


def model_fixture(request, explainer_contexts):
    body = json.loads(request.content)
    name = body["response_format"]["json_schema"]["name"]
    assert request.headers["Authorization"] == f"Bearer {_TEST_KEY}"
    if name == "connection_test_v1":
        return completion({"ok": True})
    context = json.loads(body["messages"][-1]["content"])
    if name == "research_planner_v2":
        assert set(context) == {"profile", "sources", "max_queries"}
        assert "expression" not in json.dumps(context)
        return completion({"schema_version": "2.0", "queries": [{
            "query_id": "q1", "text": QUERY, "source_ids": ["methods"], "purpose": "method_discovery",
        }]})
    if name == "explainer_v2":
        assert "repair" not in context
        explainer_contexts.append(context)
        return completion(evidence_plan(context))
    assert name == "advisor_v2"
    evidence = [row["evidence_id"] for row in context["evidence"]][:1]
    assert bool(evidence) == context["require_web"]
    return completion({
        "schema_version": "2.0", "status": "ready", "reason_codes": [], "research_findings": ([{
            "name": "Whale Optimization", "variant": None, "claims": [{
                "text": "Whale Optimization appears in the retrieved methodology.",
                "status": "supported", "evidence_refs": evidence,
            }],
            "uncertainty": "Version is unspecified.",
            "implementation_match": None, "mapping_reason": "The document names a family only.",
        }] if evidence else []),
        "uncertainty_notes": None,
        "candidates": [
            {"implementation_id": row["implementation_id"], "config_id": row["config_id"],
             "card_ref": row["implementation_id"], "rationale_fa": "TEST FIXTURE",
             "evidence_refs": evidence, "evidence_scope": "family_level" if evidence else None}
            for row in context["solver_cards"][:3]
        ],
    })


def qualify_three(client):
    catalog = checked(client.post("/catalog/discover"))
    assert catalog["discovered_count"] >= 6 and catalog["qualified_count"] == 0
    algorithms = {"OriginalGWO", "OriginalWOA", "OriginalDE"}
    configs = [row["config_id"] for row in catalog["suggested_configurations"] if row["class_name"] in algorithms]
    assert len(configs) == 3
    batch = checked(keyed_post(client, "/catalog/qualifications", {"config_ids": configs, "max_seconds": 120}), 202)
    batch_id = batch["qualification_id"]
    deadline = monotonic() + 120
    while batch["status"] == "running" and monotonic() < deadline:
        sleep(0.2)
        batch = checked(client.get(f"/catalog/qualifications/{batch_id}"))
    catalog = checked(client.get("/catalog/implementations?status=qualified"))
    assert catalog["qualified_count"] == 3, batch
    adapted = [row["config_id"] for row in catalog["items"] if row["class_name"] in {"OriginalGWO", "OriginalWOA"}]
    assert len(adapted) == 2
    batch = checked(keyed_post(client, "/catalog/qualifications", {
        "config_ids": adapted, "max_seconds": 300, "scope": "budget_horizon.v1",
    }), 202)
    deadline = monotonic() + 300
    while batch["status"] == "running" and monotonic() < deadline:
        sleep(0.2)
        batch = checked(client.get(f"/catalog/qualifications/{batch['qualification_id']}"))
    assert batch["status"] == "completed", batch
    assert all(row["status"] == "qualified" for row in batch["reports"]), batch
    return catalog


def profile_ref(profile):
    return {key: profile[key] for key in ("profile_id", "revision")}


def run_job(repo, client, address, token, payload):
    created = checked(keyed_post(client, "/jobs", payload), 202)
    job_id = created["job_id"]
    # This test helper exercises persisted v2 explanation behavior explicitly.
    repo.put_workflow(job_id, "execution_contracts", {"explanation": "evidence_bound_v2"})
    worker_id = str(uuid4())
    job = repo.claim_job(worker_id, job_id=job_id, lease_seconds=1200)
    run_claimed(repo, job, worker_id, api_url=address, token=token)
    return job_id, checked(client.get(f"/jobs/{job_id}"))


def test_v2_export_requires_valid_document_links_and_both_source_grants():
    granted = SourceSnapshot(revision=1, sources=[PUBLISHABLE])
    legacy = SourceSnapshot(revision=2, sources=[SOURCE])
    doc = dict(document_id="doc", source_id="methods", requested_url="https://methods.example.test/manual/a",
               final_url="https://methods.example.test/manual/a", fetch_status="read", parser_version="test",
               fetched_at="2026-01-01T00:00:00Z", validated_at="2026-01-01T00:00:00Z",
               content_type="text/html", content_level="documentation", bytes_sha256="b"*64, text_sha256="a"*64)
    passage = dict(document_id="doc", evidence_id="ev", start=0, end=9, text="Grey Wolf")

    def download(frozen=granted, current=granted, documents=None, row=passage):
        research = dict(schema_version="2.0", status="completed",
                        documents=[doc] if documents is None else documents, evidence=[row])
        report = {"research": research, "research_snapshot": {"source_snapshot": frozen.model_dump(mode="json")}}
        original = deepcopy(report)
        repo = Mock()
        repo.get_report.return_value = {"report": report}
        data = public_download(repo, {"kind": "research_json", "job_id": "job"}, current)
        repo.get_report.assert_called_once_with("job")
        assert report == original
        return data

    assert download() is None
    for data in (
        download(frozen=legacy), download(current=legacy), download(documents=[]),
        download(documents=[doc, doc]), download(row={**passage, "document_id": "foreign"}),
        download(documents=[{**doc, "content_level": "snippet"}]),
        download(documents=[{**doc, "source_id": "other"}]), download(row={**passage, "end": 10}),
    ):
        assert json.loads(data)["content_withheld"] == "REDISTRIBUTION_NOT_ALLOWED"
        assert b"Grey Wolf" not in data


def test_v2_web_and_catalog_policies_use_real_pilot_evidence(tmp_path):
    """FLOW-07. The v2 Explainer passes the existing schema over the real adapter."""
    search = SearchFixture()
    document = DocumentFixture()
    explainer_contexts = []
    transport = httpx.MockTransport(lambda request: model_fixture(request, explainer_contexts))
    with local_api(tmp_path, transport, research_search=search,
                   research_fetch=DocumentFetcher(document)) as (repo, client, address, token):
        catalog = qualify_three(client)
        llm, _ = configure(client, _PROFILE_SETTINGS, _TEST_KEY)
        profile = checked(client.get("/settings/search"))
        sources = checked(client.get("/settings/research-sources"))
        # This synthetic document is used to test the full HTML export. Legacy
        # SOURCE alone allows local use but grants no republication rights.
        source_snapshot = checked(client.put("/settings/research-sources", json={
            "expected_revision": sources["revision"], "sources": [PUBLISHABLE],
        }))
        revision = profile["profile"]["revision"]
        target = {"revision": revision, "generation": profile["credential_generation"]}
        response = client.put("/settings/search/credential", json={
            **target, "secret": SEARCH_KEY, "storage_mode": "session",
        })
        checked(response)
        assert SEARCH_KEY not in response.text
        updated = checked(client.get("/settings/search"))
        tested = checked(keyed_post(client, "/settings/search/test", {
            "revision": revision, "generation": updated["credential_generation"],
        }))
        assert checked(client.get("/settings/search"))["ready"], tested
        policy = {
            "policy_version": "2.0", "portfolio_id": "continuous_catalog_v2",
            "selection_policy": "web_research_then_pilot", "max_objective_evaluations": 5502,
            "max_compute_seconds": 120, "master_seed": 73, "explain_via_llm": False,
        }
        problem = json.loads((Path(__file__).parents[1] / "examples/quadratic_2d.json").read_text())
        payload = {
            "schema_version": "2.0", "input": {"kind": "structured_problem", "problem": problem},
            "policy": policy, "llm_profile": profile_ref(llm), "search_profile": profile_ref(profile["profile"]),
            "source_revision": source_snapshot["revision"], "catalog_hash": catalog["catalog_hash"],
        }
        before = len(search.calls)
        live_payload = {**payload, "policy": {**policy, "explain_via_llm": True}}
        job_id, state = run_job(repo, client, address, token, live_payload)
        assert state["job_status"] == "completed", (state, repo.list_events(job_id)[-8:])
        assert search.calls[before:] == [QUERY]
        outcome = checked(client.get(f"/jobs/{job_id}/research"))
        assert outcome["status"] == "completed" and outcome["search_attempts"] == 1
        assert outcome["http_requests"] == 3 and len(outcome["evidence"]) >= 1
        report_body = checked(client.get(f"/jobs/{job_id}/report"))
        report = report_body["report"]
        assert report["schema_version"] == "2.0" and report["selection_status"] == "selected"
        assert report["solution_status"] == "valid_best_found"
        assert report["explanation_status"] == "generated"
        assert report["explanation_evidence"]["status"] == "consistent"
        assert report["explanation_contract_version"] == "2.0"
        assert report["explanation"]["limitations_fa"][0] == "بهینگی سراسری در این اجرا اثبات نشده است."
        assert len(explainer_contexts) == 1
        assert explainer_contexts[0] == repo.get_job(job_id)["workflow"]["role_context:explainer"]
        summary = assert_empirical_explainer_context(explainer_contexts[0], report)
        assert summary["effective_selection_policy"] == "web_research_then_pilot"
        assert summary["eligible_ranking"][0] == report["selected_algorithm_id"]
        assert len(report["trials"]) == 10
        assert all(row["started_evaluations"] == 500 for row in report["trials"])
        assert report["budget"]["known_started"] == 5502
        with repo.connect() as db:
            finding = json.loads(db.execute("SELECT payload FROM method_records WHERE job_id=?", (job_id,)).fetchone()[0])
        assert finding["status"] == "known_only" and finding["implementation_match"] is None
        catalog_payload = {**payload, "policy": {**policy, "selection_policy": "catalog_llm_then_pilot"},
                           "search_profile": None, "source_revision": None}
        catalog_job, state = run_job(repo, client, address, token, catalog_payload)
        assert state["job_status"] == "completed", (state, repo.list_events(catalog_job)[-8:])
        catalog_report = checked(client.get(f"/jobs/{catalog_job}/report"))["report"]
        assert search.calls[before:] == [QUERY]
        assert catalog_report["selected_algorithm_id"] == report["selected_algorithm_id"]
        assert catalog_report["score_for_minimization"] == report["score_for_minimization"]
        assert catalog_report["budget"]["known_started"] == 5502
        assert catalog_report["explanation_status"] == "not_requested" and len(explainer_contexts) == 1
        assert {a["kind"] for a in report_body["artifacts"]} >= {"report_html", "research_json", "sources_csv"}
        html_artifact = next(a for a in report_body["artifacts"] if a["kind"] == "report_html")
        download = client.get(f"/artifacts/{html_artifact['artifact_id']}").raise_for_status()
        assert "X-SolverScout-Projection" not in download.headers
        html = download.text
        assert "<script>" not in html and "Grey Wolf" in html
        assert "<h2>توضیح مبتنی بر شواهد</h2>" in html
        assert SEARCH_KEY not in html and _TEST_KEY not in html

        config = catalog["items"][0]
        fixed_payload = {**catalog_payload, "llm_profile": None, "policy": {
            **policy, "selection_policy": "catalog_fixed", "max_objective_evaluations": 1002,
            "fixed_implementation_id": config["implementation_id"], "fixed_config_id": config["config_id"],
        }}
        fixed_job, state = run_job(repo, client, address, token, fixed_payload)
        assert state["job_status"] == "completed", state
        fixed_report = checked(client.get(f"/jobs/{fixed_job}/report"))["report"]
        assert fixed_report["solution_status"] == "valid_best_found"
        assert fixed_report["llm_calls"] == [] and fixed_report["explanation_status"] == "not_requested"
        assert "role_context:explainer" not in repo.get_job(fixed_job)["workflow"]
        assert len(explainer_contexts) == 1

        search.failure = "SEARCH_AUTH_FAILED"
        failed_job, state = run_job(repo, client, address, token, payload)
        assert state["job_status"] == "needs_configuration", state
        assert state["blocked_reason"] == "SEARCH_AUTH_FAILED"
        assert state["budget"]["known_started"] == 500
        assert checked(client.get(f"/jobs/{failed_job}/research"))["search_attempts"] == 1

        fallback_payload = {**payload, "policy": {**policy, "on_research_failure": "continue_with_catalog"}}
        fallback_job, state = run_job(repo, client, address, token, fallback_payload)
        assert state["job_status"] == "completed", (state, repo.list_events(fallback_job)[-8:])
        fallback = checked(client.get(f"/jobs/{fallback_job}/report"))["report"]
        assert fallback["effective_selection_policy"] == "catalog_llm_then_pilot"
        assert fallback["proposal_source"] == "catalog_after_research_failure"
        assert fallback["research_error"]["error_code"] == "SEARCH_AUTH_FAILED"
        assert fallback["solution_status"] == "valid_best_found"

        checked(client.request("DELETE", "/settings/search/credential", json={
            "revision": revision, "generation": updated["credential_generation"],
        }))
        before = len(search.calls)
        offline_payload = {**payload, "policy": {**policy, "research_mode": "cache_only"}, "search_profile": None}
        offline_job, state = run_job(repo, client, address, token, offline_payload)
        assert state["job_status"] == "completed", (state, repo.list_events(offline_job)[-8:])
        cached = checked(client.get(f"/jobs/{offline_job}/research"))
        assert cached["cache_only"] and cached["http_requests"] == 0 and len(search.calls) == before
        assert cached["documents"][0]["fetch_status"] == "cached"

        for fail_policy in ("stop", "continue_with_catalog"):
            missing_payload = {**payload, "policy": {**policy, "on_research_failure": fail_policy}}
            _, state = run_job(repo, client, address, token, missing_payload)
            assert state["job_status"] == "needs_configuration"
            assert state["blocked_reason"] == "SEARCH_CONFIGURATION_REQUIRED"
            assert state["budget"]["known_started"] == 0 and len(search.calls) == before

        # A granular grant cannot be reset to legacy defaults. Revoke only
        # redistribution, then check the same archived file again.
        downgrade = client.put("/settings/research-sources", json={
            "expected_revision": source_snapshot["revision"], "sources": [SOURCE],
        })
        assert downgrade.status_code == 422 and downgrade.json()["error_code"] == "SOURCE_PERMISSIONS_REQUIRED"
        revoked = {**SOURCE, "permissions": {**PUBLISHABLE["permissions"], "redistribute": False}}
        checked(client.put("/settings/research-sources", json={
            "expected_revision": source_snapshot["revision"], "sources": [revoked],
        }))
        restricted = client.get(f"/artifacts/{html_artifact['artifact_id']}").raise_for_status()
        assert restricted.headers["X-SolverScout-Projection"] == "restricted-source"
        assert "Grey Wolf" not in restricted.text and "<script>" not in restricted.text
        assert SEARCH_KEY not in restricted.text and _TEST_KEY not in restricted.text
