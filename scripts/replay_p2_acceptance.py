"""Reconstruct P2 numeric acceptance from locally stored JSON evidence."""

import argparse
from hashlib import sha256
import json
import math
from pathlib import Path
from statistics import median
import sys

import numpy as np

from p_mc_optimizer.agent.problems.mealpy_solver import compatible_problem_input
from p_mc_optimizer.agent.problems.models import AgentProblem
from p_mc_optimizer.catalog.adapter import seed_identity
from p_mc_optimizer.catalog.budget_models import BaseCatalogAuthorization
from p_mc_optimizer.catalog.budget_policy import make_numeric_execution
from p_mc_optimizer.catalog.configuration import canonical_json, digest
from p_mc_optimizer.catalog.models import SolverCardV2, cards_hash
from p_mc_optimizer.domain.models import (
    EVALUATOR_VERSION, NUMERIC_ATOL, NUMERIC_RTOL, EvaluationRecord, ProblemInput, parse_catalog_trial, strict_json_loads,
)
from p_mc_optimizer.problems.registry import problem_hashes
from p_mc_optimizer.profiling.configuration import ConfigurationDecision, ConfigurationProfile
from p_mc_optimizer.selection.policies import derive_seed


DE = "mealpy:evolutionary_based.DE:OriginalDE"
PSO = "mealpy:swarm_based.PSO:OriginalPSO"
ABC = "mealpy:swarm_based.ABC:OriginalABC"
METHODS = {"DE30": DE, "DE40": DE, "PSO": PSO, "ABC": ABC}
EXPRESSIONS = {"A": "x1**2+x2**2", "B": "x1*x2", "C": "x1*x2"}
STAGES = {"preflight": 8, "profile": 492, "verification": 2}
MASTER_SEED = 1405
PILOT_FE = 500
CATALOG_FE = 5502
QUALIFICATION_FE = 12000
TOTAL_FE = 24005
THRESHOLDS = {"interaction_strength": 0.30, "quadratic_model_r2": 0.95}


class ReplayError(ValueError):
    """Stored evidence is missing, malformed, or internally inconsistent."""


def _require(condition, label):
    if not condition:
        raise ReplayError(label)


def _index(rows, key, label):
    indexed = {}
    for row in rows:
        identity = row[key]
        _require(identity not in indexed, f"{label}: duplicate {key} {identity}")
        indexed[identity] = row
    return indexed


def _is_hash(value):
    return isinstance(value, str) and len(value) == 64 and all(char in "0123456789abcdef" for char in value)


def _count(value):
    return type(value) is int and value >= 0


def _close(actual, expected, label):
    _require(type(actual) in (float, int) and math.isfinite(actual)
             and math.isclose(actual, expected, abs_tol=NUMERIC_ATOL, rel_tol=NUMERIC_RTOL), label)


def _arithmetic(label, point, reported):
    _require(len(point) == 2 and all(type(x) in (float, int) and math.isfinite(x) and -1 <= x <= 1 for x in point),
             f"{label}: invalid point")
    x1, x2 = point
    expected = x1 * x1 + x2 * x2 if label == "A" else x1 * x2
    _close(reported, expected, f"{label}: objective does not match the stored point")
    return expected, expected - (0 if label == "A" else -1)


def _math_contract(label, problem):
    spec = problem.model_dump(mode="json")
    _require(
        [(v["name"], v["type"], v["lower"], v["upper"]) for v in spec["variables"]]
        == [("x1", "real", -1, 1), ("x2", "real", -1, 1)]
        and spec["objective"]["sense"] == "minimize"
        and spec["objective"]["source"] == {"kind": "expression", "expression": EXPRESSIONS[label]}
        and spec["deterministic"] and not spec["parameters"] and not spec["constraints"],
        f"{label}: acceptance formulation changed",
    )
    return problem_hashes(problem)


def _qualification(batch, configs):
    reports = _index(batch["reports"], "config_id", "qualification")
    config_ids = set(configs.values())
    _require(set(reports) == config_ids == set(batch["config_ids"]) and len(batch["config_ids"]) == 4,
             "qualification: expected four distinct base configurations")
    check_names = {"sphere_2d", "sphere_2d_replay", "rosenbrock_2d", "shifted_10d", "shifted_30d",
                   "controlled_failure"}
    total = checks_completed = 0
    for report in reports.values():
        _require(report["status"] == "qualified" and report["pilot_500_compatible"] is True,
                 "qualification: unqualified configuration")
        checks = _index(report["checks"], "check", "qualification checks")
        _require(set(checks) == check_names, "qualification: check coverage differs")
        for name, check in checks.items():
            controlled_failure = name == "controlled_failure"
            expected_fe = 1 if controlled_failure else PILOT_FE
            expected_outcome = "OBJECTIVE_EVALUATION_FAILED" if controlled_failure else "evaluation_budget"
            _require(_count(check["started_evaluations"]) and check["started_evaluations"] == expected_fe
                     and _count(check["charged_unknown"]) and check["charged_unknown"] == 0
                     and check["status"] == "passed" and check["outcome"] == expected_outcome
                     and _is_hash(check["history_sha256"]), f"qualification: inconsistent {name} evidence")
            total += check["started_evaluations"]
            checks_completed += 1
    _require(batch["scope"] == "base" and batch["status"] == "completed" and not batch["cancel_requested"]
             and batch["checks_completed"] == checks_completed == 24
             and batch["started_evaluations"] == total
             and batch["max_evaluations"] == batch["reserved_evaluations"] == QUALIFICATION_FE
             and batch["charged_unknown"] == batch["reserved_active"] == 0
             and batch["unused"] + total == QUALIFICATION_FE,
             "qualification: aggregate accounting differs from the individual checks")
    return reports, total


