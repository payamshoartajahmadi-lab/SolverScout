"""P1 frozen Catalog identities with SQLite and an explicitly mocked numeric supervisor."""

from hashlib import sha256
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from p_mc_optimizer.api import create_app
from p_mc_optimizer.application.errors import ApiError
from p_mc_optimizer.catalog.adapter import environment_id, resolve_configuration, seed_identity
from p_mc_optimizer.catalog.models import CatalogSnapshot, QualificationReport, SolverCardV2, cards_hash
from p_mc_optimizer.catalog.shortlist import shortlist
from p_mc_optimizer.catalog.store import CatalogStore
from p_mc_optimizer.domain.models import Candidate, CandidatePlan, DomainError, ExecutionResult, ProblemProfile
from p_mc_optimizer.llm.formulation import RoleOutputError
from p_mc_optimizer.llm.research_v2 import AdvisorContextV2, AdvisorContextV21, validate_output
from p_mc_optimizer.persistence import Repository
from p_mc_optimizer.persistence.repository import json_text
from p_mc_optimizer.research.contracts import AdvisorPlanV2
from p_mc_optimizer.research.contracts_v21 import AdvisorPlanV21
from p_mc_optimizer.selection.policies import derive_seed, rank_pilots
from p_mc_optimizer.workflow import graph
from p_mc_optimizer.workflow.catalog_v2 import CatalogWorkflow

IMPLEMENTATIONS = {
    "de": "mealpy:evolutionary_based.DE:OriginalDE",
    "pso": "mealpy:swarm_based.PSO:OriginalPSO",
    "abc": "mealpy:swarm_based.ABC:OriginalABC",
    "woa": "mealpy:swarm_based.WOA:OriginalWOA",
    "gwo": "mealpy:swarm_based.GWO:OriginalGWO",
}
DE = IMPLEMENTATIONS["de"]
TOKEN = "TEST_FIXTURE_P1_LOOPBACK"
PROBLEM_FILE = Path(__file__).parents[1] / "examples/quadratic_2d.json"


def card(family, population):
    implementation = IMPLEMENTATIONS[family]
    config = resolve_configuration(implementation, {"pop_size": population})
    return SolverCardV2(
        implementation_id=implementation, config_id=config.config_id, family_id=family,
        library_version=config.library_version, adapter_version=config.adapter_version,
        seed_identity=seed_identity(implementation), configuration=config, pilot_500_compatible=True,
        qualified_report=QualificationReport(
            config_id=config.config_id, status="qualified", pilot_500_compatible=True, checks=(),
            environment=environment_id(),
        ),
    )


def catalog(cards):
    ordered = tuple(sorted(cards, key=lambda row: (row.implementation_id, row.config_id)))
    return CatalogSnapshot(cards=ordered, catalog_hash=cards_hash(ordered))


def candidate(row):
    return Candidate(algorithm_id=row.implementation_id, config_id=row.config_id,
                     rationale_fa="نامزد آزمایشی", evidence_refs=[])


def frozen_input(snapshot, selected):
    return {
        "schema_version": "2.0", "catalog_hash": snapshot.catalog_hash, "llm_profile": None,
        "input": {"kind": "structured_problem", "problem": json.loads(PROBLEM_FILE.read_text())},
        "policy": {
            "policy_version": "2.0", "portfolio_id": "continuous_catalog_v2",
            "selection_policy": "catalog_fixed", "fixed_implementation_id": selected.implementation_id,
            "fixed_config_id": selected.config_id, "master_seed": 1405, "max_objective_evaluations": 1002,
            "max_compute_seconds": 30, "explain_via_llm": False,
        },
    }


def report_of(request, **changes):
    return ExecutionResult.model_validate({
        "job_id": request.job_id, "execution_id": request.execution_id, "phase": request.phase,
        "execution_status": "completed", "termination_reason": "solver_stop", "best": None,
        "started_evaluations": 0, "successful_evaluations": 0, "failed_evaluations": 0,
        "rejected_proposals": 0, "elapsed_compute_seconds": 0.0, "overshoot_seconds": 0.0,
        "history_complete": False, "history_sha256": None, "profile_features": None,
        "validation": None, "error": None, "fingerprint": {},
        **changes,
    })


