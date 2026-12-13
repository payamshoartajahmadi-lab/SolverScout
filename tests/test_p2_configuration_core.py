"""ELA contracts with synthetic observations and independently specified decisions."""

import json
from hashlib import sha256
from uuid import uuid4

import numpy as np
import pytest

from p_mc_optimizer.catalog.models import QualificationReport, SolverCardV2
from p_mc_optimizer.domain.models import DomainError, EvaluationRecord, ProblemInput
from p_mc_optimizer.problems.registry import freeze_problem
from p_mc_optimizer.profiling.configuration import (
    DE, ProfileSource, build_configuration_profile, propose_configurations, validate_configuration_binding,
)
from p_mc_optimizer.profiling.landscape import extract_landscape_features
from p_mc_optimizer.profiling.landscape_interpreter import interpret_landscape
from test_p1_workflow import card, catalog


def _identity():
    return str(uuid4())


def _history(sense="minimize", function="x1*x2"):
    revision = freeze_problem(ProblemInput.model_validate({
        "schema_version": "1.0", "variables": [
            {"name": name, "type": "real", "lower": -1, "upper": 1} for name in ("x1", "x2")
        ], "objective": {"sense": sense, "source": {"kind": "expression", "expression": function}},
        "constraints": [], "parameters": {}, "deterministic": True,
    }))
    points = np.random.Generator(np.random.PCG64(42)).uniform(-1, 1, (492, 2))
    job_id, execution_id = _identity(), _identity()
    observations = []
    for sequence, x in enumerate(points.tolist(), 1):
        a, b = x
        raw = a * b if function == "x1*x2" else a ** 2 + b ** 2
        observations.append(EvaluationRecord(
            job_id=job_id, execution_id=execution_id, trial_id=None, attempt_id=None, stage_execution_id=execution_id,
            evaluation_id=_identity(), sequence=sequence, phase="profile", evaluation_kind="objective", x=x,
            objective_raw=raw, score_for_minimization=raw if sense == "minimize" else -raw,
            status="successful", evaluation_seconds=0.0, problem_math_hash=revision.problem_math_hash,
            evaluator_version="1.0",
        ))
    return revision, observations


def _source_history(revision, observations):
    history = "".join(row.model_dump_json() + "\n" for row in observations).encode()
    source = ProfileSource(job_id=observations[0].job_id, execution_id=observations[0].execution_id,
                           history_artifact_id=_identity(), history_sha256=sha256(history).hexdigest(),
                           sampling_seed=42, expected_count=492)
    return revision, history, source


@pytest.fixture
def measured():
    return build_configuration_profile(*_source_history(*_history()), profile_ref=_identity())


@pytest.fixture
def configurations():
    return card("de", 30), card("de", 40), card("pso", 30)


@pytest.mark.parametrize("sense", ["minimize", "maximize"])
@pytest.mark.parametrize("function,interaction,expected_pop", [("x1**2+x2**2", 0.0, 30), ("x1*x2", 1.0, 40)])
def test_t02_t03_reference_ela_uses_paired_stored_scores_without_evaluations(sense, function, interaction, expected_pop, configurations):
    revision, observations = _history(sense, function)
    profile = build_configuration_profile(*_source_history(revision, observations), profile_ref=_identity())
    first, second, other = configurations
    decision = propose_configurations(profile, catalog([first, second, other]), {DE: first.config_id}, route="agent")
    assert profile.sample_evaluations == 492 and profile.extraction_evaluations == 0
    assert profile.source.preflight_evaluations == 8 and profile.extraction_seconds >= 0
    assert profile.objective_sense == sense and profile.problem_math_hash == revision.problem_math_hash
    assert profile.landscape_features.interaction_strength == pytest.approx(interaction, abs=1e-10)
    assert profile.landscape_features.quadratic_model_r2 == pytest.approx(1.0, abs=1e-10)
    assert profile.landscape_interpretation.indicators.variable_interaction == ("high" if expected_pop == 40 else "low")
    assert decision.mapping[DE] == (second.config_id if expected_pop == 40 else first.config_id)
    json.dumps([profile.model_dump(mode="json"), decision.model_dump(mode="json")], allow_nan=False)


@pytest.mark.parametrize("mode", ["foreign_job", "foreign_stage", "setup", "order", "duplicate",
                                  "wrong_math", "wrong_score", "wrong_dimension", "out_of_bounds", "wrong_hash", "short"])
