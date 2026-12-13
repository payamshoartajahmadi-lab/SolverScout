"""P2 Catalog decisions from deterministic, offline profile histories."""

import json
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import numpy as np
import pytest
from pydantic import ValidationError

from p_mc_optimizer.api.library_jobs import LibraryJobs
from p_mc_optimizer.api.research_v2 import ResearchJobs
from p_mc_optimizer.application.errors import ApiError
from p_mc_optimizer.application.jobs import ApplicationService
from p_mc_optimizer.catalog.store import CatalogStore
from p_mc_optimizer.domain.models import DomainError, EvaluationRecord
from p_mc_optimizer.llm.formulation import RoleOutputError
from p_mc_optimizer.llm.models import ProviderSnapshot
from p_mc_optimizer.llm.provider import prepare_provider_request
from p_mc_optimizer.llm.research_v2 import SCHEMAS
from p_mc_optimizer.persistence import Repository
from p_mc_optimizer.persistence.repository import json_text
from p_mc_optimizer.profiling.stages import profile_features, validation_result
from p_mc_optimizer.research.contracts import CreateJobV2, SourceSnapshot
from p_mc_optimizer.research.contracts_v21 import CreateJobV21, LibrarySourceUpdate, SyncLimits
from p_mc_optimizer.workflow import catalog_v2, graph
from p_mc_optimizer.workflow.catalog_v2 import CatalogWorkflow
from p_mc_optimizer.workflow.library_v21 import LibraryWorkflow
from test_p1_fix_workflow import plan, reserve
from test_p1_workflow import DE, card, catalog, fixed, frozen_input, report_of, submit
from test_v2_workflow import SOURCE


def _automatic(tmp_path, *, version="2.0", source="catalog", expression="x1*x2", enabled=True):
    low, high, pso, abc = card("de", 30), card("de", 40), card("pso", 30), card("abc", 30)
    defaults = {row.implementation_id: row.config_id for row in (low, pso, abc)}
    snapshot = catalog((low, high, pso, abc))
    repo = Repository(tmp_path)
    store = CatalogStore(repo.path)
    store.snapshot_with_defaults = lambda: (snapshot, defaults)
    store.list_implementations = lambda **kwargs: {"catalog_hash": snapshot.catalog_hash, "discovered_count": 3}
    llm = SimpleNamespace(profile_snapshot=lambda *args, **kwargs: None)
    request = frozen_input(snapshot, low)
    request["llm_profile"] = {"profile_id": str(uuid4()), "revision": 1}
    for key in ("fixed_implementation_id", "fixed_config_id"):
        del request["policy"][key]
    for variable in request["input"]["problem"]["variables"]:
        variable.update(lower=-1.0, upper=1.0)
    request["input"]["problem"]["objective"]["source"]["expression"] = expression
    request["policy"].update(max_objective_evaluations=5502, max_compute_seconds=120)
    if enabled:
        request["policy"]["configuration_policy"] = "ela_de_v1"
    if version == "2.0":
        request["policy"]["selection_policy"] = ("web_research_then_pilot" if source == "web" else "catalog_llm_then_pilot")
        gateway = ResearchJobs(repo, llm, None, store)
        contract, workflow = CreateJobV2, CatalogWorkflow
    else:
        request.update(schema_version="2.1", source_revision=1)
        request["policy"].update(policy_version="2.1", selection_policy="evidence_research_then_pilot")
        sources = SourceSnapshot.model_validate({"revision": 1, "sources": [SOURCE]})
        settings = SimpleNamespace(get_sources=lambda *_: sources)
        config = LibrarySourceUpdate.model_validate({
            "expected_revision": 0, "seed_urls": ["https://methods.example.test/manual/solvers"],
        }).to_config("methods", 1)
        library = SimpleNamespace(freeze_sources=lambda *args, **kwargs: (config,))
        if source == "direct":
            request["policy"].update(retrieval_mode="direct_refresh", sync_limits=SyncLimits().model_dump(mode="json"))
            request["source_config_refs"] = [{"source_id": "methods", "revision": 1}]
        gateway = LibraryJobs(repo, llm, settings, store, library, None, None, None)
        contract, workflow = CreateJobV21, LibraryWorkflow
    service = ApplicationService(repo, freeze_v2=gateway.freeze)
    key = str(uuid4())
    job = service.create_job(contract.model_validate(request), key)
    owner = str(uuid4())
    assert repo.claim_job(owner, job_id=job["job_id"])
    instance = workflow(repo, job["job_id"], owner)
    instance.freeze_problem()
    assert instance.prepare_candidates() is None
    return instance, (low, high, pso, abc), service, contract, request, key


