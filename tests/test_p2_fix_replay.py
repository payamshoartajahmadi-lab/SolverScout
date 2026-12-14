"""Portable negative replay evidence, with no numerical execution."""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from uuid import UUID

import pytest

from p_mc_optimizer.catalog.budget_policy import POLICY_DEFINITION, POLICY_HASH, make_numeric_execution
from p_mc_optimizer.catalog.configuration import Parameter, SolverConfiguration, digest
from p_mc_optimizer.domain.models import EvaluationRecord, NUMERIC_ATOL, NUMERIC_RTOL
from scripts import replay_p2_acceptance as replay


def _pilot(method, index, score):
    identity = f"{method}-{index}"
    request = {
        "phase": "pilot", "job_id": "job", "trial_id": identity, "attempt_id": identity,
        "problem_math_hash": "math", "replicate_index": index,
    }
    best = {
        "status": "successful", "job_id": "job", "trial_id": identity, "execution_id": identity,
        "problem_math_hash": "math", "score_for_minimization": score,
    }
    outcome = {
        "phase": "pilot", "job_id": "job", "execution_id": identity, "execution_status": "completed",
        "termination_reason": "evaluation_budget", "started_evaluations": 500, "successful_evaluations": 500,
        "failed_evaluations": 0, "rejected_proposals": 0, "error": None, "history_complete": True,
        "history_sha256": "a" * 64, "best": best,
    }
    return {"request": request, "outcome": outcome, "evaluation_quota": 500}


def _pilot_evidence():
    score_table = {"de": [0.125] * 3, "pso": [0.5] * 3, "abc": [2.0] * 3}
    pilots = {method: [_pilot(method, i, score) for i, score in enumerate(scores)]
              for method, scores in score_table.items()}
    metrics = [{"algorithm_id": method, "eligible": True, "trial_ids": [f"{method}-{i}" for i in range(3)],
                "median_score": scores[1], "normalized_iqr": 0.0, "reason": None}
               for method, scores in score_table.items()]
    return pilots, {"metrics": metrics, "scale": 2.0, "tie_break_order": ["median_score", "normalized_iqr", "algorithm_id"],
                    "selected_algorithm_id": "pso"}


def test_rank_uses_independent_winner_and_rejects_missing_best_metric():
    pilots, decision = _pilot_evidence()
    assert replay._rank_pilots("A", pilots, decision) == "de"
    decision["metrics"].pop(0)
    with pytest.raises(replay.ReplayError, match="metric coverage"):
        replay._rank_pilots("A", pilots, decision)


@pytest.mark.parametrize("damage,error", [
    ("duplicate_metric", "duplicate algorithm_id"),
    ("duplicate_trial", "distinct pilot trial IDs"),
    ("duplicate_replicate", "duplicate pilot replicates"),
    ("wrong_scale", "pilot scale"),
    ("wrong_trial_link", "trial links"),
])
def test_rank_requires_exact_pilot_and_metric_coverage(damage, error):
    pilots, decision = _pilot_evidence()
    if damage == "duplicate_metric":
        decision["metrics"].append(decision["metrics"][0].copy())
    elif damage == "duplicate_trial":
        pilots["abc"][0]["request"]["trial_id"] = "de-0"
    elif damage == "duplicate_replicate":
        pilots["abc"][1]["request"]["replicate_index"] = 0
    elif damage == "wrong_scale":
        decision["scale"] = 1.0
    else:
        decision["metrics"][0]["trial_ids"][0] = "abc-0"
    with pytest.raises(replay.ReplayError, match=error):
        replay._rank_pilots("A", pilots, decision)


def test_ineligible_method_still_needs_metric_and_two_eligible_methods():
    pilots, decision = _pilot_evidence()
    pilots["de"][0]["outcome"]["rejected_proposals"] = 1
    decision["metrics"][0].update(eligible=False, median_score=None, normalized_iqr=None, reason="INELIGIBLE_PILOT_RESULT")
    assert replay._rank_pilots("A", pilots, decision) == "pso"
    decision["metrics"].pop(0)
    with pytest.raises(replay.ReplayError, match="metric coverage"):
        replay._rank_pilots("A", pilots, decision)
    pilots, decision = _pilot_evidence()
    pilots["de"][0]["outcome"]["rejected_proposals"] = pilots["pso"][0]["outcome"]["rejected_proposals"] = 1
    with pytest.raises(replay.ReplayError, match="fewer than two"):
        replay._rank_pilots("A", pilots, decision)