def _catalog(configs, cases, qualifications):
    _require(set(configs) == set(METHODS) and len(set(configs.values())) == 4, "catalog: invalid expected configurations")
    cards = {}
    for label in ("A", "B"):
        report = cases[label]["report"]
        per_case = _index(report["solver_cards"], "implementation_id", f"{label} report cards")
        expected = {DE: configs["DE30" if label == "A" else "DE40"], PSO: configs["PSO"], ABC: configs["ABC"]}
        _require({method: card["config_id"] for method, card in per_case.items()} == expected,
                 f"{label}: report cards differ from the qualified candidate pairs")
        if report.get("numeric_execution") is not None:
            archived_reports = report["numeric_execution"]["base_qualification_reports"]
            _require(archived_reports == {key: {"report": value, "report_hash": digest(value)}
                                         for key, value in qualifications.items()},
                     f"{label}: qualification archive differs from the qualification batch")
        for card in per_case.values():
            config_id = card["config_id"]
            typed = SolverCardV2.model_validate_json(canonical_json(card))
            _require(typed.configuration.config_id == config_id and card["qualified_report"] == qualifications[config_id]
                     and card["pilot_500_compatible"] is True and card["seed_identity"] == seed_identity(typed.implementation_id)
                     and card["min_dimension"] <= 2 <= card["max_dimension"],
                     f"{label}: inconsistent canonical card or qualification")
            _require(config_id not in cards or cards[config_id] == typed, f"{label}: copies of the same card differ")
            cards[config_id] = typed
    defaults = {METHODS[label]: configs[label] for label in ("DE30", "PSO", "ABC")}
    de30 = cards[configs["DE30"]].configuration
    de40 = cards[configs["DE40"]].configuration
    _require(de30.kwargs()["pop_size"] == 30 and de40.kwargs() == {**de30.kwargs(), "pop_size": 40}
             and de30.model_dump(exclude={"parameters"}) == de40.model_dump(exclude={"parameters"}),
             "catalog: DE40 must change only DE30's population")
    ordered = tuple(sorted(cards.values(), key=lambda row: (row.implementation_id, row.config_id)))
    return defaults, cards, cards_hash(ordered)


def _recommendation(label, report, configs, defaults, cards, catalog_hash, math_contract):
    profile, decision = report["configuration_profile"], report["configuration_decision"]
    ConfigurationProfile.model_validate_json(canonical_json(profile))
    ConfigurationDecision.model_validate_json(canonical_json(decision))
    route, available = ("agent", 501) if label == "C" else ("catalog", PILOT_FE)
    _require(profile["profile_ref"] == decision["profile_ref"] and profile["sha256"] == decision["profile_sha256"]
             and (profile["problem_math_hash"], profile["evaluation_contract_hash"]) == math_contract
             and profile["objective_sense"] == "minimize"
             and decision["route"] == route and decision["catalog_hash"] == catalog_hash
             and decision["available_fe"] == available and decision["thresholds"] == THRESHOLDS,
             f"{label}: profile and decision reference or policy mismatch")
    features = profile["landscape_features"]
    fit, interaction = features["quadratic_model_r2"], features["interaction_strength"]
    _require(features["valid"] is True and features["dimension"] == 2 and fit is not None and interaction is not None
             and 0 <= interaction <= 1 and fit <= 1
             and all(features["feature_status"].get(key) == "available" for key in ("objective_distribution", "quadratic_model")),
             f"{label}: invalid landscape evidence for the frozen fixture")
    adapt = interaction >= THRESHOLDS["interaction_strength"] and fit >= THRESHOLDS["quadratic_model_r2"]
    expected = {**defaults, DE: configs["DE40" if adapt else "DE30"]}
    _require(adapt == (label != "A") and decision["mapping"] == expected,
             f"{label}: recommendation contradicts the qualified configurations and archived landscape")
    rows = _index(decision["recommendations"], "implementation_id", f"{label} configuration recommendations")
    if route == "catalog":
        _require(set(rows) == set(expected), f"{label}: unexpected Catalog recommendation rows")
    _require(set(expected) <= set(rows), f"{label}: missing configuration recommendation rows")
    for method, row in rows.items():
        if method not in expected:
            _require(row["status"] == "excluded"
                     and all(row[key] is None for key in ("effective_config_id", "proposed_config_id",
                                                        "effective_population", "proposed_population",
                                                        "changed_parameter", "qualification_scope",
                                                        "qualification_environment", "qualification_report_sha256")),
                     f"{label}: nonqualified Agent configuration was recommended")
            continue
        card = cards[expected[method]]
        population = card.configuration.kwargs()["pop_size"]
        reason = "default_unchanged"
        if method == DE:
            reason = "interaction_and_fit_met" if adapt else "threshold_not_met"
        changed = method == DE and adapt
        _require(row["default_config_id"] == defaults[method]
                 and row["proposed_config_id"] == row["effective_config_id"] == expected[method]
                 and row["proposed_population"] == row["effective_population"] == population
                 and row["status"] == ("adapted" if changed else "retained")
                 and row["changed_parameter"] == ("pop_size" if changed else None) and row["reason"] == reason
                 and row["qualification_scope"] == "base"
                 and row["qualification_environment"] == card.qualified_report.environment
                 and row["qualification_report_sha256"] == digest(card.qualified_report.model_dump(mode="json")),
                 f"{label}: inconsistent recommendation for {method}")
    scientific = {name: decision[name] for name in (
        "schema_version", "rule_version", "route", "thresholds", "mapping", "available_fe",
    )}
    scientific["profile_scientific_sha256"] = profile["scientific_sha256"]
    scientific["recommendations"] = [{key: value for key, value in row.items() if key != "qualification_report_sha256"}
                                     for row in decision["recommendations"]]
    _require(decision["scientific_sha256"] == digest(scientific), f"{label}: decision scientific checksum differs")
    return expected, features


