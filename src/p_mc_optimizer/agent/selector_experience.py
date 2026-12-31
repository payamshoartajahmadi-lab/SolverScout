"""Job-local, read-only view over immutable P5/P6 observations and later outcomes."""
from datetime import datetime
from math import isfinite

from p_mc_optimizer.selector import _profile
from p_mc_optimizer.selector.product import sha256_valid

from . import selector_records as records, storage as db


SCHEMA = records.EXPERIENCE_SCHEMA
CARD = ("solver_id", "implementation_id", "config_id", "catalog_hash", "version",
        "parameters", "qualification_sha256", "certificate_hash", "evaluation_accounting")


def _require(ok, reason="EXPERIENCE_BINDING_MISMATCH"):
    if not ok:
        raise ValueError(reason)


def _card(option):
    return {k: option[k] for k in CARD if k in option} if option else None


def _clock(time):
    value = datetime.fromisoformat(time)
    _require(value.tzinfo is not None, "DECISION_TIME_INVALID")
    return value


def _context(conn, job, decision, route, order, issues):
    ctx = decision.get("experience_context")
    if not ctx or ctx.get("schema_version") != SCHEMA:
        issues.append("LEGACY_CONTEXT_MISSING")
        ctx = {}
    cutoff = ctx.get("cutoff")
    if cutoff:
        _require(order[route["ref"]][0] < order[decision["ref"]][0] and
                 _clock(order[route["ref"]][1]) <= _clock(cutoff) <= _clock(order[decision["ref"]][1]),
                 "DECISION_TIME_INVALID")
    else:
        issues.append("DECISION_TIME_MISSING")
    remaining = route.get("remaining_budget") or {}
    costs = {k: ctx.get(k) for k in ("total_fe", "total_seconds", "prior_fe", "prior_seconds")}
    costs.update(remaining_fe=remaining.get("objective_evaluations"), remaining_seconds=remaining.get("compute_seconds"))
    if not all(type(v) in ((int,) if k.endswith("_fe") else (float, int)) and isfinite(v) and v >= 0
               for k, v in costs.items()) or remaining.get("evaluation_coverage") != "complete":
        issues.append("DECISION_COST_UNKNOWN")
    elif (costs["total_fe"] != costs["prior_fe"] + costs["remaining_fe"]
          or costs["total_seconds"] < costs["prior_seconds"] + costs["remaining_seconds"]):
        issues.append("DECISION_COST_INCONSISTENT")
    environment = route.get("environment_fingerprint")
    if not sha256_valid(environment) or environment != route.get("frozen_environment_fingerprint"):
        issues.append("ENVIRONMENT_NOT_COMPARABLE")
    if not route.get("problem_ref"):
        issues.append("NO_FORMULATION")
    else:
        problem = db.get_ref(conn, job, route["problem_ref"], {"problem"})
        _require(order[problem["ref"]][0] < order[route["ref"]][0]
                 and problem["sha256"] == db.digest(problem["problem"]), "PROBLEM_CHANGED")
    profile = None
    if decision.get("profile_ref"):
        stored = db.get_ref(conn, job, decision["profile_ref"], {"configuration_profile"})
        _require(records._bound_profile(conn, job, route, decision)
                 and order[stored["ref"]][0] < order[decision["ref"]][0]
                 and (not cutoff or _clock(order[stored["ref"]][1]) <= _clock(cutoff)),
                 "PROFILE_OUTSIDE_CUTOFF")
        saved, _ = _profile(stored, route, decision.get("profile_reason"))
        if saved:
            model = saved["record"]
            profile = {"features": saved["features"], "profile_ref": stored["ref"],
                       "profile_sha256": model.sha256, "profile_record_sha256": stored["sha256"],
                       "problem_math_hash": model.problem_math_hash, "evaluator_version": model.evaluator_version,
                       "history_sha256": model.source.history_sha256,
                       "sample_fe": model.sample_evaluations + model.source.preflight_evaluations}
    if not profile:
        issues.append("PROFILE_UNAVAILABLE")
    elif costs["prior_fe"] != profile["sample_fe"]:
        issues.append("PRIOR_COST_NOT_PROFILE_ONLY")
    if route["decision"] != "dispatch":
        issues.append("P5_REJECTED" if route["decision"] == "rejected" else "DISCOVERY_ONLY")
    fields = ("problem_ref", "problem_revision", "problem_sha256", "family", "invocation_id",
              "environment_fingerprint", "routing_decision_ref", "routing_decision_sha256",
              "p5_policy_version", "policy_version", "policy_sha256", "model_manifest_sha256",
              "model_data_kind", "model_version", "hard_fe", "status", "reason_code", "mode", "applied")
    return {**{k: decision.get(k) for k in fields}, "stage": route["decision"], "cutoff": cutoff,
            "cost": costs, "profile": profile, "eligible": [_card(c) for c in route["eligible"]],
            "recommendation": _card(decision.get("recommendation")), "p5_proposed": _card(route.get("proposed"))}