@pytest.fixture
def fixed(tmp_path, monkeypatch):
    low, high = card("de", 30), card("de", 40)
    snapshot = catalog((low, high))
    repo = Repository(tmp_path)
    monkeypatch.setattr(CatalogStore, "snapshot_with_defaults", lambda self: (snapshot, {DE: low.config_id}))
    monkeypatch.setattr(CatalogStore, "list_implementations", lambda self, **kwargs: {
        "catalog_hash": snapshot.catalog_hash, "discovered_count": 1,
    })

    def forbidden(*args, **kwargs):
        pytest.fail("Unexpected external model dispatch")

    app = create_app(tmp_path, TOKEN, transport=forbidden, agent_autostart=False)
    def recorded_result(request, *, history_path, **kwargs):
        history_path.write_bytes(b"")
        return report_of(request, history_complete=True, history_sha256=sha256(b"").hexdigest())

    numeric = Mock(side_effect=recorded_result)
    monkeypatch.setattr(graph, "run_execution", numeric)
    return repo, TestClient(app, headers={"X-PMC-Internal-Token": TOKEN}), snapshot, low, high, numeric


def submit(client, payload, key=None):
    return client.post("/jobs", json=payload, headers={"Idempotency-Key": key or str(uuid4())})


def freeze_fixed(fixed, selected):
    repo, client, snapshot, *_ = fixed
    payload = frozen_input(snapshot, selected)
    response = submit(client, payload)
    assert response.status_code == 202, response.text
    job_id = response.json()["job_id"]
    owner = str(uuid4())
    assert repo.claim_job(owner, job_id=job_id)
    workflow = CatalogWorkflow(repo, job_id, owner)
    workflow.freeze_problem()
    assert workflow.prepare_candidates() is None
    workflow.propose_candidates()
    workflow.validate_plan()
    workflow.select_solver()
    return workflow


def test_m06_explicit_fixed_variants_preserve_independent_requests(fixed, monkeypatch):
    repo, client, snapshot, low, high, numeric = fixed
    for selected, population in ((low, 30), (high, 40)):
        workflow = freeze_fixed(fixed, selected)
        workflow.run_main_trial()
        request = numeric.call_args.args[0]
        assert (request.trial.config_id, request.trial.catalog_hash) == (selected.config_id, snapshot.catalog_hash)
        assert request.trial.numeric_execution.effective_configuration.kwargs()["pop_size"] == population
        assert repo.list_executions(workflow.job_id)[0]["request"]["configuration_snapshot"]["pop_size"] == population
        workflow.build_report_data()
        workflow.explain_result()
        workflow.finalize_job()
        assert repo.get_report(workflow.job_id)["report"]["selected_configuration"]["effective_parameters"]["pop_size"] == population
    assert numeric.call_count == 2
    key = str(uuid4())
    request = frozen_input(snapshot, high)
    previous = submit(client, request, key)
    assert previous.status_code == 202
    freeze = Mock(side_effect=AssertionError("Idempotent admission must reuse the frozen job"))
    monkeypatch.setattr(CatalogStore, "snapshot_with_defaults", freeze)
    assert submit(client, request, key).json()["job_id"] == previous.json()["job_id"]
    freeze.assert_not_called()
    assert repo.get_v2_snapshot(previous.json()["job_id"])["catalog_advisor_selection"]["defaults"] == {DE: low.config_id}


@pytest.mark.parametrize("kind,reason", [
    ("absent", "CATALOG_QUALIFICATION_REQUIRED"), ("wrong_method", "CATALOG_QUALIFICATION_REQUIRED"),
    ("old_hash", "STALE_CATALOG"),
])
def test_m06_invalid_request_is_rejected_before_job_creation(fixed, kind, reason):
    repo, client, snapshot, _, high, numeric = fixed
    payload = frozen_input(snapshot, high)
    if kind == "absent":
        payload["policy"]["fixed_config_id"] = "a" * 64
    elif kind == "wrong_method":
        payload["policy"]["fixed_implementation_id"] = IMPLEMENTATIONS["pso"]
    else:
        payload["catalog_hash"] = "a" * 64
    response = submit(client, payload)
    assert response.json()["error_code"] == reason
    assert repo.list_jobs() == []
    numeric.assert_not_called()


@pytest.mark.parametrize("query", ["DE PSO GWO ABC", "DE PSO"])
def test_m07_alternate_never_changes_fts_default_order(query):
    defaults = [card(family, 30) for family in IMPLEMENTATIONS]
    ids = {row.implementation_id: row.config_id for row in defaults}
    base = shortlist(catalog(defaults), dimension=2, limit=3, query=query, default_config_ids=ids)
    de120 = card("de", 120)
    added = shortlist(catalog(defaults + [de120]), dimension=2, limit=3, query=query, default_config_ids=ids)
    assert added.cards == base.cards
    assert {tuple(row.items()) for row in added.excluded if row["config_id"] != de120.config_id} == {
        tuple(row.items()) for row in base.excluded
    }
    assert next(row["reason"] for row in added.excluded if row["config_id"] == de120.config_id) == "ALTERNATE_CONFIGURATION"
    blocked = shortlist(catalog(defaults + [de120]), dimension=2, limit=3,
                        default_config_ids=ids, numeric_exclusions={ids[DE]: "TEST_BLOCKED"})
    assert all(row.implementation_id != DE for row in blocked.cards)
    assert next(row["reason"] for row in blocked.excluded if row["config_id"] == de120.config_id) == (
        "DEFAULT_CONFIGURATION_UNAVAILABLE"
    )