def _record_fixtures(monkeypatch, expression, *, profile_seconds=0.25):
    calls = []

    def dispatch(request, *, history_path, on_event, **kwargs):
        calls.append(request.phase)
        count = request.evaluation_quota
        points = np.random.Generator(np.random.PCG64(request.seed)).uniform(-1, 1, (count, 2))
        records = []
        for index, (x, y) in enumerate(points.tolist(), 1):
            value = x * y if expression == "x1*x2" else x*x + y*y
            assert on_event({"kind": "started", "sequence": index})
            records.append(EvaluationRecord(
                job_id=request.job_id, execution_id=request.execution_id,
                trial_id=None, attempt_id=None, stage_execution_id=request.execution_id,
                evaluation_id=str(uuid4()), sequence=index, phase=request.phase, evaluation_kind="objective",
                x=[x, y], objective_raw=value, score_for_minimization=value, status="successful",
                evaluation_seconds=0.0, problem_math_hash=request.revision.problem_math_hash,
                evaluator_version="1.0",
            ))
        history = "".join(record.model_dump_json() + "\n" for record in records).encode()
        history_path.write_bytes(history)
        return report_of(request, history_complete=True, history_sha256=sha256(history).hexdigest(),
                         started_evaluations=count, successful_evaluations=count,
                         elapsed_compute_seconds=profile_seconds if request.phase == "profile" else 0.25,
                         best=min(records, key=lambda record: record.score_for_minimization),
                         profile_features=profile_features(request, records) if request.phase == "profile" else None)

    monkeypatch.setattr(graph, "run_execution", dispatch)
    return calls


def _measure(monkeypatch, workflow, expression="x1*x2"):
    calls = _record_fixtures(monkeypatch, expression)
    assert workflow.preflight() is None
    assert workflow.profile_problem() is None
    return calls


def _de_card(workflow):
    return next(row for row in workflow.workflow["solver_cards"] if row["implementation_id"] == DE)


def test_p2_t01_legacy_omitted_policy_idempotency_and_conflict(tmp_path):
    w, cards, service, contract, request, key = _automatic(tmp_path, enabled=False)
    assert "configuration_policy" not in w.job["policy"]
    assert "configuration_policy" not in w.repo.get_v2_snapshot(w.job_id)
    with w.repo.connect() as conn:
        old_digest = conn.execute("SELECT request_hash FROM idempotency_records WHERE resource_id=?", (w.job_id,)).fetchone()[0]
    old_payload = contract.model_validate(request).model_dump(mode="json")
    old_payload["policy"].pop("configuration_policy")
    assert old_digest == sha256(json_text(old_payload).encode()).hexdigest()
    request["policy"]["configuration_policy"] = "off"
    assert service.create_job(contract.model_validate(request), key)["job_id"] == w.job_id
    request["policy"]["configuration_policy"] = "ela_de_v1"
    with pytest.raises(ApiError) as error:
        service.create_job(contract.model_validate(request), key)
    assert error.value.error_code == "IDEMPOTENCY_CONFLICT"
    assert _de_card(w)["config_id"] == cards[0].config_id
    assert w.job["budget"]["known_started"] == 0


def test_p2_t01_fixed_configuration_rejects_conflict_before_dispatch(fixed):
    repo, client, snapshot, low, _, numeric = fixed
    payload = frozen_input(snapshot, low)
    payload["policy"]["configuration_policy"] = "ela_de_v1"
    error = submit(client, payload)
    assert error.status_code == 422
    assert "configuration_policy" in json.dumps(error.json()["field_errors"])
    assert not repo.list_jobs()
    numeric.assert_not_called()


