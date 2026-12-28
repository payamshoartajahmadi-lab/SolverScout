"""Job-local reservations and outcomes under controlled, offline corruption."""
from hashlib import sha256
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from p_mc_optimizer.api.library_jobs import LibraryJobs
from p_mc_optimizer.api.research_v2 import ResearchJobs
from p_mc_optimizer.application.jobs import ApplicationService
from p_mc_optimizer.catalog.budget_models import BaseCatalogAuthorization
from p_mc_optimizer.catalog.store import CatalogStore
from p_mc_optimizer.catalog.trials import apply_budget_configuration, catalog_trial_request
from p_mc_optimizer.domain.models import DomainError, EvaluationRecord
from p_mc_optimizer.persistence import Repository
from p_mc_optimizer.persistence.repository import OutcomeIdentityError, json_text
from p_mc_optimizer.research.contracts import CreateJobV2, SourceSnapshot
from p_mc_optimizer.research.contracts_v21 import CreateJobV21
from p_mc_optimizer.selection.policies import derive_seed
from p_mc_optimizer.workflow.catalog_v2 import CatalogWorkflow
from p_mc_optimizer.workflow.library_v21 import LibraryWorkflow
from test_p1_workflow import DE, candidate, card, catalog, fixed, freeze_fixed, frozen_input, report_of


def automatic_job(tmp_path, version, *, historical=False):
    base, alternate, pso, abc = card("de", 30), card("de", 40), card("pso", 30), card("abc", 30)
    representatives = (base, pso, abc)
    snapshot = catalog(representatives if historical else (*representatives, alternate))
    repo = Repository(tmp_path)
    store = CatalogStore(repo.path)
    defaults = {row.implementation_id: row.config_id for row in representatives}
    store.snapshot_with_defaults = lambda: (snapshot, defaults)
    store.list_implementations = lambda **kwargs: {"catalog_hash": snapshot.catalog_hash, "discovered_count": 3}
    llm = SimpleNamespace(profile_snapshot=lambda *args, **kwargs: None)
    request = frozen_input(snapshot, base)
    request["llm_profile"] = {"profile_id": str(uuid4()), "revision": 1}
    request["policy"]["max_objective_evaluations"] = 10000
    if version == "2.0":
        request["policy"].update(
            selection_policy="catalog_llm_then_pilot", fixed_implementation_id=None, fixed_config_id=None,
        )
        service = ResearchJobs(repo, llm, None, store)
        contract, workflow = CreateJobV2, CatalogWorkflow
    else:
        request.update(schema_version="2.1", source_revision=1)
        policy = request["policy"]
        policy.update(policy_version="2.1", selection_policy="evidence_research_then_pilot")
        for key in ("fixed_implementation_id", "fixed_config_id"):
            del policy[key]
        settings = SimpleNamespace(get_sources=lambda *_: SourceSnapshot(revision=1, sources=()))
        service = LibraryJobs(repo, llm, settings, store, None, None, None, None)
        contract, workflow = CreateJobV21, LibraryWorkflow
    job = ApplicationService(repo, freeze_v2=service.freeze).create_job(
        contract.model_validate(request), str(uuid4()),
    )
    owner = str(uuid4())
    assert repo.claim_job(owner, job_id=job["job_id"])
    context = workflow(repo, job["job_id"], owner)
    context.freeze_problem()
    if historical:
        old = repo.get_v2_snapshot(context.job_id)
        del old["catalog_advisor_selection"], old["catalog_readiness"]["qualified_configuration_count"]
        replace_snapshot(context, old)
    assert context.prepare_candidates() is None
    return context, representatives, alternate


def replace_snapshot(workflow, snapshot):
    with workflow.repo.transaction() as connection:
        connection.execute("UPDATE job_v2_snapshots SET payload=? WHERE job_id=?",
                           (json_text(snapshot), workflow.job_id))


def plan(workflow, cards):
    workflow.keep("candidate_plan", {"candidates": [candidate(row).model_dump(mode="json") for row in cards],
                                    "uncertainty_notes": None})


def reserve(workflow, card, phase):
    revision = workflow.revision
    quota = workflow.policy.pilot_evaluations if phase == "pilot" else workflow.policy.main_evaluations
    trial = catalog_trial_request(
        revision, snapshot=workflow.catalog, implementation_id=card.implementation_id, config_id=card.config_id,
        job_id=workflow.job_id, trial_id=str(uuid4()), attempt_id=str(uuid4()), idempotency_key=str(uuid4()),
        seed=derive_seed(workflow.policy.master_seed, revision.problem_math_hash, phase, card.seed_identity, 0),
        phase=phase, replicate_index=0, evaluation_quota=quota, deadline_seconds=15.0,
    )
    snapshot = workflow.numeric_execution
    report = snapshot["base_qualification_reports"][card.config_id]
    authorization = BaseCatalogAuthorization(
        kind="base_catalog", base_config_id=card.config_id, catalog_hash=workflow.catalog.catalog_hash,
        qualified_report=report["report"], qualified_report_hash=report["report_hash"],
    )
    return workflow.repo.start_execution(
        workflow.job_id, phase, quota, 15.0, trial_request=apply_budget_configuration(trial, snapshot, authorization),
        worker_id=workflow.worker_id,
    )


