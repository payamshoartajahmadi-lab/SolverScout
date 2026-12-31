"""Immutable observation-mode selector evidence and its P5 execution links."""

import json
from math import isfinite
import re

from . import storage as db


SELECTOR_SCHEMA = "selector_decision.v1"
SELECTOR_OUTCOME_SCHEMA = "selector_outcome.v1"
EXPERIENCE_SCHEMA = "selector_experience.v1"
SELECTOR_KINDS = {"selector_decision", "selector_outcome"}


def _payload(record):
    return {key: value for key, value in record.items() if key not in {"ref", "kind", "sha256"}}


def _intact(record):
    return db.digest(_payload(record)) == record["sha256"]


def _projection(record, fields):
    return {key: record[key] for key in fields if key in record}


_CARD_ID = ("solver_id", "implementation_id", "config_id", "catalog_hash")
_CARD_FIELDS = (*_CARD_ID, "version", "evaluation_accounting")


def _option(card):
    return _projection(card, _CARD_FIELDS) if isinstance(card, dict) else None


def _identity(card):
    return tuple(card.get(key) for key in _CARD_ID) if isinstance(card, dict) else None


def _routing_ref(conn, job_id, routing_ref):
    identity = routing_ref["ref"] if isinstance(routing_ref, dict) else routing_ref
    routing = db.get_ref(conn, job_id, identity, {"routing_decision"})
    if (routing.get("schema_version") != "routing_decision.v1"
            or routing.get("job_id") != job_id or not _intact(routing)
            or isinstance(routing_ref, dict) and routing_ref.get("sha256", routing["sha256"]) != routing["sha256"]):
        raise db.RefError("SELECTOR_ROUTING_EVIDENCE_INVALID", "هویت تصمیم پیش از حل P5 قابل تأیید نیست.")
    if routing.get("problem_ref"):
        problem = db.get_ref(conn, job_id, routing["problem_ref"], {"problem"})
        if (routing["problem_sha256"] != problem["sha256"]
                or routing["problem_revision"] != problem.get("revision")):
            raise db.RefError("SELECTOR_ROUTING_EVIDENCE_INVALID", "تصمیم P5 به صورت‌بندی دیگری مربوط است.")
    return routing


def _finite(value):
    return type(value) in (float, int) and isfinite(value)


def _opaque(value):
    return isinstance(value, str) and re.fullmatch(r"[a-zA-Z0-9._:|+-]{1,256}", value) is not None


