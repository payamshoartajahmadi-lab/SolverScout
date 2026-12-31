"""Explicit one-job research projection. No history scan, file writes or training."""

from p_mc_optimizer.selector.knn import FEATURES
from p_mc_optimizer.selector.product import features_valid, sha256_valid

from . import storage as db
from .selector_experience import experience_view


PURPOSE = "offline_selector_research"
FIELDS = ("decision_sha256", "problem_sha256", "math_sha256", "features", "profile_sha256",
          "cutoff", "budget", "policy_sha256", "environment_fingerprint", "eligible_option_hashes",
          "recommendation_hash", "p5_choice_hash", "execution_hash", "config_id", "catalog_hash",
          "verification_sha256", "verified_value", "run_fe", "verification_fe", "seed")


def _identity(option):
    if not option:
        return None
    return db.digest([option.get(key) for key in ("solver_id", "implementation_id", "config_id",
                                                   "catalog_hash", "version")])


def _project(record):
    """Fixed scalar types only. Even metadata on a nested card must not cross this boundary."""
    before, outcome = record["before"], record["outcome"]
    profile = before["profile"]
    check, = outcome["checks"]
    value, = check["objective_values"]
    if not features_valid(profile["features"]):
        raise ValueError("Invalid features")
    run_count = outcome["usage"]["objective_evaluations"]
    check_count = check["usage"]["objective_evaluations"]
    if (outcome["usage"]["evaluation_accounting"] != "metered"
            or check["usage"]["evaluation_accounting"] != "metered"
            or any(type(n) is not int or n <= 0 for n in (run_count, check_count))
            or run_count + check_count > before["cost"]["remaining_fe"]
            or type(outcome["seed"]) is not int):
        raise ValueError("Invalid outcome accounting")
    actual = outcome["actual"]
    hashes = {"decision_sha256": record["decision_sha256"], "problem_sha256": before["problem_sha256"],
              "math_sha256": profile["problem_math_hash"], "profile_sha256": profile["profile_sha256"],
              "policy_sha256": before["policy_sha256"], "environment_fingerprint": before["environment_fingerprint"],
              "config_id": actual["config_id"], "catalog_hash": actual["catalog_hash"],
              "verification_sha256": check["verification_sha256"]}
    if not all(sha256_valid(v) for v in hashes.values()):
        raise ValueError("Invalid provenance")
    projected = dict(hashes, features={k: profile["features"][k] for k in FEATURES},
                     cutoff=before["cutoff"], budget={key: before["cost"][key] for key in (
                         "total_fe", "prior_fe", "remaining_fe", "total_seconds", "prior_seconds", "remaining_seconds")},
                     eligible_option_hashes=[_identity(card) for card in before["eligible"]],
                     recommendation_hash=_identity(before["recommendation"]),
                     p5_choice_hash=_identity(before["p5_proposed"]), execution_hash=_identity(actual),
                     verified_value=value, run_fe=run_count, verification_fe=check_count, seed=outcome["seed"])
    return {key: projected[key] for key in FIELDS}


def research_projection(conn, job_id, permission=None):
    """Export consent never authorizes learning. The local caller supplies the owner's
    approval for a particular view, job, purpose, decision subset and fixed field list.
    This does not authenticate third parties or override P4 research authorization.
    """
    view = experience_view(conn, job_id)
    snapshot = db.get_job(conn, job_id).get("report") or {}
    identity = snapshot.get("facts", {}).get("identity", {})
    synthetic = (identity.get("execution_mode") == "offline_fixture" or any(
        (row["before"] or {}).get("model_data_kind") == "synthetic_contract" for row in view["rows"]))
    manifest = {"schema_version": "selector_projection.v1", "source": "synthetic_contract" if synthetic else "job_local",
                "job_sha256": db.digest(job_id), "view_sha256": view["sha256"], "purpose": PURPOSE,
                "fields": list(FIELDS), "permission": "DENIED", "training_rows": 0, "training_allowed": False}
    selected = permission.get("decision_refs") if isinstance(permission, dict) else None
    known = {row["decision_ref"] for row in view["rows"]}
    output, excluded = [], []
    if (isinstance(selected, list) and selected and all(isinstance(s, str) for s in selected)
            and len(set(selected)) == len(selected) and set(selected) <= known
            and permission.get("approved") is True
            and permission == {"approved": True, "purpose": PURPOSE, "job_id": job_id,
                               "view_sha256": view["sha256"], "fields": list(FIELDS), "decision_refs": selected}):
        manifest.update(permission="GRANTED_FOR_EXPORT_ONLY", authorization_sha256=db.digest(permission),
                        permitted_decisions=[db.digest(ref) for ref in selected])
        for record in view["rows"]:
            if record["decision_ref"] not in selected:
                continue
            reasons = record["exclusions"]
            if not reasons:
                try:
                    output.append(_project(record))
                    continue
                except (KeyError, ValueError, TypeError, ArithmeticError):
                    reasons = ["INCOMPLETE_EXPORT_EVIDENCE"]
            excluded.append({"ref_sha256": db.digest(record["decision_ref"]), "reasons": reasons})
    else:
        excluded.append({"reasons": ["JOB_EXPORT_NOT_AUTHORIZED"]})
    manifest.update(rows=len(output), rows_sha256=db.digest(output), exclusions=excluded)
    return {"manifest": dict(manifest, sha256=db.digest(manifest)), "rows": output}
