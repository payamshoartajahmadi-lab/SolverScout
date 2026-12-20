"""Record an optional, read-only shadow observation around the existing P5 route."""

import json
import logging
from time import monotonic

from . import configuration_profile as ela
from . import routing_records, storage as db

LOG = logging.getLogger(__name__)


def freeze_settings(data_dir):
    """New jobs freeze local observation settings. Corrupt settings cannot stop P5."""
    from p_mc_optimizer.selector import load_settings

    try:
        return {"settings": load_settings(data_dir).model_dump(mode="json"), "error": None}
    except (ValueError, OSError, TypeError, RuntimeError):
        return {"settings": {"mode": "observe"}, "error": "SELECTOR_SETTINGS_INVALID"}


def _profile(conn, job, route, verify_file):
    ref = route.get("problem_ref")
    if not ref:
        return None, "PROFILE_MISSING"
    try:
        record = ela.current_record(conn, job, ref)
        if record is None:
            old = db.refs(conn, job["job_id"], "configuration_profile")
            return None, "PROFILE_STALE" if old else "PROFILE_MISSING"
        _, revision = ela._active_problem(conn, job, ref)
        ticket = job.get("profile_sampling") or {}
        ela._verify_saved(conn, job, revision, record, ticket, verify_file)
        profile = record["configuration_profile"]
        stages = record["sample_stages"]
        if (ticket.get("known_started") != ela.PROFILE_FE
                or record["brief"].get("historical_objective_evaluations") != ela.PROFILE_FE
                or [(stage["phase"], stage["known_started"]) for stage in stages] !=
                [("preflight", ela.PREFLIGHT_EVALUATIONS), ("profile", ela.PROFILE_EVALUATIONS)]
                or not all(stage["history_complete"] is True for stage in stages)
                or profile.get("sample_evaluations") != ela.PROFILE_FE - profile["source"]["preflight_evaluations"]):
            return None, "PROFILE_EVIDENCE_INVALID"
        for stage in stages:
            artifact = db.get_ref(conn, job["job_id"], stage["history_artifact_ref"], {"artifact"})
            if stage["history_sha256"] != artifact["sha256"]:
                return None, "PROFILE_EVIDENCE_INVALID"
            if stage["seed"] != ela.derive_seed(job["base_seed"], revision.problem_math_hash, stage["phase"]):
                return None, "PROFILE_EVIDENCE_INVALID"
            verify_file(artifact)
        return record, None
    except (ValueError, OSError, KeyError, TypeError):
        return None, "PROFILE_EVIDENCE_INVALID"


def _budget_context(conn, job):
    """Use actual recorded accounting. A missing/unmetered count stays unknown."""
    prior = 0
    rows = conn.execute("SELECT result FROM agent_invocations WHERE job=? AND result IS NOT NULL", (job["job_id"],))
    for row in rows:
        usage = json.loads(row["result"]).get("usage", {})
        accounting = usage.get("evaluation_accounting")
        count = usage.get("objective_evaluations")
        if accounting == "not_applicable" and count is None:
            continue
        if accounting not in {"metered", "not_applicable"} or type(count) is not int or count < 0:
            prior = None
            break
        prior += count
    budget = job.get("budget", {})
    return {"total_fe": budget.get("objective_evaluations"), "total_seconds": budget.get("compute_seconds"),
            "prior_fe": prior}


def _refusal(routing, reason, elapsed, *, profile_reason=None):
    """A failure of the shadow path produces a transparent, non-applied decision."""
    from p_mc_optimizer.selector import POLICY_SHA256, POLICY_VERSION

    return {"schema_version": "selector_decision.v1", "mode": "observe", "status": "ABSTAINED",
            "job_id": routing["job_id"], "routing_decision_ref": routing["ref"], "routing_decision_sha256": routing["sha256"],
            "problem_ref": routing["problem_ref"], "problem_sha256": routing["problem_sha256"],
            "problem_revision": routing["problem_revision"], "reason_code": reason,
            "profile_reason": profile_reason, "policy_version": POLICY_VERSION, "policy_sha256": POLICY_SHA256,
            "model_version": None, "model_manifest_sha256": None, "profile_ref": None, "profile_sha256": None,
            "options": [], "neighbors": [], "recommendation": None, "inference_seconds": elapsed,
            "objective_evaluations": 0, "applied": False}


def record_decision(conn, job, data_dir, verify_file, problem, *, call=None, **kwargs):
    """Preserve the exact P5 decision, then append P6 evidence without changing it."""
    route_ref = routing_records.record_decision(conn, job, problem, **kwargs)
    frozen = job.get("selector_settings")
    if not frozen or frozen.get("settings", {}).get("mode") == "off":
        return route_ref
    from . import selector_records
    from p_mc_optimizer.selector import observe

    started = monotonic()
    conn.execute("SAVEPOINT p6_observation")
    try:
        routing = db.get_ref(conn, job["job_id"], route_ref, {"routing_decision"})
        payload = {key: value for key, value in routing.items() if key not in {"ref", "sha256", "kind"}}
        if db.digest(payload) != routing["sha256"]:
            observation = _refusal(routing, "ROUTING_EVIDENCE_INVALID", monotonic() - started)
        elif frozen.get("error"):
            observation = _refusal(routing, frozen["error"], monotonic() - started)
        else:
            profile, reason = _profile(conn, job, routing, verify_file)
            try:
                observation = observe(data_dir, routing, profile, settings=frozen["settings"],
                                      profile_reason=reason, budget_context=_budget_context(conn, job))
            except (ValueError, OSError, KeyError, TypeError, RuntimeError, ArithmeticError):
                observation = _refusal(routing, "SELECTOR_EVIDENCE_UNAVAILABLE", monotonic() - started, profile_reason=reason)
        observation["observation_seconds"] = monotonic() - started
        selector_records.record_decision(conn, job, route_ref, observation=observation)
    except Exception:
        # Observation is ancillary. A failure writing its record must not roll back P5.
        conn.execute("ROLLBACK TO p6_observation")
        LOG.warning("Selector observation could not be persisted for routing ref %s", route_ref)
    finally:
        conn.execute("RELEASE p6_observation")
        if call is not None:
            call["selector_observation_seconds"] = call.get("selector_observation_seconds", 0.0) + monotonic() - started
    return route_ref


def record_outcome(conn, job_id, invocation_id, result):
    """P5 outcome is authoritative; join its immutable record to shadow evidence."""
    from . import selector_records

    answer = routing_records.record_outcome(conn, job_id, invocation_id, result)
    if not conn.execute("SELECT 1 FROM agent_refs WHERE job=? AND kind='selector_decision' LIMIT 1", (job_id,)).fetchone():
        return answer
    conn.execute("SAVEPOINT p6_outcome")
    try:
        selector_records.record_outcomes(conn, job_id, invocation_id)
    except Exception:
        conn.execute("ROLLBACK TO p6_outcome")
        LOG.warning("Selector outcome could not be persisted for invocation %s", invocation_id)
    finally:
        conn.execute("RELEASE p6_outcome")
    return answer
