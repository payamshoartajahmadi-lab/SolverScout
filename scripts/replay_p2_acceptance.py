"""Reconstruct P2 numeric acceptance from its locally stored JSON evidence."""
import argparse
from hashlib import sha256
import json
import math
from pathlib import Path
from statistics import median

from p_mc_optimizer.domain.models import NUMERIC_ATOL, NUMERIC_RTOL


DE = "mealpy:evolutionary_based.DE:OriginalDE"


def _close(actual, expected):
    assert math.isfinite(actual) and math.isclose(actual, expected, abs_tol=NUMERIC_ATOL, rel_tol=NUMERIC_RTOL)


def _arithmetic(label, point, reported):
    assert len(point) == 2 and all(math.isfinite(x) and -1 <= x <= 1 for x in point)
    x1, x2 = point
    expected = x1 * x1 + x2 * x2 if label == "A" else x1 * x2
    _close(reported, expected)
    return expected, expected - (0 if label == "A" else -1)


def _recommendation(report, expected):
    profile, decision = report["configuration_profile"], report["configuration_decision"]
    assert profile["profile_ref"] == decision["profile_ref"]
    assert profile["sha256"] == decision["profile_sha256"]
    assert profile["sample_evaluations"] == 492 and profile["extraction_evaluations"] == 0
    recommendation, = [row for row in decision["recommendations"] if row["implementation_id"] == DE]
    assert recommendation["effective_config_id"] == expected == decision["mapping"][DE]
    assert recommendation["proposed_config_id"] == expected
    return profile["landscape_features"]


def _catalog_result(label, stored, expected, observations, advisor):
    report, ledger = stored["report"], stored["ledger"]
    features = _recommendation(report, expected)
    known = sum(row["known_started"] for row in ledger)
    known_budget = report["budget"]
    assert known == known_budget["known_started"] <= 5502
    assert known_budget["reserved_active"] == known_budget["charged_unknown"] == 0
    assert report["job_status"] == "completed" and report["solution_status"] == "valid_best_found"
    assert [row["known_started"] for row in ledger if row["phase"] == "preflight"] == [8]
    profile_row, = [row for row in ledger if row["phase"] == "profile"]
    source = report["configuration_profile"]["source"]
    assert profile_row["known_started"] == 492
    assert source["execution_id"] == profile_row["execution_id"]
    assert source["history_artifact_id"] == profile_row["history_artifact_id"]
    assert source["history_sha256"] == profile_row["outcome"]["history_sha256"]
    advisor_profile = advisor["configuration_profile"]
    assert advisor_profile["sample_count"] == 492
    assert advisor_profile["landscape_features"] == features
    mapping = {row["implementation_id"]: row["config_id"] for row in advisor["solver_cards"]}
    assert len(mapping) == 3 and mapping[DE] == expected
    pilots = {method: [] for method in mapping}
    for row in ledger:
        if row["phase"] in ("pilot", "main"):
            dispatch, = [record for record in observations if record["request"]["attempt_id"] == row["attempt_id"]]
            assert dispatch["request"] == row["request"]
            assert dispatch["history_sha256"] == row["outcome"]["history_sha256"]
        if row["phase"] == "pilot":
            method = row["request"]["implementation_id"]
            assert row["request"]["config_id"] == mapping[method]
            pilots[method].append(row)
    for rows in pilots.values():
        assert sorted(row["request"]["replicate_index"] for row in rows) == [0, 1, 2]
        assert all(row["evaluation_quota"] == 500 for row in rows)
    observed_populations = [row["request"]["configuration_snapshot"]["pop_size"] for row in pilots[DE]]
    assert observed_populations == ([30] if label == "A" else [40]) * 3

    scores = {
        method: sorted(row["outcome"]["best"]["score_for_minimization"] for row in rows)
        for method, rows in pilots.items()
        if all(row["execution_status"] == "completed" and row["known_started"] == 500
               and row["outcome"]["successful_evaluations"] == 500
               and row["outcome"]["termination_reason"] == "evaluation_budget"
               and row["outcome"]["history_complete"] and row["outcome"]["history_sha256"]
               and row["outcome"]["best"] and row["outcome"]["rejected_proposals"] == 0 for row in rows)
    }
    assert len(scores) >= 2
    scale = max(1.0, *(abs(score) for values in scores.values() for score in values))
    ranks = {}
    for method, values in scores.items():
        low, middle, high = (score / scale for score in values)
        ranks[method] = (median(values), (high + middle) / 2 - (low + middle) / 2)
    for metric in report["decision"]["metrics"]:
        method = metric["algorithm_id"]
        assert metric["eligible"] == (method in scores)
        if metric["eligible"]:
            mid, iqr = ranks[method]
            _close(metric["median_score"], mid)
            _close(metric["normalized_iqr"], iqr)
    # The independent summary checks ranking scores and the chosen main pair.
    # Compare the exact recorded IQR for floating-point ties after checking it above.
    winner = min((m for m in report["decision"]["metrics"] if m["eligible"]),
                 key=lambda m: (m["median_score"], m["normalized_iqr"], m["algorithm_id"]))["algorithm_id"]
    main, = [row for row in ledger if row["phase"] == "main"]
    assert main["request"]["implementation_id"] == winner == report["selected_algorithm_id"]
    assert main["request"]["config_id"] == mapping[winner] == report["selected_config_id"]
    best, origin = min(((row["outcome"]["best"], row) for row in ledger if row["phase"] != "verification"
                       and (row.get("outcome") or {}).get("best")), key=lambda pair: pair[0]["score_for_minimization"])
    assert best["evaluation_id"] == report["best_evaluation_id"]
    assert origin["execution_id"] == report["solution_origin"]["execution_id"]
    stage, = [row for row in ledger if row["phase"] == "verification"]
    history = stored["verification_history"].encode()
    assert sha256(history).hexdigest() == stage["outcome"]["history_sha256"]
    first, second = [json.loads(line) for line in history.splitlines()]
    verification = report["verification"]
    assert verification == stage["outcome"]["validation"] and verification["validation_status"] == "passed"
    assert verification["reference_evaluation_id"] == best["evaluation_id"]
    assert verification["reference_objective_raw"] == best["objective_raw"]
    assert len({best["evaluation_id"], first["evaluation_id"], second["evaluation_id"]}) == 3
    assert stage["known_started"] == 2
    for sequence, row in enumerate((first, second), 1):
        assert row["sequence"] == sequence and row["job_id"] == report["job_id"]
        assert row["execution_id"] == stage["execution_id"] and row["phase"] == "verification"
        assert row["x"] == best["x"] == report["best_x"]
        _arithmetic(label, row["x"], row["objective_raw"])
    assert verification["repeat_objective_raw"] == [row["objective_raw"] for row in (first, second)]
    objective, gap = _arithmetic(label, report["best_x"], report["objective_raw"])
    _close(first["objective_raw"], second["objective_raw"])
    return {"objective": objective, "gap": gap, "solution": report["best_x"], "known_started": known,
            "profile": {key: features[key] for key in ("interaction_strength", "quadratic_model_r2")},
            "de_pilot_populations": observed_populations,
            "pilot_seeds": [row["request"]["seed"] for row in pilots[DE]], "main_seed": main["request"]["seed"],
            "winner": winner, "main_config_id": mapping[winner], "solution_phase": origin["phase"],
            "verification": verification["validation_status"], "timing": report["timing"]}