def _eligible(row):
    trial, outcome = row["request"], row["outcome"]
    best = outcome["best"]
    return (
        trial["phase"] == outcome["phase"] == "pilot"
        and trial["attempt_id"] == outcome["execution_id"] and trial["job_id"] == outcome["job_id"]
        and row["evaluation_quota"] == PILOT_FE and outcome["execution_status"] == "completed"
        and outcome["termination_reason"] == "evaluation_budget"
        and outcome["started_evaluations"] == outcome["successful_evaluations"] == PILOT_FE
        and outcome["failed_evaluations"] == outcome["rejected_proposals"] == 0
        and outcome["error"] is None and outcome["history_complete"] and _is_hash(outcome["history_sha256"])
        and best is not None and best["status"] == "successful"
        and (best["job_id"], best["trial_id"], best["execution_id"], best["problem_math_hash"])
        == (trial["job_id"], trial["trial_id"], trial["attempt_id"], trial["problem_math_hash"])
    )


def _rank_pilots(label, pilots, decision):
    for method, rows in pilots.items():
        _require([row["request"]["replicate_index"] for row in rows] == [0, 1, 2],
                 f"{label}: incomplete or duplicate pilot replicates for {method}")
    trial_ids = [row["request"]["trial_id"] for rows in pilots.values() for row in rows]
    _require(len(trial_ids) == len(set(trial_ids)) == 9, f"{label}: expected nine distinct pilot trial IDs")
    metrics = _index(decision["metrics"], "algorithm_id", f"{label} pilot metrics")
    _require(set(metrics) == set(pilots), f"{label}: pilot metric coverage differs from the candidate universe")
    scores = {
        method: [row["outcome"]["best"]["score_for_minimization"] for row in rows]
        for method, rows in pilots.items() if all(_eligible(row) for row in rows)
    }
    _require(len(scores) >= 2, f"{label}: fewer than two eligible pilot methods")
    scale = max(1.0, *(abs(score) for values in scores.values() for score in values))
    _require(decision["scale"] == scale and decision["tie_break_order"] == ["median_score", "normalized_iqr", "algorithm_id"],
             f"{label}: pilot scale or tie-break order mismatch")
    ranks = {}
    for method, rows in pilots.items():
        metric = metrics[method]
        _require(metric["eligible"] is (method in scores)
                 and metric["trial_ids"] == [row["request"]["trial_id"] for row in rows],
                 f"{label}: pilot eligibility or trial links differ for {method}")
        if method not in scores:
            _require((metric["median_score"], metric["normalized_iqr"], metric["reason"])
                     == (None, None, "INELIGIBLE_PILOT_RESULT"), f"{label}: invalid ineligible metric for {method}")
            continue
        low, high = np.quantile(np.asarray(scores[method], dtype=np.float64) / scale, [0.25, 0.75], method="linear")
        ranks[method] = (median(scores[method]), float(high - low), method)
        mid, iqr, _ = ranks[method]
        _require(metric["median_score"] == mid and metric["normalized_iqr"] == iqr and metric["reason"] is None,
                 f"{label}: independently reconstructed pilot score differs for {method}")
    return min(ranks.values())[2]


def _execution_count(label, row, phase, quota, job_id):
    outcome = row["outcome"]
    started, successful, failed = (outcome[k] for k in ("started_evaluations", "successful_evaluations", "failed_evaluations"))
    _require(all(_count(i) for i in (started, successful, failed, row["known_started"], row["unused"],
                                     row["reserved_active"], row["charged_unknown"], row["evaluation_quota"]))
             and row["job_id"] == outcome["job_id"] == job_id and row["phase"] == outcome["phase"] == phase
             and row["execution_id"] == outcome["execution_id"] and row["execution_status"] == outcome["execution_status"]
             and row["history_artifact_id"] == outcome["history_artifact_id"]
             and row["evaluation_quota"] == quota and row["known_started"] == started == successful + failed
             and row["charged_unknown"] == row["reserved_active"] == 0 and started + row["unused"] == quota,
             f"{label}: {phase} execution ledger/outcome accounting mismatch")
    if phase != "pilot":
        _require(row["execution_status"] == "completed" and started == successful == quota and outcome["history_complete"]
                 and _is_hash(outcome["history_sha256"]), f"{label}: incomplete {phase} execution evidence")
    return started


