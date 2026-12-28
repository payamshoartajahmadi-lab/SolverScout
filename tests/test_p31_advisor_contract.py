"""Offline replay of the actual failed P3.1 advisor responses, with mock transport.

The hypothetical corrected response is a contract test only, never a new live
model result. The workflow test stops at candidate validation before any pilot.
"""
from copy import deepcopy
import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from p_mc_optimizer.catalog.store import CatalogStore
from p_mc_optimizer.llm.models import ProviderSnapshot
from p_mc_optimizer.llm.provider import call_provider
from p_mc_optimizer.llm.research_v2 import SCHEMAS, validate_output
from p_mc_optimizer.workflow.catalog_v2 import CatalogWorkflow
from test_llm_gateway import _PROFILE_SETTINGS, _TEST_KEY, checked, completion
from test_llm_workflow import configure, local_api
from test_p1_workflow import card, catalog, frozen_input, submit
from test_p2_catalog_workflow import _measure

RECORD = Path(__file__).parent / "fixtures/p31_advisor_recorded_responses.json"
PROBLEM = Path(__file__).parents[1] / "examples/p3_catalog_product.json"


def recorded():
    return json.loads(RECORD.read_bytes())


def repaired_response(version="2.0"):
    """Change only the bad reference field in the recorded proposal (offline)."""
    result = recorded()["first_response"]
    result["schema_version"] = version
    for candidate in result["candidates"]:
        candidate["evidence_refs"] = []
    return result


def _context(schema, *, required=False, passages=False):
    version = "2.1" if schema.endswith(".1") else "2.0"
    cards = [card(family, pop).model_dump(mode="json") for family, pop in (("de", 40), ("abc", 30), ("pso", 30))]
    evidence = []
    if passages:
        for index, row in enumerate(cards):
            text = f"The supplied passage names {row['implementation_id'].rsplit(':', 1)[-1]}."
            passage = {"schema_version": version, "evidence_id": f"p{index}", "document_id": f"doc{index}",
                       "text": text, "start": 0, "end": len(text)}
            if version == "2.1":
                passage.update(version_id=f"v{index}", observation_id=f"o{index}", source_id="fixture",
                               url="https://methods.example.test/solvers", selection_method="local_search")
            evidence.append(passage)
    values = {
        "problem": json.loads(PROBLEM.read_bytes()), "solver_cards": cards, "evidence": evidence,
        "candidate_count": 3, "profile": {"n_variables": 2, "lower": [-1, -1], "upper": [1, 1],
            "widths": [2, 2], "objective_sense": "minimize", "sample_count": 492, "objective_scale": 1,
            "score_min": -0.8, "score_max": 0.8, "score_median": 0, "normalized_iqr": 0.2,
            "normalized_std": 0.3, "mean_evaluation_seconds": 0.0},
    }
    if version == "2.0":
        values["require_web"] = required
    else:
        values.update(require_evidence=required, library_snapshot_id="fixture" if passages else None)
    return SCHEMAS[schema][1].model_validate(values)


def _fixture_call(schema, context, response):
    """A single mock HTTP exchange through the production request/parser path."""
    snapshot = ProviderSnapshot.model_validate({**_PROFILE_SETTINGS, "profile_id": "fixture-profile", "revision": 1,
        "credential_ref": "fixture-ref", "provider_snapshot_hash": "a" * 64})
    requests = []

    def send(request):
        requests.append(json.loads(request.content))
        return completion(response)

    result = call_provider(snapshot, _TEST_KEY, schema, context,
                           transport=httpx.MockTransport(send), sanitize=lambda value: value)
    assert len(requests) == 1
    return result, requests[0]


def _assert_contract_prompt(system, flag):
    assert f"When {flag} is false and evidence is empty" in system
    assert 'status="ready"' in system
    assert "evidence_refs=[] and evidence_scope=null" in system
    assert "research_findings=[]" in system
    assert "Do not return insufficient_evidence solely" in system
    assert "not a passage evidence_id" in system
    assert f"When {flag} is true" in system