def _agent_result(stored, expected, observations):
    report = stored["report"]
    facts, usage = report["facts"], report["usage"]
    features = _recommendation(facts, expected)
    selected = facts["selected"]
    run, candidate, check = (selected[key] for key in ("run", "candidate", "check"))
    assert run["config_id"] == expected and run["solver_id"] == DE
    assert run["profile_ref"] == facts["configuration_profile"]["profile_ref"]
    assert run["parameters"]["pop_size"] == 40 and run["seed"] == 1405
    dispatch, = [record for record in observations if record["request"]["trial_id"] == run["catalog_trial_id"]]
    assert dispatch["history_sha256"] == run["history_sha256"]
    assert dispatch["request"]["configuration_snapshot"] == run["parameters"]
    assert check["status"] == "verified_feasible" and selected["verification_ref"] in report["final"]["verification_refs"]
    assert run["ref"] in report["final"]["result_refs"]
    assert usage["known_profile_objective_evaluations"] == 500
    assert usage["known_solver_objective_evaluations"] == 500 and usage["known_verification_objective_evaluations"] == 1
    assert usage["known_objective_evaluations"] == 1001 and usage["unknown_compute_calls"] == 0
    assert usage["reserved_compute_seconds"] == usage["live_api_attempts"] == stored["preapproval_fe"] == 0
    point = [candidate["values"][name] for name in ("x1", "x2")]
    objective, gap = _arithmetic("B", point, check["objective_values"][0])
    return {"known_started": usage["known_objective_evaluations"], "objective": objective, "gap": gap,
            "solution": point, "winner": run["solver_id"], "main_config_id": run["config_id"],
            "main_seed": run["seed"], "verification": check["status"], "usage": usage,
            "profile": {key: features[key] for key in ("interaction_strength", "quadratic_model_r2")}}


def reconstruct(evidence):
    assert evidence["schema_version"] == "p2-acceptance/1" and not evidence["failures"]
    qualification = evidence["qualification"]
    configs = evidence["expected_configs"]
    assert qualification["status"] == "completed" and qualification["checks_completed"] == 24
    assert {row["config_id"] for row in qualification["reports"] if row["status"] == "qualified"} == set(configs.values())
    assert qualification["started_evaluations"] <= qualification["max_evaluations"] == 12000
    assert qualification["charged_unknown"] == qualification["reserved_active"] == 0
    assert len(evidence["advisor_contexts"]) == 2
    observations = evidence["dispatches"]
    cases = evidence["cases"]
    a = _catalog_result("A", cases["A"], configs["DE30"], observations, evidence["advisor_contexts"][0])
    b = _catalog_result("B", cases["B"], configs["DE40"], observations, evidence["advisor_contexts"][1])
    c = _agent_result(cases["C"], configs["DE40"], observations)
    total = qualification["started_evaluations"] + sum(case["known_started"] for case in (a, b, c))
    assert total <= evidence["budget_ceiling"] == 24005
    return {"qualification_fe": qualification["started_evaluations"], "total_fe": total, "A": a, "B": b, "C": c}


if __name__ == "__main__":
    args = argparse.ArgumentParser(description=__doc__)
    args.add_argument("evidence", type=Path)
    print(json.dumps(reconstruct(json.loads(args.parse_args().evidence.read_text())), ensure_ascii=False, indent=2))
