"""The agent consumes the existing local index and checks policy before web I/O."""

from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

import httpx
import pytest

from p_mc_optimizer.agent.sources import freeze_policy, search_sources
from p_mc_optimizer.llm.credentials import CredentialBroker
from p_mc_optimizer.persistence import Repository
from p_mc_optimizer.research.contracts import SourceRule
from p_mc_optimizer.research.contracts_v21 import LibrarySourceUpdate
from p_mc_optimizer.research.fetch import DocumentFetcher
from p_mc_optimizer.research.gateway import ResearchGateway
from p_mc_optimizer.research.library_store import LibraryStore
from p_mc_optimizer.research.settings import SearchSettings, SourcesUpdate
from p_mc_optimizer.research.storage import ResearchStore
from p_mc_optimizer.research.transport import Response


def load_a2():
    path = Path(__file__).resolve().parents[2] / "scripts" / "agent_a2_sources.py"
    spec = spec_from_file_location("agent_a2_sources", path)
    module = module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def runtime(tmp_path):
    repo = Repository(tmp_path)
    store = ResearchStore(repo.path, tmp_path / "research")
    gateway = ResearchGateway(store)
    settings = SearchSettings(store, CredentialBroker(), gateway)
    return LibraryStore(store, sanitize=settings.sanitize), settings


def run(runtime, policy, args, reserve=lambda: True):
    return search_sources(*runtime, policy, args, 10, lambda: False, reserve, invocation_id="test-invocation")


def test_a2_sources_real_prior_public_snapshots_local_only(runtime):
    library, settings = runtime
    fixture = load_a2()
    evidence = fixture.prepare_a2_sources(library, settings)
    repeated = fixture.prepare_a2_sources(library, settings)
    assert evidence == repeated
    ids = evidence["source_ids"]
    policy = freeze_policy(settings, evidence["source_policy_id"], source_ids=ids, allow_stale=True, allow_web=False)
    result = run(runtime, policy, {"query": "OriginalDE OriginalPSO", "limit": 2})
    assert result["mode"] == "local" and result["status"] == "partial"
    assert result["fresh_document_attempts"] == result["document_http_requests"] == 0
    expected = {row["source_id"]: row for row in evidence["snapshots"]}
    assert {row["source_id"] for row in result["passages"]} == set(ids)
    for row in result["passages"]:
        origin = expected[row["source_id"]]
        canonical = (fixture.PUBLIC_DOCS / origin["text_file"]).read_bytes().decode()
        assert row["section"] == origin["class_section"] and row["stale"]
        assert row["document_sha256"] == origin["text_sha256"]
        assert row["text"] == canonical[row["start"]:row["end"]]
        assert row["passage_sha256"] == sha256(row["text"].encode()).hexdigest()
        assert row["fetched_at"].replace("Z", "+00:00") == origin["fetched_at"].replace("Z", "+00:00")
    current = run(runtime, policy, {"query": "OriginalDE OriginalPSO", "mode": "local", "freshness": "current"})
    assert not current["passages"]
    assert "LIBRARY_EVIDENCE_STALE" in {row["code"] for row in current["issues"]}
    outside = run(runtime, policy, {"query": "PSO", "source_ids": ["mealpy_docs"]})
    assert outside["status"] == "rejected" and outside["issues"][0]["code"] == "SOURCE_NOT_ALLOWED"


def test_search_disable_and_current_scope_revocation(runtime):
    library, settings = runtime
    proof = load_a2().prepare_a2_sources(library, settings)
    ids = proof["source_ids"]
    denied = freeze_policy(settings, source_ids=ids, allow_search=False)
    result = run(runtime, denied, {"query": "OriginalDE", "mode": "web"})
    assert result["status"] == "rejected" and result["issues"][0]["code"] == "SEARCH_FORBIDDEN_BY_USER"
    frozen = freeze_policy(settings, source_ids=ids, allow_stale=True, allow_web=False)
    current = settings.get_sources()
    settings.update_sources(SourcesUpdate(expected_revision=current.revision, sources=[
        row.model_copy(update={"enabled": False}) if row.source_id == ids[0] else row for row in current.sources
    ]))
    result = run(runtime, frozen, {"query": "OriginalDE", "source_ids": ids[:1], "mode": "local"})
    assert not result["passages"]


def test_web_reuses_robots_fetch_and_charges_redirect_attempts(runtime):
    library, settings = runtime
    base = "https://docs.example.org"
    snapshot = settings.get_sources()
    settings.update_sources(SourcesUpdate(expected_revision=snapshot.revision, sources=(*snapshot.sources,
        SourceRule(source_id="test_docs", label="Docs", hostname="docs.example.org", path_prefixes=("/guide",),
                   source_kind="official_docs", enabled=True),)))
    library.configure("test_docs", LibrarySourceUpdate(expected_revision=0, seed_urls=[base + "/guide/start"]))
    calls = []
    class Transport:
        def get(self, url, timeout, size, conditional):
            calls.append(url)
            if url.endswith("/robots.txt"):
                return Response(404, httpx.Headers({}), b"")
            if url.endswith("/start"):
                return Response(302, httpx.Headers({"location": "/guide/de"}), b"")
            assert url == base + "/guide/de" and timeout <= 10
            return Response(200, httpx.Headers({"content-type": "text/html"}),
                            b"<title>Differential evolution</title><p>Differential evolution test.</p>")
    settings.gateway.fetch = DocumentFetcher(Transport())
    policy = freeze_policy(settings, source_ids=["test_docs"], library=library)
    charges = []
    def reserve():
        charges.append(True)
        return len(charges) <= 1
    result = run(runtime, policy, {"query": "Differential evolution", "mode": "web"}, reserve)
    assert calls == [base + "/robots.txt", base + "/guide/start"]
    assert result["fresh_document_attempts"] == 1 and result["document_http_requests"] == 2
    assert len(charges) == 2 and result["issues"][0]["code"] == "RESEARCH_BUDGET_EXHAUSTED"
    result = run(runtime, policy, {"query": "Differential evolution", "mode": "web"})
    assert result["status"] == "succeeded"
    assert result["fresh_document_attempts"] == 2 and result["passages"][0]["url"] == base + "/guide/de"
    calls.clear()
    result = run(runtime, policy, {"query": "Differential evolution"})
    assert result["mode"] == "local" and result["passages"] and not calls