@pytest.mark.parametrize("version,context_class,plan_class,kwargs", [
    ("2.0", AdvisorContextV2, AdvisorPlanV2, {"require_web": False}),
    ("2.1", AdvisorContextV21, AdvisorPlanV21, {"require_evidence": False, "library_snapshot_id": None}),
])
def test_m08_advisor_requires_distinct_representatives_and_exact_pair(version, context_class, plan_class, kwargs):
    cards = [card(family, 30) for family in ("de", "pso", "abc")]
    different = card("de", 40)
    profile = ProblemProfile(
        n_variables=2, lower=[-5, -5], upper=[5, 5], widths=[10, 10], objective_sense="minimize",
        sample_count=492, objective_scale=1, score_min=0, score_median=1, score_max=2, normalized_iqr=1,
        normalized_std=1, mean_evaluation_seconds=0.1,
    )
    context_payload = {
        "problem": json.loads(PROBLEM_FILE.read_text()), "profile": profile,
        "solver_cards": [row.model_dump(mode="json") for row in cards], "evidence": [], "candidate_count": 3,
        **kwargs,
    }
    with pytest.raises(ValidationError, match="one configuration"):
        context_class.model_validate({
            **context_payload, "solver_cards": context_payload["solver_cards"] + [different.model_dump(mode="json")],
        })
    context = context_class.model_validate(context_payload)
    plan_payload = {
        "schema_version": version, "status": "ready", "research_findings": [], "reason_codes": [],
        "uncertainty_notes": None, "candidates": [
            {"implementation_id": row.implementation_id, "config_id": row.config_id,
             "card_ref": row.implementation_id, "rationale_fa": "نامزد آزمایشی", "evidence_refs": [],
             "evidence_scope": None} for row in cards
        ],
    }
    schema = "advisor.v2.1" if version == "2.1" else "advisor.v2"
    validate_output(schema, plan_class.model_validate(plan_payload), context)
    plan_payload["candidates"][0]["config_id"] = different.config_id
    with pytest.raises((DomainError, RoleOutputError)):
        validate_output(schema, plan_class.model_validate(plan_payload), context)


def _new_trial(workflow, selected):
    revision = workflow.revision
    identity = str(uuid4())
    return workflow.build_trial(
        revision, algorithm_id=DE, config_id=selected.config_id, job_id=workflow.job_id, trial_id=str(uuid4()),
        attempt_id=identity, idempotency_key=identity,
        seed=derive_seed(1405, revision.problem_math_hash, "main", seed_identity(DE), 0),
        phase="main", replicate_index=0, evaluation_quota=workflow.policy.main_evaluations, deadline_seconds=15.0,
    )


def test_m09_tampered_fixed_plan_and_mixed_pilots_cannot_dispatch(fixed):
    repo, _, _, low, high, numeric = fixed
    workflow = freeze_fixed(fixed, high)
    trial = _new_trial(workflow, high)
    workflow.keep("candidate_plan", {"candidates": [candidate(low).model_dump(mode="json")], "uncertainty_notes": None})
    with pytest.raises(DomainError, match="نامزد"):
        workflow.run_main_trial()
    with pytest.raises(DomainError, match="نامزد"):
        repo.start_execution(workflow.job_id, "main", 500, 15.0, trial_request=trial, worker_id=workflow.worker_id)
    assert repo.list_executions(workflow.job_id) == []
    assert repo.get_job(workflow.job_id)["budget"]["allocated"] == 0
    numeric.assert_not_called()
    plan = CandidatePlan(candidates=[candidate(low)], uncertainty_notes=None)
    with pytest.raises(DomainError, match="پایلوت"):
        rank_pilots([(trial, None)], plan, allowed_configs={DE: low.config_id})