def _catalog_numeric_scope(label, report):
    snapshot = report.get("numeric_execution")
    policy_version = report["policy"]["policy_version"]
    policy_fields = {"policy_id", "policy_definition", "policy_hash", "numeric_runtime_fingerprint",
                     "numeric_runtime_fingerprint_sha256"}
    _require(policy_version in {"2.0", "2.1"} and report.get("schema_version", policy_version) == policy_version,
             f"{label}: unsupported or inconsistent Catalog policy version")
    if snapshot is None or snapshot.keys() == {"base_qualification_reports"}:
        _require(policy_version == "2.0", f"{label}: Catalog 2.1 requires the saved numeric policy snapshot")
        return None
    _require(policy_fields <= snapshot.keys() and snapshot["policy_id"] == "budget_horizon.v1",
             f"{label}: incomplete or unsupported saved numeric policy snapshot")
    return snapshot


def _catalog_effective_parameters(label, trial, card, published, numeric_scope):
    phase = trial.phase
    config = card.configuration
    parameters = config.kwargs()
    published_effective = {"effective_parameters": parameters, "effective_config_hash": config.config_id,
                           "parameters": parameters}
    numeric_fields = ("numeric_execution", "policy_id", "effective_epoch", "effective_pop_size", "derivation_reason")
    if numeric_scope is None:
        _require(trial.schema_version == "2.0" and not any(key in published for key in numeric_fields),
                 f"{label}: {phase} request or report uses a numeric policy without an archived snapshot")
        _require(all(canonical_json(published[key]) == canonical_json(value)
                     for key, value in published_effective.items() if key in published),
                 f"{label}: published {phase} effective configuration differs from its legacy base configuration")
        return parameters

    _require(trial.schema_version == "2.1", f"{label}: {phase} request does not use the saved numeric policy")
    qualification = numeric_scope["base_qualification_reports"][config.config_id]
    authorization = BaseCatalogAuthorization(
        kind="base_catalog", base_config_id=config.config_id, catalog_hash=trial.catalog_hash,
        qualified_report=qualification["report"], qualified_report_hash=qualification["report_hash"],
    )
    expected = make_numeric_execution(config, trial.evaluation_quota, authorization, snapshot=numeric_scope)
    _require(trial.numeric_execution == expected, f"{label}: dispatched {phase} effective configuration or policy mismatch")
    parameters = expected.effective_configuration.kwargs()
    published_effective.update(
        numeric_execution=expected.model_dump(mode="json"), policy_id=expected.policy_id,
        effective_parameters=parameters, effective_config_hash=expected.effective_config_hash,
        effective_epoch=parameters.get("epoch"), effective_pop_size=parameters.get("pop_size"),
        derivation_reason=expected.reason,
    )
    _require(all(key in published and canonical_json(published[key]) == canonical_json(value)
                 for key, value in published_effective.items()),
             f"{label}: published {phase} effective configuration differs from its dispatched configuration")
    return parameters


def _catalog_trial(label, row, card, dispatch, published, math_contract, revision, catalog_hash, numeric_scope=None):
    req, outcome = row["request"], row["outcome"]
    method, config_id = card.implementation_id, card.config_id
    typed = parse_catalog_trial(req)
    configuration = card.configuration
    _require(canonical_json(req) == canonical_json(dispatch["request"]) and req["trial_id"] == row["trial_id"]
             and req["attempt_id"] == row["attempt_id"] == row["execution_id"]
             and req["job_id"] == row["job_id"] and req["phase"] == row["phase"]
             and req["algorithm_id"] == req["implementation_id"] == method
             and req["config_id"] == req["config_hash"] == config_id
             and req["catalog_hash"] == catalog_hash and req["problem_revision_id"] == revision
             and (req["problem_math_hash"], req["evaluation_contract_hash"]) == math_contract
             and req["evaluation_quota"] == row["evaluation_quota"]
             and req["seed_identity"] == card.seed_identity
             and canonical_json(req["configuration_snapshot"]) == canonical_json(configuration.kwargs())
             and (typed.library_version, typed.adapter_version, typed.mode, typed.boundary_repair)
             == (configuration.library_version, configuration.adapter_version, configuration.mode, configuration.boundary_repair),
             f"{label}: dispatched {row['phase']} trial does not match the allowed pair and ledger")
    seed = derive_seed(MASTER_SEED, math_contract[0], row["phase"], card.seed_identity, req["replicate_index"])
    _require(type(req["seed"]) is int and req["seed"] == seed, f"{label}: derived {row['phase']} seed mismatch")
    _require(_count(dispatch["known_started"]) and dispatch["known_started"] == row["known_started"]
             and dispatch["history_sha256"] == outcome["history_sha256"],
             f"{label}: dispatch accounting or history differs for {row['phase']}")
    keys = ("attempt_id", "trial_id", "phase", "algorithm_id", "implementation_id", "config_id", "config_hash",
            "configuration_snapshot", "problem_revision_id", "problem_math_hash", "catalog_hash", "seed_identity",
            "seed", "evaluation_quota", "replicate_index", "schema_version", "evaluator_version")
    outcome_keys = ("started_evaluations", "successful_evaluations", "failed_evaluations", "execution_status",
                    "termination_reason", "history_sha256", "best")
    _require(all(published[key] == req[key] for key in keys)
             and all(published[key] == outcome[key] for key in outcome_keys),
             f"{label}: published {row['phase']} trial differs from its stored outcome")
    return _catalog_effective_parameters(label, typed, card, published, numeric_scope)