@pytest.mark.parametrize("route,expression,population", [
    ("catalog", "x1**2+x2**2", 30), ("catalog", "x1*x2", 40), ("web", "x1*x2", 40),
    ("library", "x1*x2", 40), ("direct", "x1*x2", 40),
])
def test_p2_t08_catalog_routes_keep_the_effective_frozen_representative(tmp_path, monkeypatch, route, expression, population):
    w, cards, *_ = _automatic(tmp_path, source=route, expression=expression,
                              version="2.1" if route in {"library", "direct"} else "2.0")
    frozen = w.repo.get_v2_snapshot(w.job_id)
    if route == "direct":
        pipeline = w.pipeline()
        assert pipeline.index("refresh_library") < pipeline.index("preflight") < pipeline.index("profile_problem")

        def direct_source(operation):
            assert operation == "refresh"
            assert not w.repo.list_executions(w.job_id)
            return {"status": "completed", "documents": 3}, None

        monkeypatch.setattr(w, "internal_research", direct_source)
        assert w.refresh_library() is None
        assert w.workflow["source_sync"]["status"] == "completed"
    calls = _measure(monkeypatch, w, expression)
    expected = cards[population == 40]
    assert _de_card(w)["config_id"] == expected.config_id
    assert w.repo.get_v2_snapshot(w.job_id) == frozen
    assert frozen["catalog_advisor_selection"]["defaults"][DE] == cards[0].config_id
    if route == "web":
        w.keep("query_plan", {"queries": [{"text": "DE PSO ABC"}]})
        w.keep("research_outcome", {"evidence": []})
    w.filter_solvers()
    assert _de_card(w)["config_id"] == expected.config_id
    assert len({item["implementation_id"] for item in w.workflow["solver_cards"]}) == 3
    assert calls == ["preflight", "profile"]
    assert w.job["budget"]["known_started"] == 500


@pytest.mark.parametrize("version,source", [("2.0", "web"), ("2.1", "library")])
def test_p2_t09_provider_body_has_frozen_adaptive_evidence_and_rejects_bad_pairs(tmp_path, monkeypatch, version, source):
    w, (low, high, _, _), *_ = _automatic(tmp_path, source=source, version=version)
    _measure(monkeypatch, w)
    profile = ProviderSnapshot.model_validate({
        "preset": "custom_openai_compatible", "base_url": "https://provider.example.test/v1",
        "model": "offline-wire-fixture", "protocol": "chat_completions_v1", "response_mode": "json_schema",
        "token_limit_field": "max_completion_tokens", "max_output_tokens": 2048,
        "connection_test_max_output_tokens": 256, "request_timeout_seconds": 5,
        "profile_id": "offline-wire-profile", "revision": 1, "credential_ref": "unused-fixture-credential",
        "provider_snapshot_hash": "a" * 64,
    })
    evidence = []
    for index, row in enumerate(w.workflow["solver_cards"]):
        text = f"The fixture describes {row['implementation_id'].rsplit(':', 1)[-1]}."
        passage = {"schema_version": version, "evidence_id": f"p{index}", "document_id": f"d{index}",
                   "text": text, "start": 0, "end": len(text)}
        if version == "2.1":
            passage.update(version_id=f"v{index}", observation_id=f"o{index}", source_id="methods",
                           url="https://methods.example.test/manual/solvers", selection_method="local_search")
        evidence.append(passage)
    w.keep("research_outcome", {"status": "completed", "evidence": evidence, "snapshot_id": "test-snapshot"})
    requests = []

    def fixture(role, context, *, validate, schema_id):
        assert role == "advisor"
        context_model = SCHEMAS[schema_id][1].model_validate(context)
        body = json.loads(prepare_provider_request(profile, schema_id, context_model).body_bytes)
        actual = json.loads(body["messages"][1]["content"])
        requests.append(actual)
        assert "in-sample approximation" in body["messages"][0]["content"]
        report_profile = actual["configuration_profile"]
        assert report_profile["sample_count"] == 492
        assert report_profile["landscape_features"]["interaction_strength"] == pytest.approx(1.0)
        if version == "2.1":
            assert actual["require_evidence"] and actual["library_snapshot_id"] == "test-snapshot"
        else:
            assert actual["require_web"]
        assert actual["evidence"][0]["evidence_id"] == "p0"
        items = []
        for row, passage in zip(actual["solver_cards"], actual["evidence"]):
            implementation = row["implementation_id"]
            items.append({"implementation_id": implementation, "card_ref": implementation,
                          "config_id": row["config_id"], "rationale_fa": "شاهد کنترل‌شده",
                          "evidence_refs": [passage["evidence_id"]], "evidence_scope": "method_level"})
        payload = {"schema_version": version, "status": "ready", "reason_codes": [],
                   "research_findings": [], "uncertainty_notes": None, "candidates": items}
        de = next(item for item in items if item["implementation_id"] == DE)
        assert de["config_id"] == high.config_id
        valid = validate(payload)
        for key, wrong in (("config_id", low.config_id), ("card_ref", low.config_id),
                           ("evidence_refs", ["missing-evidence"])):
            previous = de[key]
            de[key] = wrong
            with pytest.raises((DomainError, RoleOutputError, ValueError)):
                validate(payload)
            de[key] = previous
        return valid, None

    monkeypatch.setattr(w, "_invoke", fixture)
    assert w.propose_candidates() is None
    w.validate_plan()
    assert len(requests) == 1
    assert next(item["config_id"] for item in w.workflow["candidate_plan"]["candidates"]
                if item["algorithm_id"] == DE) == high.config_id