def _checked_outcome(conn, job, decision, linked, order):
    """Resolve the original job's records again. Never accept a similarly named reference."""
    original = db.get_ref(conn, job, linked["routing_outcome_ref"], {"routing_outcome"})
    phase = original["phase"]
    _require(records._intact(original) and records._intact(linked)
             and original["job_id"] == linked["job_id"] == job
             and original["decision_ref"] == decision["routing_decision_ref"]
             and original["decision_sha256"] == decision["routing_decision_sha256"]
             and original["problem_ref"] == decision["problem_ref"]
             and original["problem_sha256"] == decision["problem_sha256"]
             and order[decision["ref"]][0] < order[original["ref"]][0] < order[linked["ref"]][0]
             and phase in {"dispatch", "verification"})
    expected = records._linked_outcome(conn, job, decision, original)
    _require(db.digest(expected) == linked["sha256"] and expected["status"] != "binding_mismatch")
    if phase == "dispatch":
        _require(original["invocation_id"] == decision["invocation_id"])
    return original


def _execution(conn, job, decision, route, outcomes, order, issues, job_status):
    dispatch = [r for r in outcomes if r["phase"] == "dispatch"]
    if not dispatch:
        _require(not outcomes)
        status = "cancelled" if job_status in {"cancelled", "canceled"} else "no_dispatch"
        if route["decision"] == "dispatch":
            issues.append("CANCELLED" if status == "cancelled" else "OUTCOME_MISSING")
        return {"status": status, "checks": []}

    _require(len(dispatch) == 1)
    entry = dispatch[0]
    evidence = _checked_outcome(conn, job, decision, entry, order)
    item = {"status": entry["status"], "error_code": entry.get("error_code"), "usage": entry["usage"],
            "outcome_ref": entry["ref"], "outcome_sha256": entry["sha256"], "checks": []}
    if not entry.get("run_ref"):
        _require(len(outcomes) == 1)
        issues.append("NO_BOUND_RUN" if item["status"] == "succeeded" else "DISPATCH_UNSUCCESSFUL")
        return item
    run = records._saved_run(conn, job, evidence)
    ref = run["ref"]
    _require(order[decision["ref"]][0] < order[ref][0] < order[entry["ref"]][0]
             and run["invocation_id"] == decision["invocation_id"])
    card = _card(dict(run, version=run.get("solver_version")))
    item.update(run_ref=ref, run_sha256=run["sha256"], actual=card, seed=run.get("seed"))
    if item["status"] != "succeeded" or run.get("status") != "succeeded":
        issues.append("DISPATCH_UNSUCCESSFUL")
    if run.get("runtime_fingerprint") != route.get("environment_fingerprint"):
        issues.append("RUNTIME_ENVIRONMENT_MISMATCH")
    if run.get("trusted") is not True:
        issues.append("RUN_NOT_TRUSTED")
    if not card.get("config_id"):
        issues.append("OUTSIDE_CATALOG")
    else:
        matches = [c for c in route["eligible"] if records._identity(c) == records._identity(card)]
        _require(len(matches) == 1 and records._identity(route.get("proposed")) == records._identity(card)
                 and matches[0].get("version") == card["version"], "CONFIGURATION_MISMATCH")
        match = matches[0]
        card.update(records._projection(run, ("base_config_id", "effective_config_id", "runtime_fingerprint")))
        if any(run.get(key) != card["config_id"] for key in ("base_config_id", "effective_config_id")):
            issues.append("EFFECTIVE_CONFIGURATION_UNCONFIRMED")
        if (match.get("configuration_status") != "qualified" or not sha256_valid(card.get("qualification_sha256"))
                or match.get("qualification_sha256") != card.get("qualification_sha256")
                or db.digest(card.get("parameters")) != db.digest(match.get("parameters"))
                or match.get("certificate_hash") != card.get("certificate_hash")):
            issues.append("QUALIFICATION_OR_PARAMETERS_UNCONFIRMED")
    for linked in outcomes:
        if linked is entry:
            continue
        check_record = _checked_outcome(conn, job, decision, linked, order)
        verification = records._saved_verification(conn, job, check_record, run)
        _require(verification and linked["dispatch_outcome_ref"] == entry["ref"]
                 and linked["run_ref"] == ref and linked["run_sha256"] == run["sha256"]
                 and order[entry["ref"]][0] < order[verification["ref"]][0] < order[linked["ref"]][0]
                 and len(verification["candidate_refs"]) == len(verification["candidates"])
                 and verification["target_ref"] in {ref, *run["candidate_refs"]}
                 and linked["checks"] and linked["verification_status"] == verification["verification_status"],
                 "VERIFICATION_MISMATCH")
        for check in linked["checks"]:
            candidate = db.get_ref(conn, job, check["candidate_ref"], {"candidate"})
            raw = verification["candidates"][verification["candidate_refs"].index(candidate["ref"])]
            _require(candidate["invocation_id"] == run["invocation_id"] and candidate.get("run_ref", ref) == ref
                     and candidate.get("problem_sha256", decision["problem_sha256"]) == decision["problem_sha256"]
                     and raw.get("values", candidate["values"]) == candidate["values"]
                     and (verification["target_ref"] == ref or verification["target_ref"] == candidate["ref"]),
                     "VERIFICATION_MISMATCH")
            values = check.get("objective_values") or []
            # verified_feasible is the worker contract. Reject contradictory optional flags.
            if (linked["status"] != "succeeded" or linked["verification_status"] != "verified_feasible"
                    or check.get("status") != "verified_feasible"
                    or ("feasible" in check and check["feasible"] is not True)
                    or len(values) != 1 or not records._finite(values[0])):
                issues.append("NOT_VERIFIED_FEASIBLE")
            item["checks"].append({"verification_ref": verification["ref"],
                                   "verification_sha256": verification["sha256"], "usage": linked["usage"],
                                   **records._projection(check, ("candidate_ref", "candidate_sha256", "status",
                                                                  "objective_values", "verification_level"))})
    if not item["checks"]:
        issues.append("VERIFICATION_MISSING")
    return item