def test_tied_medians_use_float64_linear_quantiles_then_method_id():
    pilots, decision = _pilot_evidence()
    # With values ranging from -1 to 1, the normalized IQR of these first two series is 0.5 and 1.0.
    abc, de, pso = [item for name in ("abc", "de", "pso") for item in [pilots[name]]]
    for row, score in zip(abc, [-1.0, 0.0, 0.0]):
        row["outcome"]["best"]["score_for_minimization"] = score
    for row, score in zip(de, [-1.0, 0.0, 1.0]):
        row["outcome"]["best"]["score_for_minimization"] = score
    for row, score in zip(pso, [-1.0, 0.0, 0.0]):
        row["outcome"]["best"]["score_for_minimization"] = score
    decision["scale"] = 1.0
    for metric, iqr in zip(decision["metrics"], [1.0, 0.5, 0.5]):
        metric.update(median_score=0.0, normalized_iqr=iqr)
    assert replay._rank_pilots("A", pilots, decision) == "abc"


def _uuid(number):
    return str(UUID(int=number, version=4))


def _main_evidence():
    method = replay.DE
    row = _pilot(method, 0, 0.125)
    math_contract = ("math", "contract")
    request, outcome = row["request"], row["outcome"]
    config = SolverConfiguration(
        implementation_id=method, library_version="3.0.3", adapter_version="2.0", mode="single",
        boundary_repair="clip", parameters=(Parameter(name="epoch", value=500), Parameter(name="pop_size", value=40)),
    )
    card = SimpleNamespace(implementation_id=method, config_id=config.config_id, seed_identity="de.original",
                           configuration=config)
    request.update(schema_version="2.0", phase="main", algorithm_id=method, implementation_id=method,
                   config_id=card.config_id, config_hash=card.config_id, catalog_hash="c" * 64,
                   configuration_snapshot=config.kwargs(), evaluation_contract_hash=math_contract[1],
                   problem_revision_id=_uuid(1), job_id=_uuid(2), attempt_id=_uuid(3), trial_id=_uuid(4),
                   evaluation_quota=500, seed_identity=card.seed_identity,
                   seed=replay.derive_seed(1405, math_contract[0], "main", card.seed_identity, 0),
                   idempotency_key="synthetic", evaluator_version="1.0", adapter_version=config.adapter_version,
                   library_version=config.library_version, boundary_repair=config.boundary_repair, mode="single",
                   deadline_seconds=20.0)
    row.update(job_id=request["job_id"], execution_id=request["attempt_id"], attempt_id=request["attempt_id"],
               trial_id=request["trial_id"], phase="main", execution_status="completed",
               known_started=500, unused=0, reserved_active=0, charged_unknown=0, history_artifact_id="history")
    outcome.update(phase="main", job_id=request["job_id"], execution_id=request["attempt_id"], history_artifact_id="history")
    published = deepcopy({**outcome, **request})
    dispatch = {"request": deepcopy(request), "history_sha256": outcome["history_sha256"], "known_started": 500}
    return row, card, dispatch, published, math_contract


def test_catalog_trial_checks_ledger_dispatch_outcome_and_rederives_seed():
    row, card, dispatch, published, math_contract = _main_evidence()
    request = row["request"]
    args = ("A", row, card, dispatch, published, math_contract, request["problem_revision_id"], request["catalog_hash"])
    assert replay._execution_count("A", row, "main", 500, request["job_id"]) == 500
    assert replay._catalog_trial(*args) == card.configuration.kwargs()
    row["known_started"], row["unused"] = 0, 500
    with pytest.raises(replay.ReplayError, match="ledger/outcome"):
        replay._execution_count("A", row, "main", 500, request["job_id"])

    row["known_started"], row["unused"] = 500, 0
    dispatch["known_started"] = 0
    with pytest.raises(replay.ReplayError, match="dispatch accounting"):
        replay._catalog_trial(*args)

    dispatch["known_started"] = 500
    for copy in (row["request"], dispatch["request"], published):
        copy["seed"] += 1
    with pytest.raises(replay.ReplayError, match="derived main seed"):
        replay._catalog_trial(*args)