def _catalog_observation(label, record, row, math_hash, evaluator_version):
    phase = row["phase"]
    _require(record.phase == phase and record.job_id == row["job_id"] and record.execution_id == row["execution_id"]
             and record.trial_id == row["trial_id"] and record.attempt_id == row["attempt_id"]
             and record.stage_execution_id == row["stage_execution_id"]
             and record.problem_math_hash == math_hash and record.evaluator_version == evaluator_version
             and record.status == "successful" and record.sequence <= row["known_started"],
             f"{label}: {phase} observation origin or status differs from the execution ledger")
    if phase in STAGES:
        _require(record.evaluation_kind == "objective", f"{label}: {phase} observation must be an objective evaluation")
    _arithmetic(label, record.x, record.objective_raw)
    _require(record.score_for_minimization == record.objective_raw, f"{label}: {phase} minimization score differs from objective")


def _catalog_verification(label, stored, report, stage, best):
    history = stored["verification_history"].encode()
    _require(sha256(history).hexdigest() == stage["outcome"]["history_sha256"], f"{label}: verification history checksum differs")
    lines = history.splitlines()
    _require(len(lines) == 2 and stage["outcome"]["best"] is None, f"{label}: expected exactly two verification observations")
    records = [EvaluationRecord.model_validate(strict_json_loads(line)) for line in lines]
    verification = report["verification"]
    _require(verification == stage["outcome"]["validation"] and verification["validation_status"] == "passed"
             and verification["reference_evaluation_id"] == best["evaluation_id"]
             and verification["reference_objective_raw"] == best["objective_raw"]
             and len({best["evaluation_id"], *(record.evaluation_id for record in records)}) == 3,
             f"{label}: verification is not linked to the saved best evaluation")
    for sequence, record in enumerate(records, 1):
        _catalog_observation(label, record, stage, report["problem_math_hash"], best["evaluator_version"])
        _require(record.sequence == sequence and record.x == best["x"] == report["best_x"],
                 f"{label}: verification evaluates a different result")
    values = [record.objective_raw for record in records]
    reference = best["objective_raw"]
    comparisons = [(reference, values[0]), (reference, values[1]), tuple(values)]
    differences = [abs(left - right) for left, right in comparisons]
    _require(verification["repeat_objective_raw"] == values and verification["absolute_differences"] == differences
             and verification["numeric_atol"] == NUMERIC_ATOL and verification["numeric_rtol"] == NUMERIC_RTOL
             and all(abs(left - right) <= NUMERIC_ATOL + NUMERIC_RTOL * max(abs(left), abs(right))
                     for left, right in comparisons),
             f"{label}: verification comparisons or tolerance differ from the checked history")
    _close(report["objective_raw"], best["objective_raw"], f"{label}: best objective differs from ledger")
    return verification["validation_status"]


