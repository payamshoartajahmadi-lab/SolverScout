"""Portable negative replay evidence, with no numerical execution."""

from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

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


def _main_evidence():
    row = _pilot("de", 0, 0.125)
    math_contract = ("math", "contract")
    request, outcome = row["request"], row["outcome"]
    card = SimpleNamespace(implementation_id="de", config_id="config", seed_identity="de.original",
                           configuration=SimpleNamespace(kwargs=lambda: {"pop_size": 30}))
    request.update(phase="main", algorithm_id="de", implementation_id="de", config_id="config", config_hash="config",
                   catalog_hash="catalog", configuration_snapshot={"pop_size": 30}, evaluation_contract_hash=math_contract[1],
                   problem_revision_id="revision", evaluation_quota=500, seed_identity=card.seed_identity,
                   seed=replay.derive_seed(1405, math_contract[0], "main", card.seed_identity, 0))
    row.update(job_id="job", execution_id=request["attempt_id"], attempt_id=request["attempt_id"],
               trial_id=request["trial_id"], phase="main", execution_status="completed",
               known_started=500, unused=0, reserved_active=0, charged_unknown=0, history_artifact_id="history")
    outcome.update(phase="main", history_artifact_id="history")
    published = deepcopy({**outcome, **request})
    dispatch = {"request": deepcopy(request), "history_sha256": outcome["history_sha256"], "known_started": 500}
    return row, card, dispatch, published, math_contract


def test_catalog_trial_checks_ledger_dispatch_outcome_and_rederives_seed():
    row, card, dispatch, published, math_contract = _main_evidence()
    assert replay._execution_count("A", row, "main", 500, "job") == 500
    seed = replay._catalog_trial("A", row, card, dispatch, published, math_contract, "revision", "catalog")
    assert seed == row["request"]["seed"]
    row["known_started"], row["unused"] = 0, 500
    with pytest.raises(replay.ReplayError, match="ledger/outcome"):
        replay._execution_count("A", row, "main", 500, "job")

    row["known_started"], row["unused"] = 500, 0
    dispatch["known_started"] = 0
    with pytest.raises(replay.ReplayError, match="dispatch accounting"):
        replay._catalog_trial("A", row, card, dispatch, published, math_contract, "revision", "catalog")

    dispatch["known_started"] = 500
    for copy in (row["request"], dispatch["request"], published):
        copy["seed"] += 1
    with pytest.raises(replay.ReplayError, match="derived main seed"):
        replay._catalog_trial("A", row, card, dispatch, published, math_contract, "revision", "catalog")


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
