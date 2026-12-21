"""Observation-only evidence selector. Never executes or changes a P5 route."""

from __future__ import annotations

from time import monotonic

from p_mc_optimizer.catalog.configuration import canonical_json, digest
from p_mc_optimizer.domain.models import PREFLIGHT_EVALUATIONS, PROFILE_EVALUATIONS
from p_mc_optimizer.profiling.configuration import ConfigurationProfile

from .artifacts import SelectorSettings, load_model, load_settings, save_settings
from .knn import FEATURES
from .product import (POLICY_SHA256, POLICY_VERSION, SelectorError, _option_view, eligible_options, features_valid,
                      positive_int, positive_number, score_product, sha256_valid, valid_scope)


__all__ = ["POLICY_SHA256", "POLICY_VERSION", "SelectorSettings", "observe", "load_settings", "save_settings"]
PROFILE_FE = PREFLIGHT_EVALUATIONS + PROFILE_EVALUATIONS


def _record_hash(record):
    return digest({key: value for key, value in record.items() if key not in {"ref", "sha256", "kind"}})


def _profile(record, routing, supplied_reason):
    if record is None:
        return None, supplied_reason or "PROFILE_MISSING"
    if supplied_reason is not None:
        return None, "PROFILE_EVIDENCE_INVALID"
    try:
        if _record_hash(record) != record["sha256"]:
            raise SelectorError("PROFILE_EVIDENCE_INVALID")
        model = ConfigurationProfile.model_validate_json(canonical_json(record["configuration_profile"]))
        source, brief = model.source, record["brief"]
        if (source.job_id, source.problem_ref, source.problem_revision, source.problem_sha256) != (
            routing.get("job_id"), routing.get("problem_ref"), routing.get("problem_revision"), routing.get("problem_sha256"),
        ):
            return None, "PROFILE_STALE"
        if ((model.profile_ref, brief["profile_ref"]) != (record["ref"], record["ref"])
                or (brief["problem_ref"], brief["problem_revision"], brief["problem_sha256"]) != (
                    source.problem_ref, source.problem_revision, source.problem_sha256)
                or brief["history_artifact_ref"] != source.history_artifact_id
                or brief["history_sha256"] != source.history_sha256
                or type(brief["historical_objective_evaluations"]) is not int
                or brief["historical_objective_evaluations"] != PROFILE_FE
                or [(row["phase"], row["known_started"]) for row in record["sample_stages"]] != [
                    ("preflight", PREFLIGHT_EVALUATIONS), ("profile", PROFILE_EVALUATIONS)]
                or not all(row["history_complete"] is True for row in record["sample_stages"])
                or not model.landscape_features.valid or brief["status"] != "available"):
            raise SelectorError("PROFILE_EVIDENCE_INVALID")
        raw = model.landscape_features.model_dump(mode="json")
        features = {key: raw[key] for key in FEATURES}
        if not features_valid(features):
            raise SelectorError("PROFILE_EVIDENCE_INVALID")
        return {"record": model, "features": features, "profile_sha256": model.sha256,
                "record_sha256": record["sha256"], "profile_ref": record["ref"]}, "AVAILABLE"
    except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
        return None, "PROFILE_EVIDENCE_INVALID"


def _scope_reason(routing, explicit_method):
    if routing.get("decision") == "rejected":
        return "P5_DISPATCH_REJECTED"
    if explicit_method:
        return "EXPLICIT_METHOD_REQUEST"
    if routing.get("question_fa"):
        return "P5_CLARIFICATION_REQUIRED"
    if routing.get("routing_requirement") == "global_optimality_required":
        return "P5_EXACT_OPTIMALITY_REQUIRED"
    recommended = routing.get("recommended") or {}
    if recommended and not recommended.get("implementation_id"):
        return "P5_PRIORITY_METHOD"
    details = routing.get("evidence") or {}
    dimension = details.get("variable_count")
    if (routing.get("family") != "bounded_continuous" or not positive_int(dimension) or not 2 <= dimension <= 30
            or details.get("representation") != "expression" or details.get("objective_count") != 1
            or details.get("objective_senses") not in (["minimize"], ["maximize"])
            or details.get("variable_type_counts") != {"real": dimension} or details.get("constraint_count") != 0
            or details.get("distinct_finite_bound_count") != dimension or details.get("finite_bound_count") != dimension
            or details.get("deterministic") is not True or details.get("bounded_catalog_compatible") is not True
            or not routing.get("problem_ref") or not sha256_valid(routing.get("problem_sha256"))):
        return "OUTSIDE_SELECTOR_SCOPE"
    if (not sha256_valid(routing.get("environment_fingerprint"))
            or routing.get("environment_fingerprint") != routing.get("frozen_environment_fingerprint")):
        return "ENVIRONMENT_NOT_COMPARABLE"
    return None