@pytest.mark.parametrize("phase", ["pilot", "main"])
@pytest.mark.parametrize("damage,error", [
    ("effective_config", "dispatched .* effective configuration"),
    ("published_population", "published .* effective configuration"),
])
def test_catalog_trial_checks_archived_effective_parameters(phase, damage, error):
    row, card, dispatch, published, math_contract = _main_evidence()
    request = row["request"]
    fingerprint = {
        "schema_version": "1.0", "environment_id": "synthetic", "python_major_minor": "3.12",
        "platform_system": "Synthetic", "architecture": "synthetic", "numpy_version": "1.26.0",
        "mealpy_version": "3.0.3", "dtype": "float64", "rng": "PCG64", "mode": "single",
        "mealpy_source_manifest_sha256": "e" * 64, "numeric_source_manifest_sha256": "f" * 64,
    }
    qualification = {"config_id": card.config_id, "status": "qualified"}
    qualification_hash = digest(qualification)
    scope = {
        "policy_id": "budget_horizon.v1", "policy_definition": POLICY_DEFINITION, "policy_hash": POLICY_HASH,
        "numeric_runtime_fingerprint": fingerprint, "numeric_runtime_fingerprint_sha256": digest(fingerprint),
        "base_qualification_reports": {card.config_id: {"report": qualification, "report_hash": qualification_hash}},
    }
    authorization = {"kind": "base_catalog", "base_config_id": card.config_id, "catalog_hash": request["catalog_hash"],
                     "qualified_report": qualification, "qualified_report_hash": qualification_hash}
    envelope = make_numeric_execution(card.configuration, 500, authorization, snapshot=scope).model_dump(mode="json")
    seed = replay.derive_seed(1405, math_contract[0], phase, card.seed_identity, 0)
    updated = {"schema_version": "2.1", "numeric_execution": envelope, "phase": phase, "seed": seed}
    for fields in (request, dispatch["request"], published):
        fields.update(deepcopy(updated))
    row["phase"] = phase
    row["outcome"]["phase"] = phase
    published.update(parameters=card.configuration.kwargs(), effective_parameters=card.configuration.kwargs(),
                     policy_id=envelope["policy_id"], effective_config_hash=card.config_id, effective_epoch=500,
                     effective_pop_size=40, derivation_reason="not_allowlisted")
    args = ("B", row, card, dispatch, published, math_contract, request["problem_revision_id"], request["catalog_hash"], scope)
    assert replay._catalog_trial(*args) == {"epoch": 500, "pop_size": 40}
    if damage == "effective_config":
        replacement = card.configuration.model_copy(update={
            "parameters": (Parameter(name="epoch", value=500), Parameter(name="pop_size", value=30)),
        })
        for fields in (request, dispatch["request"], published):
            fields["numeric_execution"].update(effective_configuration=replacement.model_dump(mode="json"),
                                               effective_config_hash=replacement.config_id)
        published.update(effective_parameters=replacement.kwargs(), effective_config_hash=replacement.config_id,
                         effective_pop_size=30)
    else:
        published["effective_parameters"]["pop_size"] = 30
    with pytest.raises(replay.ReplayError, match=error):
        replay._catalog_trial(*args)


def _stage_observation(phase, *, sequence=1):
    row = {"phase": phase, "job_id": _uuid(20), "execution_id": _uuid(21), "trial_id": None,
           "stage_execution_id": _uuid(21), "attempt_id": None, "known_started": 2}
    event = EvaluationRecord(
        job_id=row["job_id"], execution_id=row["execution_id"], trial_id=None, attempt_id=None,
        stage_execution_id=row["stage_execution_id"], evaluation_id=_uuid(30 + sequence), sequence=sequence,
        phase=phase, evaluation_kind="objective", x=[0.25, 0.25], objective_raw=0.125, score_for_minimization=0.125,
        status="successful", evaluation_seconds=0.1, problem_math_hash="math", evaluator_version="1.0",
    )
    return row, event.model_dump(mode="json")


@pytest.mark.parametrize("phase", ["preflight", "profile"])
def test_non_solver_best_observation_cannot_hide_better_objective(phase):
    row, data = _stage_observation(phase)
    replay._catalog_observation("A", EvaluationRecord.model_validate(data), row, "math", "1.0")
    data.update(x=[0.0, 0.0], objective_raw=0.0)
    with pytest.raises(replay.ReplayError, match=f"{phase} minimization score differs from objective"):
        replay._catalog_observation("A", EvaluationRecord.model_validate(data), row, "math", "1.0")