@pytest.mark.parametrize("version", ["2.0", "2.1"])
def test_automatic_catalog_reservation_requires_frozen_plan_representative_and_decision(tmp_path, version):
    workflow, representatives, alternate = automatic_job(tmp_path, version)
    base, pso, abc = representatives
    with pytest.raises(DomainError, match="برنامه"):
        reserve(workflow, base, "pilot")
    plan(workflow, (alternate, pso, abc))
    # The mutable shortlist alone cannot promote a different configuration of the same method.
    workflow.keep("solver_cards", [row.model_dump(mode="json") for row in (alternate, pso, abc)])
    with pytest.raises(DomainError, match="فهرست"):
        reserve(workflow, alternate, "pilot")
    workflow.prepare_candidates()
    plan(workflow, representatives)
    with pytest.raises(DomainError, match="تصمیم"):
        reserve(workflow, base, "main")
    assert workflow.repo.list_executions(workflow.job_id) == []
    assert workflow.job["budget"]["allocated"] == 0
    workflow.repo.put_decision(workflow.job_id, {
        "decision_id": str(uuid4()), "selected_algorithm_id": base.implementation_id,
        "selected_config_id": base.config_id,
    }, worker_id=workflow.worker_id)
    assert reserve(workflow, base, "main")["created"]


def test_new_catalog_missing_binding_fails_before_candidate_reuse(tmp_path):
    workflow, representatives, _ = automatic_job(tmp_path, "2.0")
    plan(workflow, representatives)
    snapshot = workflow.repo.get_v2_snapshot(workflow.job_id)
    del snapshot["catalog_advisor_selection"]
    replace_snapshot(workflow, snapshot)
    with pytest.raises(DomainError, match="نماینده"):
        workflow.prepare_candidates()
    with pytest.raises(DomainError, match="نماینده"):
        reserve(workflow, representatives[0], "pilot")
    assert workflow.job["budget"]["allocated"] == 0


def test_historical_catalog_single_card_reopens_without_promoting_another_configuration(tmp_path):
    workflow, representatives, _ = automatic_job(tmp_path, "2.0", historical=True)
    plan(workflow, representatives)
    first = reserve(workflow, representatives[0], "pilot")
    reloaded = CatalogWorkflow(Repository(tmp_path), workflow.job_id, workflow.worker_id)
    replay = reserve(reloaded, representatives[0], "pilot")
    assert first["created"] and not replay["created"]
    assert replay["execution_id"] == first["execution_id"]
    assert reloaded.job["budget"]["allocated"] == 500


def emit_record(request, history_path, on_event, *, change_best=False):
    assert on_event({"kind": "started", "sequence": 1})
    record = EvaluationRecord(
        job_id=request.job_id, execution_id=request.execution_id, trial_id=request.trial.trial_id,
        attempt_id=request.execution_id, stage_execution_id=None, evaluation_id=str(uuid4()), sequence=1,
        phase=request.phase, evaluation_kind="objective", x=[0.0, 0.0], objective_raw=1.0,
        score_for_minimization=1.0, status="successful", evaluation_seconds=0.0,
        problem_math_hash=request.revision.problem_math_hash, evaluator_version=request.trial.evaluator_version,
    )
    data = (record.model_dump_json() + "\n").encode()
    history_path.write_bytes(data)
    best = record.model_copy(update={"evaluation_id": str(uuid4())}) if change_best else record
    return report_of(request, best=best, history_complete=True, history_sha256=sha256(data).hexdigest(),
                     started_evaluations=1, successful_evaluations=1)


def test_foreign_best_cannot_finish_and_reconciles_known_and_unknown(fixed):
    repo, _, _, low, _, dispatch = fixed
    workflow = freeze_fixed(fixed, low)
    dispatch.side_effect = lambda request, *, history_path, on_event, **kw: emit_record(
        request, history_path, on_event, change_best=True,
    )
    with pytest.raises(OutcomeIdentityError):
        workflow.run_main_trial()
    ledger, = repo.list_executions(workflow.job_id)
    assert ledger["execution_status"] == "unknown_outcome"
    assert (ledger["known_started"], ledger["charged_unknown"], ledger["reserved_active"]) == (1, 499, 0)
    assert "best" not in ledger["outcome"]
    report = repo.get_report(workflow.job_id)
    assert not report["complete"] and report["report"]["solution_origin"] is None
    assert repo.get_job(workflow.job_id)["job_status"] == "failed"
    assert repo.claim_job(str(uuid4()), job_id=workflow.job_id) is None
    assert dispatch.call_count == 1


@pytest.mark.parametrize("field", ["execution_id", "best", "absent"])
def test_corrupt_saved_result_is_neither_replayed_nor_exported(fixed, field):
    repo, _, _, low, _, dispatch = fixed
    workflow = freeze_fixed(fixed, low)
    dispatch.side_effect = lambda request, *, history_path, on_event, **kw: emit_record(request, history_path, on_event)
    workflow.run_main_trial()
    first, = repo.list_executions(workflow.job_id)
    corrupt = first["outcome"]
    if field == "best":
        corrupt["best"]["problem_math_hash"] = "0" * 64
    elif field == "absent":
        corrupt = None
    else:
        corrupt[field] = str(uuid4())
    with repo.transaction() as connection:
        connection.execute("UPDATE trial_attempts SET outcome=? WHERE attempt_id=?",
                           (json.dumps(corrupt) if corrupt is not None else None, first["execution_id"]))
    restarted = CatalogWorkflow(Repository(repo.data_dir), workflow.job_id, workflow.worker_id)
    with pytest.raises(OutcomeIdentityError):
        restarted._execute("main", 500, algorithm_id=DE, config_id=low.config_id)
    record, = repo.list_executions(workflow.job_id)
    assert record["outcome"] == corrupt  # Preserve the corrupted historical bytes for diagnosis.
    assert record["known_started"] == 1 and record["reserved_active"] == 0
    report = repo.get_report(workflow.job_id)["report"]
    assert report["job_status"] == "failed"
    assert report["trials"][0]["error_code"] == "NUMERIC_OUTCOME_IDENTITY_MISMATCH"
    assert report["solution_origin"] is None and not report["execution_history_artifacts"]
    assert dispatch.call_count == 1