def _scope(routing, profile, context):
    if not isinstance(context, dict) or set(context) != {"total_fe", "total_seconds", "prior_fe"}:
        raise SelectorError("BUDGET_NOT_COMPARABLE")
    remaining = routing.get("remaining_budget") or {}
    if (not positive_int(context["total_fe"]) or type(context["prior_fe"]) is not int
            or context["prior_fe"] != PROFILE_FE or not positive_int(remaining.get("objective_evaluations"))
            or context["total_fe"] - context["prior_fe"] != remaining["objective_evaluations"]
            or routing.get("hard_fe") is not True or not positive_number(context["total_seconds"])
            or not positive_number(remaining.get("compute_seconds"))):
        raise SelectorError("BUDGET_NOT_COMPARABLE")
    dimension = routing["evidence"]["variable_count"]
    sense, = routing["evidence"]["objective_senses"]
    record = profile["record"]
    if record.landscape_features.dimension != dimension or record.objective_sense != sense:
        raise SelectorError("PROFILE_STALE")
    scope = {"dimension": dimension, "total_fe": context["total_fe"], "profile_fe": context["prior_fe"],
             "remaining_fe": remaining["objective_evaluations"], "total_seconds": context["total_seconds"],
             "remaining_seconds": remaining["compute_seconds"], "environment_fingerprint": routing["environment_fingerprint"],
             "evaluator_version": record.evaluator_version, "objective_sense": sense}
    if not valid_scope(scope):
        raise SelectorError("BUDGET_NOT_COMPARABLE")
    return scope


def observe(data_dir, routing_decision, profile, *, settings=None, explicit_method=False,
            profile_reason=None, budget_context=None):
    """Record a shadow recommendation or an explicit abstention, with zero new FE.

    Settings may be frozen by the caller when a job was created. Historical
    reads never call this function. Model failures are non-operative refusals.
    """
    started = monotonic()
    routing = routing_decision
    base = {"schema_version": "selector_decision.v1", "mode": "observe", "status": "ABSTAINED", "reason_code": None,
            "routing_decision_ref": routing.get("ref"), "routing_decision_sha256": routing.get("sha256"),
            "job_id": routing.get("job_id"), "problem_ref": routing.get("problem_ref"),
            "problem_sha256": routing.get("problem_sha256"), "problem_revision": routing.get("problem_revision"),
            "profile_ref": None, "profile_sha256": None, "profile_record_sha256": None,
            "profile_status": profile_reason or "PROFILE_MISSING", "profile_reason": profile_reason,
            "policy_version": POLICY_VERSION, "policy_sha256": POLICY_SHA256,
            "model_version": None, "model_manifest_sha256": None, "model_data_kind": None, "training_sha256": None,
            "scope": None, "options": [], "neighbors": [], "ranking": [], "ties": [], "recommendation": None,
            "objective_evaluations": 0, "applied": False}

    def finish(reason=None, **extra):
        return {**base, "reason_code": reason, **extra, "inference_seconds": max(0.0, monotonic() - started)}

    try:
        current = load_settings(data_dir) if settings is None else SelectorSettings.model_validate(settings)
    except (ValueError, TypeError, OSError):
        return finish("SELECTOR_SETTINGS_INVALID")
    base.update(mode=current.mode, model_version=current.model_version, model_manifest_sha256=current.model_manifest_sha256)
    if current.mode == "off":
        return finish("SELECTOR_DISABLED", status="OFF")
    try:
        if (routing.get("schema_version") != "routing_decision.v1" or not routing.get("ref")
                or _record_hash(routing) != routing.get("sha256")):
            return finish("ROUTING_EVIDENCE_INVALID")
        cards = eligible_options(routing)
        base["options"] = [_option_view(option) for option in cards]
        saved, state = _profile(profile, routing, profile_reason)
        base.update(profile_status=state, profile_reason=None if saved else state)
        if saved:
            base.update(profile_ref=saved["profile_ref"], profile_sha256=saved["profile_sha256"],
                        profile_record_sha256=saved["record_sha256"])
        reason = _scope_reason(routing, explicit_method)
        if reason:
            return finish(reason)
        model = load_model(data_dir, current)
        base.update(model_version=model.version, model_manifest_sha256=model.manifest_sha256,
                    model_data_kind="observed", training_sha256=model.training_sha256)
        if saved is None:
            return finish(state)
        scope = _scope(routing, saved, budget_context)
        base["scope"] = scope
        result = score_product(model.groups, cards, scope, saved["features"], saved["record"].problem_math_hash)
        return finish(**result)
    except SelectorError as exc:
        return finish(exc.code)
    except (ValueError, OSError, TypeError, KeyError, ArithmeticError, AttributeError, RecursionError, UnicodeError):
        return finish("SELECTOR_EVIDENCE_UNAVAILABLE")