def _catalog_result(label, stored, configs, defaults, cards, catalog_hash, dispatches, advisor, stage_dispatches):
    report, ledger = stored["report"], stored["ledger"]
    job_id = report["job_id"]
    math_contract = _math_contract(label, ProblemInput.model_validate(report["input"]["problem"]))
    revision = report["problem_revision"]
    _require(_math_contract(label, ProblemInput.model_validate({k: v for k, v in revision["spec"].items()
                                                                if k != "source_map"})) == math_contract
             and _math_contract(label, ProblemInput.model_validate(advisor["problem"])) == math_contract
             and (report["problem_math_hash"], report["evaluation_contract_hash"]) == math_contract
             and (revision["problem_math_hash"], revision["evaluation_contract_hash"]) == math_contract,
             f"{label}: report, revision and Advisor formulation do not match")
    _require(report["job_status"] == "completed" and report["solution_status"] == "valid_best_found"
             and report["effective_selection_policy"] == "catalog_llm_then_pilot"
             and report["policy"]["master_seed"] == MASTER_SEED
             and report["policy"]["configuration_policy"] == "ela_de_v1",
             f"{label}: acceptance status or frozen policy differs")
    numeric_scope = _catalog_numeric_scope(label, report)
    mapping, features = _recommendation(label, report, configs, defaults, cards, catalog_hash, math_contract)
    advisory_cards = _index(advisor["solver_cards"], "implementation_id", f"{label} Advisor cards")
    _require(advisory_cards == {card["implementation_id"]: card for card in report["solver_cards"]}
             and advisor["candidate_count"] == 3, f"{label}: Advisor candidate cards differ from the report")
    for plan, key in ((report["candidate_plan"], "algorithm_id"), (report["advisor_plan_v2"], "implementation_id")):
        candidates = _index(plan["candidates"], key, f"{label} candidate plan")
        _require({method: data["config_id"] for method, data in candidates.items()} == mapping,
                 f"{label}: candidate plan pairs differ from the qualified cards")
    advisor_profile = advisor["configuration_profile"]
    profile = report["configuration_profile"]
    _require(advisor_profile["schema_version"] == profile["schema_version"]
             and advisor_profile["sample_count"] == profile["sample_evaluations"]
             and advisor_profile["landscape_features"] == features
             and advisor_profile["landscape_interpretation"] == profile["landscape_interpretation"],
             f"{label}: Advisor did not receive these archived landscape features")

    execution_rows = _index(ledger, "execution_id", f"{label} execution ledger")
    published = _index(report["trials"], "attempt_id", f"{label} reported trials")
    stages = _index([row for row in ledger if row["phase"] in STAGES], "phase", f"{label} stage ledger")
    trials = _index([row for row in ledger if row["phase"] in ("pilot", "main")], "attempt_id", f"{label} trial ledger")
    _require(set(stages) == set(STAGES) and len(trials) == 10 and len(execution_rows) == len(trials) + len(stages)
             and set(published) == set(trials), f"{label}: incomplete execution coverage")
    _require(len({row["trial_id"] for row in trials.values()}) == len(trials), f"{label}: duplicate trial IDs")
    known = 0
    phase_seeds = {}
    for phase, quota in STAGES.items():
        row = stages[phase]
        known += _execution_count(label, row, phase, quota, job_id)
        phase_seeds[phase] = derive_seed(MASTER_SEED, math_contract[0], phase)
        if stage_dispatches is not None:
            dispatch = stage_dispatches.pop(row["execution_id"], None)
            _require(dispatch == {"execution_id": row["execution_id"], "job_id": job_id, "phase": phase,
                                  "seed": phase_seeds[phase], "known_started": quota,
                                  "history_sha256": row["outcome"]["history_sha256"]},
                     f"{label}: {phase} stage dispatch does not match derived seed and ledger")
    source = profile["source"]
    profile_row = stages["profile"]
    _require(profile["problem_revision_id"] == revision["problem_revision_id"] and source["job_id"] == job_id
             and source["execution_id"] == profile_row["execution_id"]
             and source["history_artifact_id"] == profile_row["history_artifact_id"]
             and source["history_sha256"] == profile_row["outcome"]["history_sha256"]
             and source["sampling_seed"] == phase_seeds["profile"],
             f"{label}: profile source or derived profile seed differs from the sampled stage")

    pilots = {method: [] for method in mapping}
    effective_populations = {}
    main_rows = [row for row in trials.values() if row["phase"] == "main"]
    _require(len(main_rows) == 1, f"{label}: expected exactly one main trial")
    main = main_rows[0]
    for attempt_id, row in trials.items():
        known += _execution_count(label, row, row["phase"], PILOT_FE, job_id)
        req = row["request"]
        method = req["implementation_id"]
        _require(type(req["replicate_index"]) is int and req["replicate_index"] in (0, 1, 2)
                 and method in mapping, f"{label}: unexpected method or replicate index")
        dispatch = dispatches.pop(attempt_id, None)
        _require(dispatch is not None, f"{label}: no dispatch for {attempt_id}")
        effective = _catalog_trial(label, row, cards[mapping[method]], dispatch, published[attempt_id],
                                   math_contract, revision["problem_revision_id"], catalog_hash, numeric_scope)
        if row["phase"] == "pilot":
            pilots[method].append(row)
            if method == DE:
                effective_populations[req["replicate_index"]] = effective["pop_size"]
    observations = []
    for row in ledger:
        record = row["outcome"]["best"]
        if row["phase"] != "verification" and record is not None:
            evaluator_version = (row["request"] or {}).get("evaluator_version", EVALUATOR_VERSION)
            _catalog_observation(label, EvaluationRecord.model_validate(record), row, math_contract[0], evaluator_version)
            observations.append((record, row))
    for rows in pilots.values():
        rows.sort(key=lambda row: row["request"]["replicate_index"])
    decision = report["decision"]
    winner = _rank_pilots(label, pilots, decision)
    _require(decision["selection_status"] == report["selection_status"] == "selected"
             and decision["decision_source"] == "empirical_pilot_selection"
             and main["request"]["replicate_index"] == 0
             and main["request"]["implementation_id"] == decision["selected_algorithm_id"] == report["selected_algorithm_id"] == winner
             and main["request"]["config_id"] == decision["selected_config_id"] == report["selected_config_id"] == mapping[winner],
             f"{label}: main does not use the independently ranked winning pair")
    budget = report["budget"]
    _require(budget == {"allocated": CATALOG_FE, "charged_unknown": 0, "known_started": known,
                        "max_objective_evaluations": CATALOG_FE, "reserved_active": 0, "unallocated": 0,
                        "unused": CATALOG_FE - known}
             and sum(row["unused"] for row in ledger) == budget["unused"]
             and report["policy"]["max_objective_evaluations"] == CATALOG_FE,
             f"{label}: published budget differs from ledger accounting")
    best, origin = min(observations, key=lambda pair: pair[0]["score_for_minimization"])
    published_origin = report["solution_origin"]
    _require(best["evaluation_id"] == report["best_evaluation_id"] == published_origin["evaluation_id"]
             and all(published_origin[k] == origin[k] for k in ("execution_id", "phase", "trial_id"))
             and (origin["request"] is None or all(published_origin[k] == origin["request"][k]
                                                    for k in ("implementation_id", "config_id"))),
             f"{label}: reported solution origin differs from the independently ranked best evaluation")
    verification = _catalog_verification(label, stored, report, stages["verification"], best)
    objective, gap = _arithmetic(label, report["best_x"], report["objective_raw"])
    return {"objective": objective, "gap": gap, "solution": report["best_x"], "known_started": known,
            "profile": {key: features[key] for key in THRESHOLDS},
            "de_pilot_populations": [effective_populations[index] for index in range(len(pilots[DE]))],
            "pilot_seeds": [row["request"]["seed"] for row in pilots[DE]],
            "main_seed": main["request"]["seed"], "derived_stage_seeds": phase_seeds,
            "winner": winner, "main_config_id": mapping[winner], "solution_phase": origin["phase"],
            "verification": verification, "timing": report["timing"]}