@pytest.mark.parametrize("outcome", ["ok", "timeout", "cancelled"])
def test_p2_t05_configuration_elapsed_is_only_charged_once(tmp_path, monkeypatch, outcome):
    w, *_ = _automatic(tmp_path)
    calls = _record_fixtures(monkeypatch, "x1*x2")
    assert w.preflight() is None
    clock = [0.0]
    monkeypatch.setattr(catalog_v2, "monotonic", lambda: clock[0])
    real = w._analyse_configuration

    def timed():
        result = real()
        clock[0] += 120 if outcome == "timeout" else 8
        if outcome == "cancelled":
            w.repo.update_job(w.job_id, cancel_requested=True, worker_id=w.worker_id)
        return result

    monkeypatch.setattr(w, "_analyse_configuration", timed)
    result = w.profile_problem()
    if outcome == "ok":
        assert result is None
        elapsed_before = w._time_left("pilot")
        assert elapsed_before == 120 - 10 - 0.5 - 8
        assert w._time_left("verification") == 10
        assert w.profile_problem() is None
        assert elapsed_before == w._time_left("pilot")
    else:
        assert result == {"route": "report"}
        assert w.workflow["configuration_analysis"]["reason"] == ("time_budget" if outcome == "timeout" else "cancelled")
        assert "decision" not in w.workflow["configuration_analysis"]
        assert w.workflow["configuration_analysis"]["elapsed_seconds"] == clock[0]
    assert calls == ["preflight", "profile"]
    assert w.job["budget"]["known_started"] == 500


def test_p2_t05_configuration_never_starts_after_reserved_deadline(tmp_path, monkeypatch):
    w, *_ = _automatic(tmp_path)
    calls = _record_fixtures(monkeypatch, "x1*x2", profile_seconds=110.0)
    assert w.preflight() is None
    assert w.profile_problem() == {"route": "report"}
    assert "configuration_analysis" not in w.workflow
    assert w.workflow["stop"]["reason"] == "time_budget"
    assert w._time_left("verification") == 9.75
    assert calls == ["preflight", "profile"]