def test_original_responses_preserved_and_hypothetical_correction_passes_contract_only():
    data = recorded()
    context = _context("advisor.v2")
    assert data["require_web"] is False and data["evidence"] == []
    assert data["solver_cards"] == [{key: row[key] for key in ("implementation_id", "config_id")}
                                     for row in context.solver_cards]
    plan_model = SCHEMAS["advisor.v2"][2]
    with pytest.raises(ValidationError) as error:
        plan_model.model_validate(data["first_response"])
    assert [item["loc"] for item in error.value.errors()] == [("candidates", index) for index in range(3)]
    assert all(item["type"] == "advisor_evidence_scope" for item in error.value.errors())
    second = plan_model.model_validate(data["second_response"])
    validate_output("advisor.v2", second, context)
    assert second.status == "insufficient_evidence" and second.reason_codes == ("no_evidence_refs",)
    repaired = repaired_response()
    for first_item, fixed_item in zip(data["first_response"]["candidates"], repaired["candidates"], strict=True):
        assert first_item["evidence_refs"] == [first_item["config_id"]]
        assert fixed_item == {**first_item, "evidence_refs": []}
    corrected = plan_model.model_validate(repaired)
    assert corrected.status == "ready"
    validate_output("advisor.v2", corrected, context)


@pytest.mark.parametrize("repair_ready", [True, False])
def test_real_catalog_workflow_and_gateway_repair_wire_from_recorded_failure(tmp_path, monkeypatch, repair_ready):
    """All provider completions are fixtures, including the mock connection check."""
    data = recorded()
    low, high, pso, abc = card("de", 30), card("de", 40), card("pso", 30), card("abc", 30)
    snapshot = catalog((low, high, pso, abc))
    defaults = {row.implementation_id: row.config_id for row in (low, pso, abc)}
    monkeypatch.setattr(CatalogStore, "snapshot_with_defaults", lambda _self: (snapshot, defaults))
    monkeypatch.setattr(CatalogStore, "list_implementations", lambda _self, **_: {
        "catalog_hash": snapshot.catalog_hash, "discovered_count": 3,
    })
    observed = []

    def responder(request):
        body = json.loads(request.content)
        schema = body["response_format"]["json_schema"]["name"]
        if schema == "connection_test_v1":
            return completion({"ok": True})
        assert schema == "advisor_v2" and len(observed) < 2
        system = body["messages"][0]["content"]
        context = json.loads(body["messages"][1]["content"])
        _assert_contract_prompt(system, "require_web")
        assert "supplementary facts" in system and "These measurements do not supply passage evidence_ids" in system
        assert context["require_web"] is False and context["evidence"] == []
        assert context["configuration_profile"]["sample_count"] == 492
        assert {k["implementation_id"]: k["config_id"] for k in context["solver_cards"]} == {
            k["implementation_id"]: k["config_id"] for k in data["solver_cards"]}
        observed.append(context)
        if len(observed) == 1:
            assert "repair" not in context
            return completion(data["first_response"])
        errors = context["repair"]["field_errors"]
        assert len(errors) == 3
        for index, error in enumerate(errors):
            assert error.startswith(f"candidates.{index}.evidence_refs/evidence_scope:")
            assert "Set evidence_refs=[] and evidence_scope=null" in error
            assert "Never cite card/config IDs" in error
            assert len(error) <= 180
        assert json.loads(context["repair"]["previous_output"]) == data["first_response"]
        assert {key: value for key, value in context.items() if key != "repair"} == observed[0]
        return completion(repaired_response() if repair_ready else data["second_response"])

    with local_api(tmp_path, httpx.MockTransport(responder), agent_autostart=False) as (repo, client, address, token):
        profile, _ = configure(client, _PROFILE_SETTINGS, _TEST_KEY)
        payload = frozen_input(snapshot, low)
        payload["input"]["problem"] = json.loads(PROBLEM.read_bytes())
        payload["llm_profile"] = {key: profile[key] for key in ("profile_id", "revision")}
        for key in ("fixed_implementation_id", "fixed_config_id"):
            payload["policy"].pop(key)
        payload["policy"].update(selection_policy="catalog_llm_then_pilot", configuration_policy="ela_de_v1",
                                 max_objective_evaluations=5502, max_compute_seconds=120)
        job_id = checked(submit(client, payload), 202)["job_id"]
        owner = str(uuid4())
        assert repo.claim_job(owner, job_id=job_id)
        workflow = CatalogWorkflow(repo, job_id, owner, api_url=address, token=token)
        workflow.freeze_problem()
        assert workflow.prepare_candidates() is None
        phases = _measure(monkeypatch, workflow)
        workflow.phase("planning")
        workflow.propose_candidates()
        assert len(observed) == 2
        with repo.connect() as conn:
            calls = conn.execute("SELECT attempt_no,status,error FROM llm_calls WHERE job_id=? ORDER BY attempt_no",
                                 (job_id,)).fetchall()
        assert [(row["attempt_no"], row["status"]) for row in calls] == [(1, "failed"), (2, "succeeded")]
        assert json.loads(calls[0]["error"])["field_errors"] == observed[1]["repair"]["field_errors"]
        assert phases == ["preflight", "profile"]  # fixture-only numeric records; no pilot/main solver dispatch.
        assert workflow.job["budget"]["known_started"] == 500
        if repair_ready:
            workflow.validate_plan()
            assert len(workflow.workflow["candidate_plan"]["candidates"]) == 3
            assert workflow.workflow["proposal_source"] == "catalog_advisor"
        else:
            assert not workflow.workflow.get("candidate_plan")
            assert workflow.workflow["stop"]["error"]["error_code"] == "RESEARCH_EVIDENCE_INSUFFICIENT"