def test_t03_rejects_mismatched_profile_history_before_extraction(mode, monkeypatch):
    revision, records = _history()
    changes = {
        "foreign_job": {"job_id": _identity()},
        "foreign_stage": {"execution_id": _identity(), "stage_execution_id": _identity()},
        "setup": {"evaluation_kind": "library_setup"},
        "duplicate": {"evaluation_id": records[0].evaluation_id},
        "wrong_math": {"problem_math_hash": "0" * 64},
        "wrong_score": {"score_for_minimization": records[1].score_for_minimization + 1.0},
        "wrong_dimension": {"x": records[1].x[:1]},
        "out_of_bounds": {"x": [2.0, 0.0]},
    }
    if mode in changes:
        records[1] = records[1].model_copy(update=changes[mode])
    elif mode == "order":
        records[1], records[2] = records[2], records[1]
    elif mode == "short":
        records.pop()
    revision, history, source = _source_history(revision, records)
    if mode == "wrong_hash":
        history += b"\n"
    def forbidden(*args, **kwargs):
        pytest.fail("ELA started on invalid history")
    monkeypatch.setattr("p_mc_optimizer.profiling.configuration.extract_landscape_features", forbidden)
    with pytest.raises(DomainError) as error:
        build_configuration_profile(revision, history, source, profile_ref=_identity())
    assert error.value.code == "PROFILE_EVIDENCE_INVALID"


def test_t04_range_shape_rank_and_fit_errors_are_explicit(monkeypatch):
    values = np.random.Generator(np.random.PCG64(42)).uniform(-1, 1, (492, 2))
    signal = values[:, 0] * values[:, 1]
    broad = (values + 1) / 2 * 1.6e308
    features = extract_landscape_features(broad, signal, [0., 0.], [1.6e308, 1.6e308])
    assert features["valid"] and features["interaction_strength"] == pytest.approx(1.0)
    assert features["quadratic_model_r2"] == pytest.approx(1.0)
    flat = extract_landscape_features(values, np.ones(492), [-1., -1.], [1., 1.])
    assert flat["quadratic_model_r2"] is None and flat["feature_status"]["quadratic_model"] == "constant_objective"
    rank = extract_landscape_features(np.repeat(values[:, :1], 2, axis=1), signal, [-1., -1.], [1., 1.])
    assert rank["feature_status"]["quadratic_model"] == "rank_deficient"
    assert rank["quadratic_model_r2"] is None and rank["interaction_strength"] is None
    width = extract_landscape_features(values, signal, [-1.6e308, -1.], [1.6e308, 1.])
    assert not width["valid"] and width["feature_status"]["input"] == "nonfinite_width"
    bad_shape = extract_landscape_features(values, signal[:, None], [-1., -1.], [1., 1.])
    assert not bad_shape["valid"] and bad_shape["feature_status"]["input"] == "invalid"
    signal[0] = np.inf
    nonfinite = extract_landscape_features(values, signal, [-1., -1.], [1., 1.])
    assert not nonfinite["valid"]
    def fit_failure(*_args, **_kwargs):
        raise np.linalg.LinAlgError("SVD failed")
    monkeypatch.setattr(np.linalg, "lstsq", fit_failure)
    signal[0] = 0.0
    failed = extract_landscape_features(values, signal, [-1., -1.], [1., 1.])
    assert failed["feature_status"]["quadratic_model"] == "fit_error"
    assert failed["quadratic_model_r2"] is None and failed["interaction_strength"] is None
    summary = interpret_landscape({"quadratic_model_r2": float("inf"), "interaction_strength": float("nan")})
    assert summary["indicators"]["quadratic_approximation"] == summary["indicators"]["variable_interaction"] == "unknown"
    json.dumps([features, flat, rank, width, bad_shape, nonfinite, failed, summary], allow_nan=False)


@pytest.mark.parametrize(("interaction", "fit", "objective", "quadratic", "population", "reason"), [
    (0.30, 0.95, "available", "available", 40, "interaction_and_fit_met"),
    (0.299999, 0.95, "available", "available", 30, "threshold_not_met"),
    (0.30, 0.949999, "available", "available", 30, "threshold_not_met"),
    (None, None, "available", "insufficient_samples", 30, "insufficient_samples"),
    (0.80, 0.98, "constant_objective", "available", 30, "constant_objective"),
])
def test_t06_decision_boundaries_and_stable_order(measured, configurations, interaction, fit, objective, quadratic, population, reason):
    low, high, pso = configurations
    feature_input = measured.landscape_features.model_copy(update={
        "interaction_strength": interaction, "quadratic_model_r2": fit,
        "feature_status": {"objective_distribution": objective, "quadratic_model": quadratic},
    })
    profile = measured.model_copy(update={"landscape_features": feature_input})
    expected_id = high.config_id if population == 40 else low.config_id
    defaults = {DE: low.config_id, pso.implementation_id: pso.config_id}
    decision = propose_configurations(profile, catalog((high, low, pso)), defaults, route="catalog")
    reversed_order = propose_configurations(profile, catalog((pso, low, high)), dict(reversed(defaults.items())), route="catalog")
    assert decision == reversed_order
    assert decision.mapping == {DE: expected_id, pso.implementation_id: pso.config_id}
    chosen = next(row for row in decision.recommendations if row.implementation_id == DE)
    assert (chosen.proposed_population, chosen.effective_population, chosen.reason) == (population, population, reason)
    assert chosen.changed_parameter == ("pop_size" if population == 40 else None)