def experience_view(conn, job_id, *, snapshot_status=None):
    """One view per job, one row per decision, never update historical references."""
    job_status = snapshot_status or db.get_job(conn, job_id)["status"]
    selector = records.selector_decisions(conn, job_id)
    order = {ref: (index, time) for ref, index, time in conn.execute(
        "SELECT ref,rowid,created FROM agent_refs WHERE job=?", (job_id,))}
    rows = []
    for decision in selector["decisions"]:
        issues = []
        row = {"decision_ref": decision["ref"], "decision_sha256": decision["sha256"],
               "before": None, "outcome": None, "exclusions": issues}
        try:
            _require(records._intact(decision) and decision["job_id"] == job_id and decision["applied"] is False)
            route = records._routing_ref(conn, job_id, decision["routing_decision_ref"])
            _require(route["sha256"] == decision["routing_decision_sha256"]
                     and route["policy_version"] == decision["p5_policy_version"]
                     and all(route[k] == decision[k] for k in (
                         "problem_ref", "problem_revision", "problem_sha256", "invocation_id",
                         "environment_fingerprint", "family", "remaining_budget", "hard_fe")))
            row["before"] = _context(conn, job_id, decision, route, order, issues)
            row["before_sha256"] = db.digest(row["before"])
            linked = [x for x in selector["outcomes"] if x.get("decision_ref") == decision["ref"]]
            row["outcome"] = _execution(conn, job_id, decision, route, linked, order, issues, job_status)
        except (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError) as error:
            # A damaged optional observation must neither hide the report nor lend an unbound value to it.
            code = str(error)
            issues.append(code if code in {"PROFILE_OUTSIDE_CUTOFF", "CONFIGURATION_MISMATCH",
                                          "DECISION_TIME_INVALID", "PROBLEM_CHANGED", "VERIFICATION_MISMATCH"}
                          else "EXPERIENCE_BINDING_MISMATCH")
        if job_status in {"cancelled", "interrupted"} and "CANCELLED" not in issues:
            issues.append("CANCELLED" if job_status == "cancelled" else "INTERRUPTED")
        row["sha256"] = db.digest(row)
        rows.append(row)
    result = {"schema_version": SCHEMA, "scope": "job_only", "job_id": job_id,
              "job_status": job_status, "training_allowed": False, "rows": rows}
    return dict(result, sha256=db.digest(result))