@pytest.mark.parametrize("schema,version,flag", [("advisor.v2", "2.0", "require_web"),
                                                   ("advisor.v2.1", "2.1", "require_evidence")])
def test_both_advisor_modes_have_exact_empty_evidence_guidance(schema, version, flag):
    context = _context(schema)
    wrong = recorded()["first_response"]
    wrong["schema_version"] = version
    for candidate in wrong["candidates"]:
        candidate["evidence_scope"] = "method_level"
    # A config ID with a non-null scope is well-shaped but still not valid evidence.
    failure, request = _fixture_call(schema, context, wrong)
    _assert_contract_prompt(request["messages"][0]["content"], flag)
    assert failure["error"]["error_code"] == "LLM_SCHEMA_INVALID"
    fields = failure["error"]["field_errors"]
    assert fields[0].startswith("candidates.0.evidence_refs:")
    assert "Set evidence_refs=[] and evidence_scope=null" in fields[0]
    assert len(fields[0]) <= 180
    valid, _ = _fixture_call(schema, context, repaired_response(version))
    assert valid["status"] == "succeeded" and valid["output"]["status"] == "ready"


@pytest.mark.parametrize("schema,version", [("advisor.v2", "2.0"), ("advisor.v2.1", "2.1")])
def test_existing_required_and_optional_passage_rules_remain_enforced(schema, version):
    required_context = _context(schema, required=True, passages=True)
    optional_context = _context(schema, required=False, passages=True)
    payload = repaired_response(version)
    for index, candidate in enumerate(payload["candidates"]):
        candidate["evidence_refs"] = [f"p{index}"]
        candidate["evidence_scope"] = "method_level"
    for context in (required_context, optional_context):
        valid, _ = _fixture_call(schema, context, payload)
        assert valid["status"] == "succeeded" and valid["output"]["status"] == "ready"
    # Optional actual evidence may be cited, or omitted. Mandatory evidence may not be omitted.
    invalid, _ = _fixture_call(schema, required_context, repaired_response(version))
    detail = invalid["error"]["field_errors"][0]
    assert detail.startswith("candidates.0.evidence_refs:") and "at least one is required" in detail
    assert invalid["status"] == "failed"
    valid, _ = _fixture_call(schema, optional_context, repaired_response(version))
    assert valid["status"] == "succeeded"
    # Both modes continue to reject invented IDs and real passages for the wrong variant.
    for context in (required_context, optional_context):
        for reference, expected in (("another-job-evidence", "supplied evidence_ids"), ("p1", "exact implementation variant")):
            wrong = deepcopy(payload)
            wrong["candidates"][0]["evidence_refs"] = [reference]
            result, _ = _fixture_call(schema, context, wrong)
            assert result["status"] == "failed"
            detail = result["error"]["field_errors"][0]
            assert detail.startswith("candidates.0.evidence_") and expected in detail
            assert len(detail) <= 180 and reference not in detail
    # When a required snapshot is actually empty, the corrective instruction must not waive evidence.
    empty_required = _context(schema, required=True)
    result, _ = _fixture_call(schema, empty_required, repaired_response(version))
    assert result["status"] == "failed"
    assert "Return status=insufficient_evidence" in result["error"]["field_errors"][0]