def _agent_links(facts, final):
    records = _index(facts["records"], "ref", "C Agent records")
    selected = facts["selected"]
    run, candidate, check = (selected[key] for key in ("run", "candidate", "check"))
    problem = facts["problem"]
    verification = records.get(selected["verification_ref"])
    _require(verification is not None and verification["kind"] == "verification",
             "C: selected verification record does not exist")
    for record, kind in ((problem, "problem"), (run, "run"), (candidate, "candidate")):
        _require(records.get(record["ref"]) == record and record["kind"] == kind, f"C: selected {kind} differs from stored record")
    problem_ref, revision = problem["ref"], problem["revision"]
    _require(facts["problem_ref"] == run["problem_ref"] == candidate["problem_ref"] == verification["problem_ref"]
             == final["problem_ref"] == facts["workspace"]["active_problem_ref"] == problem_ref
             and run["problem_revision"] == revision, "C: run, verification and candidate must share the same formulation")
    _require(run["candidate_refs"] == [candidate["ref"]] == verification["candidate_refs"]
             and verification["target_ref"] == run["ref"]
             and candidate["invocation_id"] == run["invocation_id"]
             and verification["preferred_index"] == 0 and verification["candidates"] == [check]
             and check["values"] == candidate["values"]
             and verification["verification_status"] == check["status"] == "verified_feasible",
             "C: candidate not verified against the selected run")
    _require(final["answer_type"] == "computed_result" and final["result_refs"] == [run["ref"]]
             and final["verification_refs"] == [verification["ref"]],
             "C: final answer references differ from the run and its verification")
    _require(problem["sha256"] == digest(problem["problem"]), "C: Agent model checksum differs")
    for record in (run, candidate, verification):
        body = {key: value for key, value in record.items() if key not in {"kind", "ref", "sha256"}}
        _require(record["sha256"] == digest(body), f"C: Agent {record['kind']} checksum differs")
    return records, problem, run, candidate, check


def _agent_result(stored, configs, defaults, cards, catalog_hash, dispatches, limits):
    report = stored["report"]
    facts, usage = report["facts"], report["usage"]
    records, problem, run, candidate, check = _agent_links(facts, report["final"])
    math_contract = _math_contract("C", compatible_problem_input(AgentProblem.model_validate(problem["problem"])))
    mapping, features = _recommendation("C", facts, configs, defaults, cards, catalog_hash, math_contract)
    profile = facts["configuration_profile"]
    source = profile["source"]
    approval = facts["workspace"]["review"]["approved"]
    _require(report["status"] == "completed" and report["termination_reason"] == "final_answer"
             and facts["configuration_policy"] == "ela_de_v1" and facts["identity"]["execution_mode"] == "offline_fixture"
             and source["job_id"] == facts["identity"]["job_id"] == report["job_id"]
             and source["problem_ref"] == approval["problem_ref"] == problem["ref"]
             and source["problem_revision"] == approval["revision"] == problem["revision"]
             and source["problem_sha256"] == approval["problem_sha256"] == problem["sha256"]
             and approval["decision"] == "approve" and approval["tool"] == "profile_problem",
             "C: profile not linked to the approved formulation")
    stages = _index(facts["configuration_profile_stages"], "phase", "C profile stages")
    _require(set(stages) == {"preflight", "profile"}, "C: incomplete Agent profile stages")
    for phase, row in stages.items():
        artifact = records.get(row["history_artifact_ref"], {})
        _require(row["known_started"] == STAGES[phase] and row["history_complete"]
                 and row["seed"] == derive_seed(MASTER_SEED, math_contract[0], phase)
                 and artifact.get("kind") == "artifact" and artifact.get("sha256") == row["history_sha256"]
                 and _is_hash(row["history_sha256"]), f"C: {phase} stage counters, artifact or derived seed mismatch")
    sample = stages["profile"]
    _require((sample["execution_id"], sample["history_artifact_ref"], sample["history_sha256"], sample["seed"])
             == (source["execution_id"], source["history_artifact_id"], source["history_sha256"], source["sampling_seed"]),
             "C: archived profile source differs from the actual profile stage")
    trial_id = run["catalog_trial_id"]
    matches = [key for key, observation in dispatches.items() if observation["request"]["trial_id"] == trial_id]
    _require(len(matches) == 1, "C: expected exactly one run dispatch for the selected trial ID")
    dispatch = dispatches.pop(matches[0])
    req = dispatch["request"]
    config = cards[mapping[DE]].configuration
    _require(run["solver_id"] == run["implementation_id"] == req["algorithm_id"] == req["implementation_id"] == DE
             and run["config_id"] == run["config_hash"] == run["effective_config_id"] == run["effective_config_hash"]
             == req["config_id"] == req["config_hash"] == config.config_id
             and run["catalog_hash"] == req["catalog_hash"] == catalog_hash
             and run["configuration_selection"] == "explicit"
             and run["profile_ref"] == profile["profile_ref"]
             and run["decision_sha256"] == facts["configuration_decision"]["sha256"]
             and run["parameters"] == req["configuration_snapshot"] == config.kwargs()
             and run["seed"] == req["seed"] == MASTER_SEED
             and run["phase"] == req["phase"] == "main" and req["replicate_index"] == 0
             and (req["problem_math_hash"], req["evaluation_contract_hash"]) == math_contract,
             "C: dispatched trial method/configuration, seed or formulation differs from the selected run")
    _require(run["status"] == "succeeded" and run["termination_reason"] == "evaluation_budget" and run["history_complete"]
             and _is_hash(run["history_sha256"]) and run["history_sha256"] == dispatch["history_sha256"]
             and dispatch["known_started"] == req["evaluation_quota"] == run["evaluation_limit"]
             == run["successful_evaluations"] == run["usage"]["objective_evaluations"] == PILOT_FE,
             "C: dispatched trial history or FE differs from the selected run")
    steps = _index(facts["steps"], "tool", "C Agent steps")
    for tool, field, count in (("profile_problem", "known_profile_objective_evaluations", PILOT_FE),
                               ("run_solver", "known_solver_objective_evaluations", PILOT_FE),
                               ("verify_solution", "known_verification_objective_evaluations", 1)):
        step = steps[tool]
        _require(step["status"] == "succeeded" and step["usage"]["evaluation_accounting"] == "metered"
                 and step["usage"]["objective_evaluations"] == usage[field] == count, f"C: {tool} accounting differs")
    _require(steps["run_solver"]["invocation_id"] == run["invocation_id"]
             and stored["fixture_model_calls"] == usage["offline_model_calls"] == usage["model_calls"] == 6
             and usage["known_objective_evaluations"] == 1001 and usage["evaluation_coverage"] == "complete"
             and usage["unknown_compute_calls"] == usage["unknown_profile_objective_evaluations"]
             == usage["reserved_compute_seconds"] == usage["live_api_attempts"] == stored["preapproval_fe"] == 0,
             "C: inconsistent Agent usage or preapproval counters")
    if "preapproval_usage" in stored:
        before = stored["preapproval_usage"]
        _require(stored["preapproval_status"] == "waiting_review"
                 and all(_count(before[key]) and before[key] == 0 for key in (
                     "known_objective_evaluations", "known_profile_objective_evaluations",
                     "known_solver_objective_evaluations", "known_verification_objective_evaluations",
                 )),
                 "C: measured preapproval usage violates the review gate")
    else:
        limits.append("C: historical preapproval_fe is a harness constant; the waiting usage snapshot was not archived.")
    _require(set(candidate["values"]) == {"x1", "x2"}, "C: candidate does not bind exactly the two decision variables")
    point = [candidate["values"][name] for name in ("x1", "x2")]
    reported, = check["objective_values"]
    _require(check["objective_values"] == run["reported_objective_values"] == candidate["reported_objective_values"],
             "C: verified objective differs from the candidate and run")
    objective, gap = _arithmetic("C", point, reported)
    return {"known_started": usage["known_objective_evaluations"], "objective": objective, "gap": gap, "solution": point,
            "winner": run["solver_id"], "main_config_id": run["config_id"], "main_seed": run["seed"],
            "verification": check["status"], "usage": usage, "profile": {key: features[key] for key in THRESHOLDS}}


