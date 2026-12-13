"""Validate saved profile observations and choose representatives from a frozen catalog."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from hashlib import sha256
from pathlib import Path
from time import monotonic
from typing import Annotated, Literal

from pydantic import Field, model_validator

from p_mc_optimizer.catalog.models import CatalogSnapshot, SolverCardV2
from p_mc_optimizer.catalog.configuration import canonical_json, digest
from p_mc_optimizer.domain.models import (
    ContractModel, DomainError, EVALUATOR_VERSION, EvaluationRecord, FiniteReal, PILOT_EVALUATIONS,
    PREFLIGHT_EVALUATIONS, PROFILE_EVALUATIONS, ProblemRevision, Sha256Hex, Uuid4String, strict_json_loads,
)
from p_mc_optimizer.profiling.landscape import extract_landscape_features
from p_mc_optimizer.profiling.landscape_interpreter import interpret_landscape


ConfigurationPolicy = Literal["off", "ela_de_v1"]
ConfigurationRoute = Literal["catalog", "agent"]
ConfigurationExclusions = Mapping[str, str] | Collection[str]
DE = "mealpy:evolutionary_based.DE:OriginalDE"
INTERACTION_THRESHOLD = 0.30
FIT_THRESHOLD = 0.95
MAX_PROFILE_HISTORY_BYTES = 2 * 1024 * 1024


def _invalid_evidence():
    return DomainError("PROFILE_EVIDENCE_INVALID", "تاریخچهٔ نمونه‌های پروفایل با شواهد همین کار سازگار نیست.")


def _invalid_decision():
    return DomainError("CONFIGURATION_DECISION_MISMATCH", "تصمیم پیکربندی با نمایه و کاتالوگ تثبیت‌شدهٔ همین کار یکسان نیست.")


class ProfileSource(ContractModel):
    job_id: Uuid4String
    execution_id: Uuid4String
    history_artifact_id: Uuid4String
    history_sha256: Sha256Hex
    sampling_seed: Annotated[int, Field(ge=0, lt=2**32)]
    expected_count: Literal[PROFILE_EVALUATIONS]
    preflight_evaluations: Literal[PREFLIGHT_EVALUATIONS] = PREFLIGHT_EVALUATIONS
    problem_ref: str | None = None
    problem_revision: int | None = None
    problem_sha256: Sha256Hex | None = None


class LandscapeFeatures(ContractModel):
    schema_version: Literal["ela.v1"]
    sample_count: int
    dimension: int
    valid: bool
    objective_skewness: FiniteReal | None
    objective_excess_kurtosis: FiniteReal | None
    objective_coefficient_of_variation: FiniteReal | None
    linear_model_r2: FiniteReal | None
    quadratic_model_r2: FiniteReal | None
    quadratic_r2_gain: FiniteReal | None
    objective_correlation_mean: FiniteReal | None
    objective_correlation_max: FiniteReal | None
    variable_correlation_mean: FiniteReal | None
    variable_correlation_max: FiniteReal | None
    interaction_strength: FiniteReal | None
    feature_status: dict[
        Literal["input", "objective_distribution", "variable_spread", "linear_model", "quadratic_model",
                "objective_correlations", "variable_correlations"], str,
    ]


class LandscapeIndicators(ContractModel):
    variable_interaction: Literal["unknown", "low", "moderate", "high"]
    quadratic_approximation: Literal["unknown", "weak", "moderate", "strong"]
    nonlinearity: Literal["unknown", "low", "moderate", "high"]


class LandscapeEvidence(ContractModel):
    interaction_strength: FiniteReal | None
    quadratic_model_r2: FiniteReal | None
    linear_model_r2: FiniteReal | None
    quadratic_r2_gain: FiniteReal | None


class LandscapeInterpretation(ContractModel):
    schema_version: Literal["1.0"]
    indicators: LandscapeIndicators
    evidence: LandscapeEvidence


class _SealedConfigurationEvidence(ContractModel):
    scientific_sha256: Sha256Hex
    sha256: Sha256Hex

    @model_validator(mode="after")
    def check_integrity(self):
        if self.sha256 != digest(self.model_dump(mode="json", exclude={"sha256"})):
            raise ValueError("Configuration evidence has an invalid checksum.")
        return self


class ConfigurationProfile(_SealedConfigurationEvidence):
    schema_version: Literal["configuration_profile.v1"]
    profile_ref: Uuid4String
    source: ProfileSource
    problem_revision_id: Uuid4String
    problem_math_hash: Sha256Hex
    evaluation_contract_hash: Sha256Hex
    evaluator_version: Literal[EVALUATOR_VERSION]
    objective_sense: Literal["minimize", "maximize"]
    sample_evaluations: Literal[PROFILE_EVALUATIONS]
    extraction_evaluations: Literal[0]
    extraction_seconds: Annotated[FiniteReal, Field(ge=0)]
    landscape_features: LandscapeFeatures
    landscape_interpretation: LandscapeInterpretation

    @model_validator(mode="after")
    def check_scientific_evidence(self):
        fields = self.model_dump(mode="json", exclude={
            "profile_ref", "source", "problem_revision_id", "extraction_seconds", "scientific_sha256", "sha256",
        })
        if (self.landscape_features.sample_count != self.source.expected_count
                or not 2 <= self.landscape_features.dimension <= 30
                or self.scientific_sha256 != digest({**fields, "sampling_seed": self.source.sampling_seed})
                or self.landscape_interpretation.model_dump(mode="json") != interpret_landscape(fields["landscape_features"])):
            raise ValueError("Configuration profile does not match its scientific evidence.")
        return self


class ConfigurationThresholds(ContractModel):
    interaction_strength: FiniteReal
    quadratic_model_r2: FiniteReal


class ConfigurationRecommendation(ContractModel):
    implementation_id: str
    default_config_id: Sha256Hex | None
    proposed_config_id: Sha256Hex | None
    effective_config_id: Sha256Hex | None
    proposed_population: int | None
    effective_population: int | None
    changed_parameter: Literal["pop_size"] | None
    qualification_scope: Literal["base"] | None
    qualification_environment: str | None
    qualification_report_sha256: Sha256Hex | None
    status: Literal["retained", "adapted", "fallback", "excluded"]
    reason: str


class ConfigurationDecision(_SealedConfigurationEvidence):
    schema_version: Literal["configuration_decision.v1"]
    rule_version: Literal["ela_de_v1"]
    profile_ref: Uuid4String
    profile_sha256: Sha256Hex
    route: ConfigurationRoute
    catalog_hash: Sha256Hex
    catalog_schema_version: Literal["2.0"]
    thresholds: ConfigurationThresholds
    mapping: dict[str, Sha256Hex]
    recommendations: tuple[ConfigurationRecommendation, ...]
    available_fe: Annotated[int, Field(ge=0)] | None


def _sealed(model, payload, scientific):
    record = {**payload, "scientific_sha256": digest(scientific)}
    return model.model_validate_json(canonical_json({**record, "sha256": digest(record)}))


def _read_profile_history(history, source):
    if isinstance(history, Path):
        if not history.is_file():
            raise _invalid_evidence()
        with history.open("rb") as stream:
            history = stream.read(MAX_PROFILE_HISTORY_BYTES + 1)
    if (not isinstance(history, bytes) or len(history) > MAX_PROFILE_HISTORY_BYTES
            or sha256(history).hexdigest() != source.history_sha256):
        raise _invalid_evidence()
    lines = history.splitlines()
    if len(lines) != source.expected_count:
        raise _invalid_evidence()
    return [EvaluationRecord.model_validate(strict_json_loads(line)) for line in lines]


def build_configuration_profile(
    revision: ProblemRevision, history: bytes | Path, source: ProfileSource, *, profile_ref: str,
) -> ConfigurationProfile:
    """Extract once from bounded, authenticated profile history without new FE."""
    started = monotonic()
    try:
        records = _read_profile_history(history, source)
        variables = revision.spec.variables
        lower = [var.lower for var in variables]
        upper = [var.upper for var in variables]
        sense = revision.spec.objective.sense
        seen = set()
        for sequence, row in enumerate(records, 1):
            if (row.job_id != source.job_id or row.execution_id != source.execution_id
                    or row.phase != "profile" or row.evaluation_kind != "objective"
                    or row.status != "successful" or row.sequence != sequence or row.evaluation_id in seen
                    or row.problem_math_hash != revision.problem_math_hash or row.evaluator_version != EVALUATOR_VERSION
                    or len(row.x) != len(variables)
                    or any(not lo <= value <= hi for value, lo, hi in zip(row.x, lower, upper))):
                raise _invalid_evidence()
            expected_score = row.objective_raw if sense == "minimize" else -row.objective_raw
            if row.score_for_minimization != expected_score:
                raise _invalid_evidence()
            seen.add(row.evaluation_id)
    except DomainError:
        raise
    except (OSError, ValueError, TypeError) as exc:
        raise _invalid_evidence() from exc

    features = extract_landscape_features(
        [row.x for row in records], [row.score_for_minimization for row in records], lower, upper,
    )
    facts = {
        "schema_version": "configuration_profile.v1", "problem_math_hash": revision.problem_math_hash,
        "evaluation_contract_hash": revision.evaluation_contract_hash, "evaluator_version": EVALUATOR_VERSION,
        "objective_sense": sense, "sample_evaluations": len(records), "extraction_evaluations": 0,
        "landscape_features": features, "landscape_interpretation": interpret_landscape(features),
    }
    return _sealed(ConfigurationProfile, {
        **facts, "profile_ref": profile_ref, "source": source.model_dump(mode="json"),
        "problem_revision_id": revision.problem_revision_id, "extraction_seconds": monotonic() - started,
    }, {**facts, "sampling_seed": source.sampling_seed})


def _landscape_reason(features):
    states = features.feature_status
    if not features.valid:
        return states.get("input", "invalid_features")
    if states.get("objective_distribution") != "available":
        return states.get("objective_distribution", "objective_variation_unknown")
    if states.get("quadratic_model") != "available":
        return states.get("quadratic_model", "quadratic_fit_unknown")
    interaction, fit = features.interaction_strength, features.quadratic_model_r2
    if interaction is None or fit is None:
        return "interaction_or_fit_unknown"
    return "interaction_and_fit_met" if interaction >= INTERACTION_THRESHOLD and fit >= FIT_THRESHOLD else "threshold_not_met"


def _representative(implementation, default, eligible, rejected, features):
    base = eligible.get((implementation, default))
    if base is None:
        return {
            "implementation_id": implementation, "default_config_id": default, "proposed_config_id": None,
            "effective_config_id": None, "proposed_population": None, "effective_population": None,
            "changed_parameter": None, "qualification_scope": None, "qualification_environment": None,
            "qualification_report_sha256": None, "status": "excluded",
            "reason": rejected.get((implementation, default), "default_unavailable"),
        }
    effective = base
    proposed_id = base.config_id
    proposed_population = base.configuration.kwargs().get("pop_size")
    population = proposed_population if type(proposed_population) is int else None
    proposed_population = population
    status, reason, changed = "retained", "default_unchanged", None
    if implementation == DE and population == 30:
        reason = _landscape_reason(features)
        if reason == "interaction_and_fit_met":
            config = base.configuration.model_copy(update={"parameters": tuple(
                parameter.model_copy(update={"value": 40}) if parameter.name == "pop_size" else parameter
                for parameter in base.configuration.parameters
            )})
            proposed_id, proposed_population, changed = config.config_id, 40, "pop_size"
            alternate = eligible.get((implementation, proposed_id))
            if alternate is None:
                status = "fallback"
                reason = rejected.get((implementation, proposed_id), "proposed_configuration_unqualified")
            else:
                effective, population, status = alternate, 40, "adapted"
    return {
        "implementation_id": implementation, "default_config_id": base.config_id, "proposed_config_id": proposed_id,
        "effective_config_id": effective.config_id, "proposed_population": proposed_population,
        "effective_population": population, "changed_parameter": changed, "qualification_scope": "base",
        "qualification_environment": effective.qualified_report.environment,
        "qualification_report_sha256": digest(effective.qualified_report.model_dump(mode="json")),
        "status": status, "reason": reason,
    }


def propose_configurations(
    profile: ConfigurationProfile, snapshot: CatalogSnapshot, defaults: dict[str, str], *,
    route: ConfigurationRoute, exclusions: ConfigurationExclusions = (), available_fe: int | None = None,
) -> ConfigurationDecision:
    """Choose one authorized representative per implementation from frozen facts."""
    eligible: dict[tuple[str, str], SolverCardV2] = {}
    rejected = {}
    for card in snapshot.cards:
        code = None
        if not card.min_dimension <= profile.landscape_features.dimension <= card.max_dimension:
            code = "INCOMPATIBLE_DOMAIN"
        elif route == "catalog" and card.config_id in exclusions:
            code = exclusions.get(card.config_id) if isinstance(exclusions, Mapping) else "NUMERIC_POLICY_EXCLUDED"
        elif route == "catalog" and not card.pilot_500_compatible:
            code = "PILOT_500_UNQUALIFIED"
        elif available_fe is not None and available_fe < PILOT_EVALUATIONS:
            code = "INSUFFICIENT_EVALUATION_BUDGET"
        pair = card.implementation_id, card.config_id
        if code is None:
            eligible[pair] = card
        else:
            rejected[pair] = code
    methods = set(defaults) | {card.implementation_id for card in snapshot.cards}
    recommendations = [
        _representative(method, defaults.get(method), eligible, rejected, profile.landscape_features)
        for method in sorted(methods)
    ]
    representative_map = {row["implementation_id"]: row["effective_config_id"] for row in recommendations
                          if row["effective_config_id"] is not None}
    facts = {
        "schema_version": "configuration_decision.v1", "rule_version": "ela_de_v1", "route": route,
        "thresholds": {"interaction_strength": INTERACTION_THRESHOLD, "quadratic_model_r2": FIT_THRESHOLD},
        "mapping": representative_map, "available_fe": available_fe,
    }
    return _sealed(ConfigurationDecision, {
        **facts, "profile_ref": profile.profile_ref, "profile_sha256": profile.sha256,
        "catalog_hash": snapshot.catalog_hash, "catalog_schema_version": snapshot.schema_version,
        "recommendations": recommendations,
    }, {
        **facts, "profile_scientific_sha256": profile.scientific_sha256,
        "recommendations": [
            {key: value for key, value in row.items() if key != "qualification_report_sha256"}
            for row in recommendations
        ],
    })


def validate_configuration_binding(
    profile: ConfigurationProfile | dict, decision: ConfigurationDecision | dict, snapshot: CatalogSnapshot,
    defaults: dict[str, str], *, route: ConfigurationRoute, exclusions: ConfigurationExclusions = (),
    available_fe: int | None = None,
) -> ConfigurationDecision:
    """Check integrity and inputs against the job's frozen facts, never live state."""
    try:
        profile = ConfigurationProfile.model_validate_json(canonical_json(
            profile.model_dump(mode="json") if isinstance(profile, ConfigurationProfile) else profile,
        ))
        decision = ConfigurationDecision.model_validate_json(canonical_json(
            decision.model_dump(mode="json") if isinstance(decision, ConfigurationDecision) else decision,
        ))
        expected = propose_configurations(
            profile, snapshot, defaults, route=route, exclusions=exclusions, available_fe=available_fe,
        )
        if decision != expected:
            raise _invalid_decision()
    except DomainError:
        raise
    except (ValueError, TypeError) as exc:
        raise _invalid_decision() from exc
    return decision