def _hash(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _bound_profile(conn, job_id, routing, observation):
    try:
        record = db.get_ref(conn, job_id, observation["profile_ref"], {"configuration_profile"})
        profile = record["configuration_profile"]
        source = profile["source"]
    except (db.RefError, KeyError, TypeError):
        return False
    return (_intact(record) and observation["profile_record_sha256"] == record["sha256"]
            and observation["profile_sha256"] == profile["sha256"]
            and db.digest({key: value for key, value in profile.items() if key != "sha256"}) == profile["sha256"]
            and (observation.get("scope") is None
                 or profile.get("evaluator_version") == observation["scope"].get("evaluator_version"))
            and profile.get("profile_ref") == record["ref"]
            and source.get("job_id") == job_id
            and source.get("problem_ref") == routing["problem_ref"]
            and source.get("problem_revision") == routing["problem_revision"]
            and source.get("problem_sha256") == routing["problem_sha256"])


def _scored_option(row, eligible):
    if (not isinstance(row, dict) or _identity(row) not in eligible
            or row.get("version") != eligible[_identity(row)]
            or row.get("status") not in {"SCORED", "NO_HISTORY", "NOT_COMPARABLE"}):
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    score, support = row.get("score"), row.get("support_count")
    if type(support) is not int or support < 0:
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    exact = row.get("score_exact")
    if exact is not None and (not isinstance(exact, str) or re.fullmatch(r"[+-]?[0-9]+(?:/[1-9][0-9]*|\.[0-9]+)?", exact) is None):
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    if row["status"] == "SCORED" and not _finite(score):
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    if row["status"] != "SCORED" and (score is not None or exact is not None):
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    return _projection(row, (*_CARD_FIELDS, "status", "score", "score_exact", "support_count"))


def _neighbor(row):
    if (not isinstance(row, dict) or not _opaque(row.get("instance_id"))
            or not _hash(row.get("problem_math_hash"))
            or not _finite(row.get("distance_squared")) or row["distance_squared"] < 0
            or not isinstance(row.get("source_refs"), list) or not all(_opaque(ref) for ref in row["source_refs"])):
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    return _projection(row, ("instance_id", "problem_math_hash", "distance_squared", "source_refs"))


_SCOPE_FIELDS = (
    "dimension", "total_fe", "profile_fe", "remaining_fe", "total_seconds", "remaining_seconds",
    "environment_fingerprint", "evaluator_version", "objective_sense",
)


def _safe_observation(conn, job_id, routing, observation):
    """Project only the inference contract, never raw request/model fields."""
    if not isinstance(observation, dict):
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    expected = {
        "schema_version": SELECTOR_SCHEMA, "job_id": job_id,
        "routing_decision_ref": routing["ref"], "routing_decision_sha256": routing["sha256"],
        "problem_ref": routing["problem_ref"], "problem_sha256": routing["problem_sha256"],
        "problem_revision": routing["problem_revision"], "applied": False, "objective_evaluations": 0,
    }
    if any(key not in observation or observation[key] != value for key, value in expected.items()):
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    if observation["applied"] is not False or type(observation["objective_evaluations"]) is not int:
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    mode, status = observation.get("mode"), observation.get("status")
    if (mode not in {"off", "observe"} or status not in {"OFF", "ABSTAINED", "OBSERVED"}
            or (mode == "off") != (status == "OFF")):
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    if observation.get("reason_code") is not None and not _opaque(observation["reason_code"]):
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    if not _finite(observation.get("inference_seconds")) or observation["inference_seconds"] < 0:
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    if "observation_seconds" in observation and (
            not _finite(observation["observation_seconds"]) or observation["observation_seconds"] < 0):
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    if not _hash(observation.get("policy_sha256")) or not _opaque(observation.get("policy_version")):
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    for key in ("policy_sha256", "model_manifest_sha256", "training_sha256", "profile_sha256", "profile_record_sha256"):
        if observation.get(key) is not None and not _hash(observation[key]):
            raise ValueError("SELECTOR_EVIDENCE_INVALID")
    for key in ("policy_version", "model_version", "profile_ref", "profile_status", "profile_reason", "model_data_kind"):
        if observation.get(key) is not None and not _opaque(observation[key]):
            raise ValueError("SELECTOR_EVIDENCE_INVALID")
    scope = observation.get("scope")
    if scope is not None:
        if not isinstance(scope, dict):
            raise ValueError("SELECTOR_EVIDENCE_INVALID")
        scope = _projection(scope, _SCOPE_FIELDS)
        for key, value in scope.items():
            if value is not None and not (_opaque(value) if key in {
                    "environment_fingerprint", "evaluator_version", "objective_sense"} else _finite(value)):
                raise ValueError("SELECTOR_EVIDENCE_INVALID")
    eligible = {_identity(card): card.get("version") for card in routing.get("eligible", []) if card.get("config_id")}
    options = [_scored_option(row, eligible) for row in observation.get("options", [])]
    ranking = [_scored_option(row, eligible) for row in observation.get("ranking", [])]
    ties = [_scored_option(row, eligible) for row in observation.get("ties", [])]
    recommendation = (_scored_option(observation["recommendation"], eligible)
                      if observation.get("recommendation") is not None else None)
    neighbors = [_neighbor(row) for row in observation.get("neighbors", [])]
    profile_fields = ("profile_ref", "profile_sha256", "profile_record_sha256")
    bound = _bound_profile(conn, job_id, routing, observation) if observation.get("profile_ref") else False
    if any(observation.get(key) is not None for key in profile_fields) and not bound:
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    if status == "OBSERVED":
        remaining, structural = routing.get("remaining_budget") or {}, routing.get("evidence") or {}
        if (not scope or set(scope) != set(_SCOPE_FIELDS)
                or scope["remaining_fe"] != remaining.get("objective_evaluations")
                or scope["remaining_seconds"] != remaining.get("compute_seconds")
                or scope["environment_fingerprint"] != routing.get("environment_fingerprint")
                or scope["dimension"] != structural.get("variable_count")
                or [scope["objective_sense"]] != structural.get("objective_senses")
                or scope["total_fe"] != scope["profile_fe"] + scope["remaining_fe"]
                or not _hash(observation.get("model_manifest_sha256"))
                or not _hash(observation.get("training_sha256")) or not _opaque(observation.get("model_version"))):
            raise ValueError("SELECTOR_EVIDENCE_INVALID")
        if (recommendation is None or recommendation["status"] != "SCORED"
                or len(ranking) < 2 or recommendation != ranking[0] or recommendation not in options
                or len({_identity(row) for row in options}) != len(options)
                or any(row not in options or row["status"] != "SCORED" or row["support_count"] < 3 for row in ranking)
                or any(row not in ranking for row in ties)
                or observation.get("model_data_kind") not in {"observed", "synthetic_contract"}
                or observation.get("profile_status") != "AVAILABLE"
                or len(neighbors) != 3 or len({row["problem_math_hash"] for row in neighbors}) != 3
                or not bound):
            raise ValueError("SELECTOR_EVIDENCE_INVALID")
    elif recommendation is not None:
        raise ValueError("SELECTOR_EVIDENCE_INVALID")
    return {
        **_projection(observation, (
            "mode", "status", "reason_code", "policy_version", "policy_sha256", "model_version",
            "model_data_kind", "model_manifest_sha256", "training_sha256", "profile_ref", "profile_sha256",
            "profile_record_sha256", "profile_status", "profile_reason", "inference_seconds", "observation_seconds",
            "objective_evaluations", "applied",
        )),
        "scope": scope, "options": options, "ranking": ranking, "ties": ties,
        "recommendation": recommendation, "neighbors": neighbors,
    }


def _invalid_observation(observation):
    """Corrupt optional evidence must not change the P5 solve path."""
    value = observation if isinstance(observation, dict) else {}
    return {
        "mode": "observe", "status": "ABSTAINED", "reason_code": "SELECTOR_EVIDENCE_INVALID",
        "policy_version": value.get("policy_version") if _opaque(value.get("policy_version")) else None,
        "policy_sha256": value.get("policy_sha256") if _hash(value.get("policy_sha256")) else None,
        "inference_seconds": value.get("inference_seconds") if _finite(value.get("inference_seconds"))
        and value["inference_seconds"] >= 0 else None,
        "observation_seconds": value.get("observation_seconds") if _finite(value.get("observation_seconds"))
        and value["observation_seconds"] >= 0 else None,
        "objective_evaluations": 0 if type(value.get("objective_evaluations")) is int and value["objective_evaluations"] == 0 else None,
        "applied": False, "scope": None, "options": [], "ranking": [], "ties": [],
        "recommendation": None, "neighbors": [],
    }


def capture_context(conn, job):
    """Freeze actual cost before dispatch. A per-tool time limit isn't elapsed time."""
    seconds = 0.0
    fe = 0
    for result, in conn.execute("SELECT result FROM agent_invocations WHERE job=? AND result IS NOT NULL",
                                (job["job_id"],)):
        usage = json.loads(result).get("usage", {})
        elapsed = usage.get("compute_seconds")
        count = usage.get("objective_evaluations")
        accounting = usage.get("evaluation_accounting")
        if type(elapsed) not in (int, float) or not isfinite(elapsed) or elapsed < 0:
            seconds = None
        elif seconds is not None:
            seconds += elapsed
        if accounting == "not_applicable" and count is None:
            continue
        if accounting not in {"not_applicable", "metered"} or type(count) is not int or count < 0:
            fe = None
        elif fe is not None:
            fe += count
    budget = job.get("budget") or {}
    return {"schema_version": EXPERIENCE_SCHEMA, "cutoff": db.utc_now(),
            "total_fe": budget.get("objective_evaluations"), "total_seconds": budget.get("compute_seconds"),
            "prior_fe": fe, "prior_seconds": None if job.get("unknown_compute_seconds_charged") else seconds}


def record_decision(conn, job, routing_ref, *, observation, experience_context=None):
    """Save a selector observation against one intact pre-computation P5 decision."""
    identity = job["job_id"]
    routing = _routing_ref(conn, identity, routing_ref)
    previous = next((row for row in db.refs(conn, identity, "selector_decision")
                     if row.get("routing_decision_ref") == routing["ref"]), None)
    if previous:
        if not _intact(previous) or previous["routing_decision_sha256"] != routing["sha256"]:
            raise db.RefError("SELECTOR_EVIDENCE_INVALID", "رکورد مشاهده با تصمیم P5 یکسان نیست.")
        return previous["ref"]
    if any(row.get("decision_ref") == routing["ref"] for row in db.refs(conn, identity, "routing_outcome")):
        raise db.RefError("SELECTOR_OBSERVATION_TOO_LATE", "مشاهدهٔ انتخاب‌گر باید پیش از ثبت نتیجه انجام شود.")
    if routing.get("invocation_id") and any(
        row.get("invocation_id") == routing["invocation_id"] for row in db.refs(conn, identity, "run")
    ):
        raise db.RefError("SELECTOR_OBSERVATION_TOO_LATE", "اجرای این تصمیم از پیش ثبت شده است.")

    try:
        evidence = _safe_observation(conn, identity, routing, observation)
    except (TypeError, ValueError, KeyError, OverflowError):
        evidence = _invalid_observation(observation)

    payload = {
        **evidence,
        "experience_context": experience_context if experience_context is not None else capture_context(conn, job),
        "schema_version": SELECTOR_SCHEMA,
        "job_id": identity,
        "routing_decision_ref": routing["ref"],
        "routing_decision_sha256": routing["sha256"],
        "p5_policy_version": routing["policy_version"],
        "invocation_id": routing.get("invocation_id"),
        "problem_ref": routing.get("problem_ref"),
        "problem_revision": routing.get("problem_revision"),
        "problem_sha256": routing.get("problem_sha256"),
        "environment_fingerprint": routing.get("environment_fingerprint"),
        "routing_requirement": routing.get("routing_requirement"),
        "family": routing.get("family"),
        "remaining_budget": routing.get("remaining_budget"),
        "hard_fe": routing.get("hard_fe"),
        "eligible_options": [_option(card) for card in routing.get("eligible", [])],
        "excluded_options": [_option(card) for card in routing.get("excluded", [])],
        "p5_proposed": _option(routing.get("proposed")),
    }
    return db.add_ref(conn, identity, "selector_decision", payload)


def _saved_run(conn, job_id, routing_outcome):
    ref = routing_outcome.get("run_ref")
    if not ref:
        return None
    run = db.get_ref(conn, job_id, ref, {"run"})
    if (not _intact(run) or run.get("problem_ref") != routing_outcome.get("problem_ref")
            or run.get("problem_sha256", routing_outcome["problem_sha256"]) != routing_outcome["problem_sha256"]
            or routing_outcome.get("phase") == "dispatch" and (
                run["sha256"] != routing_outcome.get("run_sha256")
                or run.get("invocation_id") != routing_outcome["invocation_id"])):
        raise db.RefError("SELECTOR_OUTCOME_BINDING_MISMATCH", "ارجاع اجرای ثبت‌شده با مشاهده یکسان نیست.")
    return run


def _saved_verification(conn, job_id, routing_outcome, run):
    ref = routing_outcome.get("verification_ref")
    if not ref:
        return None
    verification = db.get_ref(conn, job_id, ref, {"verification"})
    if (run is None or not _intact(verification) or verification["sha256"] != routing_outcome.get("verification_sha256")
            or verification.get("invocation_id") != routing_outcome["invocation_id"]
            or verification.get("problem_ref") != routing_outcome.get("problem_ref")
            or verification.get("problem_sha256", routing_outcome["problem_sha256"]) != routing_outcome["problem_sha256"]):
        raise db.RefError("SELECTOR_OUTCOME_BINDING_MISMATCH", "ارجاع بررسی ثبت‌شده با مشاهده یکسان نیست.")
    return verification


def _verification_checks(conn, job_id, routing_outcome, run, verification):
    checked = []
    actual = {ref: row for ref, row in zip(verification.get("candidate_refs") or (),
                                           verification.get("candidates") or ())}
    for row in routing_outcome.get("checks") or ():
        ref = row["candidate_ref"]
        if ref not in run.get("candidate_refs", ()) or ref not in actual:
            raise db.RefError("SELECTOR_OUTCOME_BINDING_MISMATCH", "بررسی به نامزد اجرای مشاهده‌شده مربوط نیست.")
        candidate = db.get_ref(conn, job_id, ref, {"candidate"})
        actual_check = actual[ref]
        if (not _intact(candidate) or row["candidate_sha256"] != candidate["sha256"]
                or actual_check.get("candidate_sha256", candidate["sha256"]) != candidate["sha256"]
                or actual_check.get("candidate_ref", ref) != ref
                or candidate.get("problem_ref") != routing_outcome.get("problem_ref")):
            raise db.RefError("SELECTOR_OUTCOME_BINDING_MISMATCH", "هویت نامزد بررسی‌شده تغییر کرده است.")
        checked.append({"candidate_ref": ref, "candidate_sha256": candidate["sha256"],
                        **_projection(actual_check, ("validation_status", "status", "verification_level",
                                                      "feasible", "objective_values", "optimality_evidence"))})
    return checked


def _linked_outcome(conn, job_id, decision, routing_outcome):
    payload = {
        "schema_version": SELECTOR_OUTCOME_SCHEMA,
        "job_id": job_id,
        "decision_ref": decision["ref"],
        "decision_sha256": decision["sha256"],
        "routing_decision_ref": decision["routing_decision_ref"],
        "routing_decision_sha256": decision["routing_decision_sha256"],
        "routing_outcome_ref": routing_outcome["ref"],
        "routing_outcome_sha256": routing_outcome["sha256"],
        "problem_ref": decision["problem_ref"],
        "problem_sha256": decision["problem_sha256"],
        "invocation_id": routing_outcome["invocation_id"],
        "phase": routing_outcome["phase"],
        "status": routing_outcome["status"],
        "error_code": routing_outcome.get("error_code"),
        "usage": _projection(routing_outcome.get("usage") or {},
                             ("compute_seconds", "elapsed_seconds", "objective_evaluations",
                              "evaluation_accounting", "observed_evaluator_calls")),
    }
    try:
        run = _saved_run(conn, job_id, routing_outcome)
        if run:
            payload.update(run_ref=run["ref"], run_sha256=run["sha256"],
                           actual=_projection(run, (*_CARD_ID, "solver_version", "backend_status",
                                                    "optimality_status", "reported_objective_values")),
                           candidate_refs=run.get("candidate_refs", []))
        verification = _saved_verification(conn, job_id, routing_outcome, run)
        if verification:
            dispatched = next((row for row in db.refs(conn, job_id, "selector_outcome")
                               if row.get("phase") == "dispatch" and row.get("decision_ref") == decision["ref"]
                               and row.get("decision_sha256") == decision["sha256"] and _intact(row)
                               and row.get("run_ref") == run["ref"] and row.get("run_sha256") == run["sha256"]), None)
            if dispatched is None:
                raise db.RefError("SELECTOR_OUTCOME_BINDING_MISMATCH", "اعزام پیوندخورده به بررسی پیدا نشد.")
            payload.update(dispatch_outcome_ref=dispatched["ref"], dispatch_outcome_sha256=dispatched["sha256"],
                           verification_ref=verification["ref"], verification_sha256=verification["sha256"],
                           verification_status=routing_outcome.get("verification_status"),
                           checks=_verification_checks(conn, job_id, routing_outcome, run, verification))
    except db.RefError:
        # Keep the broken binding visible without borrowing any unbound values.
        for key in ("run_ref", "run_sha256", "actual", "candidate_refs", "verification_ref",
                    "verification_sha256", "verification_status", "checks", "dispatch_outcome_ref",
                    "dispatch_outcome_sha256"):
            payload.pop(key, None)
        payload.update(status="binding_mismatch", error_code="SELECTOR_OUTCOME_BINDING_MISMATCH")
    if payload.get("actual") is not None and decision.get("recommendation") is not None:
        payload["recommendation_matches_execution"] = _identity(payload["actual"]) == _identity(decision["recommendation"])
        if not payload["recommendation_matches_execution"]:
            payload["difference_reason"] = "OBSERVATION_MODE_P5_ROUTE_PRESERVED"
    return payload


def record_outcomes(conn, job_id, invocation_id):
    """Join P5 results already persisted for the same invocation; never solve/reselect."""
    decisions = db.refs(conn, job_id, "selector_decision")
    if not decisions:
        return []
    previous = {row["routing_outcome_ref"]: row["ref"] for row in db.refs(conn, job_id, "selector_outcome")}
    added = []
    for outcome in db.refs(conn, job_id, "routing_outcome"):
        if outcome.get("invocation_id") != invocation_id:
            continue
        if outcome["ref"] in previous:
            added.append(previous[outcome["ref"]])
            continue
        if not _intact(outcome):
            continue
        decision = next((row for row in decisions if (
            row["routing_decision_ref"] == outcome.get("decision_ref")
            and row["routing_decision_sha256"] == outcome.get("decision_sha256")
            and row["problem_ref"] == outcome.get("problem_ref")
            and row["problem_sha256"] == outcome.get("problem_sha256")
            and _intact(row))), None)
        if decision:
            payload = _linked_outcome(conn, job_id, decision, outcome)
            added.append(db.add_ref(conn, job_id, "selector_outcome", payload))
    return added


def selector_decisions(conn, job_id):
    """Read the historical snapshot without loading the training model or profile."""
    return {"schema_version": SELECTOR_SCHEMA,
            "decisions": db.refs(conn, job_id, "selector_decision"),
            "outcomes": db.refs(conn, job_id, "selector_outcome")}