def reconstruct(evidence):
    _require(evidence["schema_version"] == "p2-acceptance/1" and evidence["failures"] == [],
             "unsupported schema or failed acceptance archive")
    cases, configs = evidence["cases"], evidence["expected_configs"]
    _require(set(cases) == set(EXPRESSIONS) and len(evidence["advisor_contexts"]) == 2, "unexpected acceptance case coverage")
    reports, qualification_fe = _qualification(evidence["qualification"], configs)
    defaults, cards, catalog_hash = _catalog(configs, cases, reports)
    dispatches = _index(({"attempt_id": row["request"]["attempt_id"], **row} for row in evidence["dispatches"]),
                        "attempt_id", "stored trial dispatches")
    stage_dispatches = None
    limits = ["A/B/C: raw 492 profile observations were not archived in this JSON; ELA is checked against stored features and bindings.",
              "Raw pilot/main and qualification history are represented by saved outcomes and history hashes."]
    if "catalog_stage_dispatches" in evidence:
        stage_dispatches = _index(evidence["catalog_stage_dispatches"], "execution_id", "stored Catalog stage dispatches")
    else:
        limits.append("A/B: derived preflight/verification seeds have no captured stage request to compare in this archive.")
    results = {label: _catalog_result(label, cases[label], configs, defaults, cards, catalog_hash, dispatches,
                                      advisor, stage_dispatches)
               for label, advisor in zip(("A", "B"), evidence["advisor_contexts"])}
    results["C"] = _agent_result(cases["C"], configs, defaults, cards, catalog_hash, dispatches, limits)
    _require(not dispatches and not stage_dispatches, "unmatched acceptance dispatches")
    total = qualification_fe + sum(case["known_started"] for case in results.values())
    _require(total <= evidence["budget_ceiling"] == TOTAL_FE, "acceptance exceeds the frozen FE ceiling")
    return {"qualification_fe": qualification_fe, "total_fe": total, **results, "witness_limitations": limits}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("evidence", type=Path)
    try:
        evidence = strict_json_loads(parser.parse_args().evidence.read_bytes())
        replay = reconstruct(evidence)
    except (OSError, ValueError, TypeError, KeyError) as error:
        print(f"P2_REPLAY_INVALID: {error}", file=sys.stderr)
        return 1
    print(json.dumps(replay, ensure_ascii=False, indent=2, allow_nan=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