@pytest.mark.parametrize("case", ["initial_default", "mapping", "profile_ref", "version", "missing", "valid"])
def test_p2_t10_catalog_repository_rejects_tampering_before_new_reservations(tmp_path, monkeypatch, case):
    w, (low, high, pso, abc), *_ = _automatic(tmp_path)
    _measure(monkeypatch, w)
    w.keep("solver_cards", [row.model_dump(mode="json") for row in (high, pso, abc)])
    plan(w, (high, pso, abc))
    if case == "initial_default":
        w.keep("solver_cards", [row.model_dump(mode="json") for row in (low, pso, abc)])
        plan(w, (low, pso, abc))
    elif case in {"mapping", "profile_ref", "version"}:
        analysis = w.workflow["configuration_analysis"]
        decision = analysis["decision"]
        if case == "mapping":
            decision["mapping"][DE] = low.config_id
        elif case == "profile_ref":
            decision["profile_ref"] = str(uuid4())
        else:
            decision["schema_version"] = "configuration_decision.v2"
        w.keep("configuration_analysis", analysis)
    elif case == "missing":
        with w.repo.transaction() as connection:
            work = w.workflow
            del work["configuration_analysis"]
            connection.execute("UPDATE jobs SET workflow=? WHERE job_id=?", (json_text(work), w.job_id))
    if case == "valid":
        first = reserve(w, high, "pilot")
        restarted = CatalogWorkflow(Repository(w.repo.data_dir), w.job_id, w.worker_id)
        monkeypatch.setattr(CatalogStore, "snapshot_with_defaults",
                            lambda *_: pytest.fail("Replay must use the job snapshot, not the current Catalog"))
        replay = reserve(restarted, high, "pilot")
        assert replay["execution_id"] == first["execution_id"] and not replay["created"]
        assert restarted.job["budget"]["allocated"] == 1000
    else:
        with pytest.raises(DomainError):
            reserve(w, low if case == "initial_default" else high, "pilot")
        assert w.job["budget"]["allocated"] == 500
        assert w.job["budget"]["reserved_active"] == 0


@pytest.mark.parametrize("configuration_winner,solution_origin", [
    ("de", "profile"), ("abc", "pilot"), ("tie", "profile"),
])
def test_p2_t11_rank_select_and_report_the_actual_winner(tmp_path, monkeypatch, configuration_winner, solution_origin):
    w, (_, high, pso, abc), *_ = _automatic(tmp_path)
    _measure(monkeypatch, w)
    plan(w, (high, pso, abc))
    expected = abc if configuration_winner == "abc" else high
    dispatched = []

    def numeric(request, *, history_path, on_event, **kwargs):
        trial = request.trial
        dispatched.append((request.phase, trial.config_id if trial else None))
        if request.phase == "verification":
            x, y = request.verification_reference.x
        elif request.phase == "main":
            x, y = 0.0, 0.0
        elif configuration_winner == "abc" and trial.implementation_id == abc.implementation_id:
            x, y = -1.0, 1.0
        else:
            winner_or_tie = configuration_winner == "tie" or trial.implementation_id == expected.implementation_id
            x, y = (-0.5 if winner_or_tie else -0.25), 1.0
        count = request.evaluation_quota
        assert w.repo.record_started(request.execution_id, count=count, worker_id=w.worker_id)
        records = [EvaluationRecord(
            job_id=request.job_id, execution_id=request.execution_id,
            trial_id=trial.trial_id if trial else None, attempt_id=trial.attempt_id if trial else None,
            stage_execution_id=None if trial else request.execution_id, evaluation_id=str(uuid4()),
            sequence=index, phase=request.phase, evaluation_kind="objective", x=[x, y],
            objective_raw=x*y, score_for_minimization=x*y, status="successful", evaluation_seconds=0.0,
            problem_math_hash=request.revision.problem_math_hash, evaluator_version="1.0",
        ) for index in range(1, count + 1)]
        history = "".join(record.model_dump_json() + "\n" for record in records).encode()
        history_path.write_bytes(history)
        return report_of(request, termination_reason="evaluation_budget", history_complete=True,
                         history_sha256=sha256(history).hexdigest(),
                         started_evaluations=count, successful_evaluations=count, best=records[0] if trial else None,
                         validation=validation_result(request, records, "completed") if not trial else None)

    monkeypatch.setattr(graph, "run_execution", numeric)
    assert w.run_pilots() is None
    w.select_solver()
    assert w.repo.get_decision(w.job_id)["selected_config_id"] == expected.config_id
    assert w.run_main_trial() is None
    assert w.verify_solution() is None
    w.build_report_data()
    assert w.report["configuration_decision"]["mapping"][DE] == high.config_id
    assert w.report["selected_config_id"] == expected.config_id
    assert w.report["solution_origin"]["phase"] == solution_origin
    assert w.report["verification"]["validation_status"] == "passed"
    assert dispatched.count(("pilot", high.config_id)) == 3
    assert dispatched.count(("main", expected.config_id)) == 1
    assert w.report["budget"]["known_started"] == 5502