def test_m10_exact_replay_and_different_request_after_restart(fixed):
    repo, _, _, _, high, numeric = fixed
    workflow = freeze_fixed(fixed, high)
    workflow.run_main_trial()
    expected = repo.list_executions(workflow.job_id)[0]
    restarted = Repository(repo.data_dir)
    resumed = CatalogWorkflow(restarted, workflow.job_id, workflow.worker_id)
    replayed = resumed._execute("main", 500, algorithm_id=DE, config_id=high.config_id)
    assert replayed.execution_id == expected["execution_id"] and numeric.call_count == 1
    trial = _new_trial(resumed, high)
    exact = restarted.start_execution(resumed.job_id, "main", 500, 15.0, trial_request=trial,
                                      worker_id=resumed.worker_id)
    assert exact["execution_id"] == expected["execution_id"] and exact["created"] is False
    changed = trial.model_copy(update={"seed": trial.seed + 1})
    with pytest.raises(ApiError) as repository_conflict:
        restarted.start_execution(resumed.job_id, "main", 500, 15.0, trial_request=changed,
                                  worker_id=resumed.worker_id)
    assert repository_conflict.value.error_code == "IDEMPOTENCY_CONFLICT"
    with pytest.raises(ApiError) as workflow_conflict:
        resumed._execute("main", 501, algorithm_id=DE, config_id=high.config_id)
    assert workflow_conflict.value.error_code == "IDEMPOTENCY_CONFLICT"
    assert restarted.list_executions(resumed.job_id) == [expected]
    assert restarted.get_job(resumed.job_id)["budget"]["allocated"] == 500
    assert numeric.call_count == 1


def test_m10_changed_plan_and_decision_cannot_reuse_main_slot(fixed):
    repo, _, _, low, high, numeric = fixed
    workflow = freeze_fixed(fixed, low)
    workflow.run_main_trial()
    before = repo.list_executions(workflow.job_id)
    # Deliberately simulate a historical slot with valid DE30 and inconsistent newer selection DE40.
    updated_policy = {**repo.get_job(workflow.job_id)["policy"], "fixed_config_id": high.config_id}
    with repo.transaction() as connection:
        connection.execute("UPDATE jobs SET policy=? WHERE job_id=?", (json_text(updated_policy), workflow.job_id))
    workflow.keep("solver_cards", [high.model_dump(mode="json")])
    workflow.keep("candidate_plan", {"candidates": [candidate(high).model_dump(mode="json")], "uncertainty_notes": None})
    repo.put_decision(workflow.job_id, {**repo.get_decision(workflow.job_id), "decision_id": str(uuid4()),
                                       "selected_config_id": high.config_id}, worker_id=workflow.worker_id)
    resumed = CatalogWorkflow(Repository(repo.data_dir), workflow.job_id, workflow.worker_id)
    with pytest.raises(ApiError) as conflict:
        resumed.run_main_trial()
    assert conflict.value.error_code == "IDEMPOTENCY_CONFLICT"
    with pytest.raises(ApiError) as conflict:
        trial = _new_trial(resumed, high)
        repo.start_execution(resumed.job_id, "main", 500, 15.0, trial_request=trial, worker_id=resumed.worker_id)
    assert conflict.value.error_code == "IDEMPOTENCY_CONFLICT"
    assert repo.list_executions(resumed.job_id) == before
    assert numeric.call_count == 1


def test_m11_recovery_preserves_reserved_configuration_and_unknown_charge(fixed):
    repo, _, _, _, high, numeric = fixed
    workflow = freeze_fixed(fixed, high)
    trial = _new_trial(workflow, high)
    allocated = repo.start_execution(workflow.job_id, "main", 500, 15.0, trial_request=trial,
                                     worker_id=workflow.worker_id)
    repo.record_started(allocated["execution_id"], sequence=1, worker_id=workflow.worker_id)
    before = repo.get_v2_snapshot(workflow.job_id)
    restarted = Repository(repo.data_dir)
    assert restarted.recover_expired_jobs(force=True) == [workflow.job_id]
    assert restarted.get_v2_snapshot(workflow.job_id) == before
    result = restarted.get_job(workflow.job_id)
    assert result["job_status"] == "failed"
    assert result["budget"]["known_started"] == 1 and result["budget"]["charged_unknown"] == 499
    assert result["budget"]["reserved_active"] == 0
    report = restarted.get_report(workflow.job_id)["report"]
    assert report["selected_configuration"]["config_id"] == high.config_id
    assert report["trials"][0]["effective_parameters"]["pop_size"] == 40
    assert len(restarted.list_executions(workflow.job_id)) == 1
    numeric.assert_not_called()


def test_m12_repository_rejects_wrong_parameters_under_right_hash(fixed):
    repo, _, _, low, high, numeric = fixed
    workflow = freeze_fixed(fixed, high)
    valid = _new_trial(workflow, high)
    changed = valid.model_copy(update={"configuration_snapshot": low.configuration.kwargs()})
    with pytest.raises(DomainError) as error:
        repo.start_execution(workflow.job_id, "main", 500, 15.0, trial_request=changed,
                             worker_id=workflow.worker_id)
    assert error.value.code == "NUMERIC_POLICY_INVALID"
    assert repo.list_executions(workflow.job_id) == []
    assert repo.get_job(workflow.job_id)["budget"]["allocated"] == 0
    numeric.assert_not_called()