def _replace_config(card, **changes):
    updated = card.configuration.model_copy(update=changes)
    values = card.model_dump(mode="json")
    values.update(configuration=updated.model_dump(mode="json"), config_id=updated.config_id,
                  library_version=updated.library_version)
    values["qualified_report"]["config_id"] = updated.config_id
    return SolverCardV2.model_validate_json(json.dumps(values))


@pytest.mark.parametrize("condition", ["missing", "disabled_or_rejected", "wrong_version", "wrong_parameter", "pilot_incompatible",
                                      "numeric_policy_excluded", "missing_default", "small_budget"])
def test_t07_configuration_must_match_exact_frozen_permission(measured, configurations, condition):
    low, high, _ = configurations
    defaults = {DE: low.config_id}
    exclusions = {}
    available = None
    cards = [low, high]
    if condition in {"missing", "disabled_or_rejected"}:
        # The frozen authorized snapshot omits an ineligible catalog record.
        cards = [low]
    elif condition == "wrong_version":
        cards = [low, _replace_config(high, library_version="99.0")]
    elif condition == "wrong_parameter":
        params = tuple(p.model_copy(update={"value": 0.8}) if p.name == "wf" else p for p in high.configuration.parameters)
        cards = [low, _replace_config(high, parameters=params)]
    elif condition == "pilot_incompatible":
        report = QualificationReport.model_validate(
            {**high.qualified_report.model_dump(), "pilot_500_compatible": False})
        cards = [low, high.model_copy(update={"pilot_500_compatible": False, "qualified_report": report})]
        direct = propose_configurations(measured, catalog(cards), defaults, route="agent")
        assert direct.mapping[DE] == high.config_id
    elif condition == "numeric_policy_excluded":
        exclusions[high.config_id] = "NUMERIC_POLICY_QUALIFICATION_REQUIRED"
        direct = propose_configurations(measured, catalog(cards), defaults, route="agent", exclusions=exclusions)
        assert direct.mapping[DE] == high.config_id
    elif condition == "missing_default":
        cards = [high]
    elif condition == "small_budget":
        available = 499
    snapshot = catalog(cards)
    decision = propose_configurations(measured, snapshot, defaults, route="catalog", exclusions=exclusions,
                                      available_fe=available)
    (recommendation,) = decision.recommendations
    if condition in {"missing_default", "small_budget"}:
        assert decision.mapping == {} and recommendation.status == "excluded"
    else:
        assert decision.mapping == {DE: low.config_id}
        assert recommendation.proposed_config_id == high.config_id
        assert (recommendation.proposed_population, recommendation.effective_population) == (40, 30)
        assert recommendation.status == "fallback"
    assert validate_configuration_binding(measured, decision, snapshot, defaults, route="catalog",
                                          exclusions=exclusions, available_fe=available) == decision


def test_t06_t10_scientific_content_excludes_job_identity_and_modified_map_is_rejected(measured, configurations):
    another = build_configuration_profile(*_source_history(*_history()), profile_ref=_identity())
    assert measured.sha256 != another.sha256
    assert measured.scientific_sha256 == another.scientific_sha256
    low, high, pso = configurations
    snapshot = catalog((low, high, pso))
    defaults = {DE: low.config_id}
    a = propose_configurations(measured, snapshot, defaults, route="catalog")
    b = propose_configurations(another, snapshot, defaults, route="catalog")
    assert a.scientific_sha256 == b.scientific_sha256 and a.sha256 != b.sha256
    bad = a.model_dump(mode="json")
    bad["mapping"][DE] = low.config_id
    for evidence, decision in ((measured, bad), (another, a)):
        with pytest.raises(DomainError) as error:
            validate_configuration_binding(evidence, decision, snapshot, defaults, route="catalog")
        assert error.value.code == "CONFIGURATION_DECISION_MISMATCH"