@pytest.mark.parametrize("mutation,error", [
    ({"evaluation_kind": "library_setup"}, "verification observation must be an objective"),
    ({"score_for_minimization": -10.0}, "verification minimization score differs from objective"),
    ({"job_id": _uuid(99)}, "verification observation origin or status"),
    ({"stage_execution_id": _uuid(99)}, "منشأ"),
])
def test_verification_rejects_resealed_invalid_observation(mutation, error):
    stage, first = _stage_observation("verification")
    _, second = _stage_observation("verification", sequence=2)
    _, best = _stage_observation("preflight", sequence=3)
    verify = {
        "validation_status": "passed", "reference_evaluation_id": best["evaluation_id"], "reference_objective_raw": 0.125,
        "repeat_objective_raw": [0.125, 0.125], "absolute_differences": [0.0, 0.0, 0.0], "numeric_atol": NUMERIC_ATOL,
        "numeric_rtol": NUMERIC_RTOL,
    }
    report = {"verification": verify, "problem_math_hash": "math", "best_x": best["x"], "objective_raw": best["objective_raw"]}

    def replay_history(first_record):
        history = json.dumps(first_record) + "\n" + json.dumps(second) + "\n"
        stage["outcome"] = {"history_sha256": sha256(history.encode()).hexdigest(), "validation": verify, "best": None}
        return replay._catalog_verification("A", {"verification_history": history}, report, stage, best)

    assert replay_history(first) == "passed"
    with pytest.raises(ValueError, match=error):
        replay_history({**first, **mutation})


def _agent_records():
    body = {"schema": "agent.problem/1", "formulation": "synthetic"}
    problem = {"kind": "problem", "ref": "problem", "revision": 1, "problem": body, "sha256": replay.digest(body)}
    check = {"status": "verified_feasible", "values": {"x1": 1.0, "x2": -1.0}}
    payloads = {
        "run": {"candidate_refs": ["candidate"], "problem_ref": "problem", "problem_revision": 1, "invocation_id": "one"},
        "candidate": {"problem_ref": "problem", "invocation_id": "one", "values": check["values"]},
        "verification": {"candidate_refs": ["candidate"], "problem_ref": "problem", "target_ref": "run",
                         "verification_status": "verified_feasible", "preferred_index": 0, "candidates": [check]},
    }
    run, candidate, verification = [{"ref": key, "kind": key, "sha256": replay.digest(body), **body}
                                    for key, body in payloads.items()]
    selected = {"run": run, "candidate": candidate, "check": check, "verification_ref": verification["ref"]}
    facts = {"records": [problem, run, candidate, verification], "selected": selected, "problem": problem,
             "problem_ref": "problem", "workspace": {"active_problem_ref": "problem"}}
    final = {"answer_type": "computed_result", "problem_ref": "problem", "result_refs": ["run"],
             "verification_refs": ["verification"]}
    return facts, final


@pytest.mark.parametrize("damage,error", [
    ("membership", "candidate not verified"),
    ("other_model", "same formulation"),
    ("wrong_target", "candidate not verified"),
    ("dangling_verification", "does not exist"),
    ("wrong_final", "final answer references"),
    ("bad_checksum", "Agent candidate checksum"),
])
def test_agent_links_require_the_records_from_the_same_run(damage, error):
    facts, final = _agent_records()
    replay._agent_links(facts, final)
    selected = facts["selected"]
    if damage == "membership":
        selected["run"]["candidate_refs"] = []
    elif damage == "other_model":
        selected["candidate"]["problem_ref"] = "unrelated"
    elif damage == "wrong_target":
        facts["records"][-1]["target_ref"] = "other_run"
    elif damage == "dangling_verification":
        selected["verification_ref"] = "absent"
        final["verification_refs"] = ["absent"]
    elif damage == "wrong_final":
        final["result_refs"] = ["other_run"]
    else:
        selected["candidate"]["sha256"] = "a" * 64
    with pytest.raises(replay.ReplayError, match=error):
        replay._agent_links(facts, final)


def test_cli_rejects_invalid_archive_even_under_python_optimization(tmp_path):
    artifact = tmp_path / "corrupt.json"
    original = json.dumps({"schema_version": "unsupported", "failures": []}).encode()
    artifact.write_bytes(original)
    script = Path(replay.__file__).resolve()
    process = subprocess.run([sys.executable, "-O", str(script), str(artifact)], capture_output=True, text=True, check=False)
    assert process.returncode == 1
    assert "P2_REPLAY_INVALID: unsupported schema" in process.stderr
    assert not process.stdout
    assert artifact.read_bytes() == original
