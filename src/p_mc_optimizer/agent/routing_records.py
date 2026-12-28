"""Append-only routing evidence for one job, linked to the durable computation records."""

from . import storage as db


ROUTING_SCHEMA = "routing_decision.v1"
ROUTING_OUTCOME_SCHEMA = "routing_outcome.v1"
ROUTING_KINDS = {"routing_decision", "routing_outcome"}

_CARD_FIELDS = (
    "solver_id", "version", "parameter_schema", "parameters", "evaluation_accounting",
    "verification_support", "reason_codes", "implementation_id", "config_id", "catalog_hash",
    "status", "available", "reason_code", "kind", "parameter_limits", "verification_level",
    "qualification", "is_default", "configuration_status",
    "pilot_500_compatible", "qualification_sha256", "certificate_hash",
)
_RUN_FIELDS = (
    "solver_id", "solver_version", "parameters", "implementation_id", "config_id", "catalog_hash",
    "effective_config_id", "backend_status", "optimality_status", "optimality_evidence",
    "termination_reason", "runtime_fingerprint", "backend", "seed", "requested_seed", "evaluation_limit",
    "configuration_origin", "reported_objective_values", "trusted", "library", "mip_gap",
    "effective_parameters", "qualification_sha256", "certificate_hash", "numeric_policy_id", "numeric_policy_hash",
    "objective_bound", "solver_tolerances",
)
_CHECK_FIELDS = (
    "candidate_sha256", "status", "validation_status", "verification_level", "feasible",
    "objective_values", "optimality_evidence",
)


def _project(record, fields):
    return {key: record[key] for key in fields if key in record}


def _option(card):
    if card is None:
        return None
    if isinstance(card, str):
        return {"solver_id": card}
    return {key: value for key, value in _project(card, _CARD_FIELDS).items()
            if key not in {"implementation_id", "config_id", "catalog_hash"} or value is not None}


def _files(conn, job_id, problem):
    if problem is None:
        return []
    if "input_bindings" in problem:
        return [_project(binding, ("alias", "filename", "artifact_ref", "snapshot_sha256", "size_bytes"))
                for binding in problem["input_bindings"]]
    return [db.file_metadata(db.resolve_file(conn, job_id, ref, f"problem.data_refs.{index}"))
            for index, ref in enumerate(problem["problem"].get("data_refs", []))]


def record_decision(conn, job, problem, *, classification, decision, proposed=None,
                    invocation_id=None, remaining=None, environment=None, reason_codes=()):
    """Store the selection evidence before doing any computation.

    The caller provides a validated selection view and current budget. The immutable
    registered revision and file identifiers come from storage, even when a caller
    only has the reference returned by an inline formulation registration.
    """
    from .routing import POLICY_VERSION

    identity = job["job_id"]
    if invocation_id is not None:
        previous = next((row for row in db.refs(conn, identity, "routing_decision")
                         if row["invocation_id"] == invocation_id), None)
        if previous:
            return previous["ref"]
    registered = (db.get_ref(conn, identity, problem["ref"], {"problem"})
                  if problem is not None else None)
    frozen = job.get("runtime_environment") or {}
    environment = environment or frozen
    remaining = dict(remaining or {})
    payload = {
        "schema_version": ROUTING_SCHEMA,
        "policy_version": POLICY_VERSION,
        "job_id": identity,
        "invocation_id": invocation_id,
        "problem_ref": registered["ref"] if registered else None,
        "problem_revision": registered.get("revision") if registered else None,
        "problem_sha256": registered["sha256"] if registered else None,
        "problem_schema_version": registered["problem"].get("schema_version") if registered else None,
        "input_bindings": _files(conn, identity, registered),
        "environment_fingerprint": environment.get("fingerprint"),
        "frozen_environment_fingerprint": frozen.get("fingerprint"),
        "routing_requirement": registered.get("routing_requirement", "auto") if registered else "auto",
        "family": classification.get("family", "unknown"),
        "evidence": classification.get("evidence", {}),
        "remaining_budget": remaining,
        "hard_fe": (remaining.get("objective_evaluations") is not None
                    or (job.get("budget") or {}).get("objective_evaluations") is not None),
        "eligible": [_option(card) for card in classification.get("eligible", [])],
        "excluded": [_option(card) for card in classification.get("excluded", [])],
        "reason_codes": list(dict.fromkeys([*classification.get("reason_codes", []), *reason_codes])),
        "decision": decision,
        "recommended": _option(classification.get("recommended")),
        "proposed": _option(proposed),
        "question_fa": classification.get("question_fa"),
    }
    return db.add_ref(conn, identity, "routing_decision", payload)


def _record_result(conn, job_id, decision, invocation_id, result, detail, *, phase):
    payload = {
        "schema_version": ROUTING_OUTCOME_SCHEMA,
        "job_id": job_id,
        "decision_ref": decision["ref"],
        "decision_sha256": decision["sha256"],
        "problem_ref": decision["problem_ref"],
        "problem_sha256": decision["problem_sha256"],
        "invocation_id": invocation_id,
        "phase": phase,
        "status": result["status"],
        "error_code": (result.get("error") or {}).get("code"),
        "usage": result.get("usage") or {},
        **detail,
    }
    previous = next((row for row in db.refs(conn, job_id, "routing_outcome")
                     if row["invocation_id"] == invocation_id and row["decision_ref"] == decision["ref"]
                     and row["phase"] == phase), None)
    return previous["ref"] if previous else db.add_ref(conn, job_id, "routing_outcome", payload)


def _verification_outcomes(conn, job_id, invocation_id, result, decisions):
    verification_ref = (result.get("data") or {}).get("verification_ref")
    if not verification_ref:
        return None
    try:
        verification = db.get_ref(conn, job_id, verification_ref, {"verification"})
    except db.RefError:
        return None
    if verification.get("invocation_id") != invocation_id:
        return None
    selected = None
    by_decision = {row["ref"]: row for row in decisions}
    verified_candidates = set(verification.get("candidate_refs") or ())
    for execution in db.refs(conn, job_id, "routing_outcome"):
        decision = by_decision.get(execution.get("decision_ref"))
        if (decision is None or decision["sha256"] != execution.get("decision_sha256")
                or execution["phase"] != "dispatch" or execution["problem_ref"] != verification.get("problem_ref")
                or verification.get("problem_sha256", execution["problem_sha256"]) != execution["problem_sha256"]):
            continue
        target_matches = (execution.get("run_ref") is not None
                          and verification.get("target_ref") == execution.get("run_ref"))
        if not target_matches and not verified_candidates.intersection(execution.get("candidate_refs") or ()):
            continue
        checks = []
        candidate_refs = set(execution.get("candidate_refs") or ())
        for candidate_ref, check in zip(verification.get("candidate_refs") or (),
                                        verification.get("candidates") or ()):
            if candidate_ref not in candidate_refs or check.get("candidate_ref", candidate_ref) != candidate_ref:
                continue
            try:
                candidate = db.get_ref(conn, job_id, candidate_ref, {"candidate"})
            except db.RefError:
                continue
            if (candidate.get("problem_ref") != execution["problem_ref"]
                    or candidate.get("problem_sha256", execution["problem_sha256"]) != execution["problem_sha256"]
                    or check.get("candidate_sha256", candidate["sha256"]) != candidate["sha256"]):
                continue
            checked = {"candidate_ref": candidate_ref, "candidate_sha256": candidate["sha256"],
                       **_project(check, _CHECK_FIELDS)}
            if assignment := check.get("assignment_verification"):
                # Keep the verification summary; the full assignment (including row
                # and column identities from the file) remains in the verification ref.
                checked["assignment_verification"] = _project(assignment, (
                    "artifact_sha256", "status", "validation_status", "verification_level",
                    "feasible", "objective_values", "checks",
                ))
            checks.append(checked)
        matched_candidates = verified_candidates & candidate_refs
        bound_candidates = {check["candidate_ref"] for check in checks}
        verification_status = verification.get("verification_status")
        binding_mismatch = matched_candidates != bound_candidates
        selected = _record_result(conn, job_id, decision, invocation_id, result, {
            "run_ref": execution.get("run_ref"),
            "verification_ref": verification_ref,
            "verification_sha256": verification["sha256"],
            "verification_status": "binding_mismatch" if binding_mismatch else verification_status,
            "recorded_verification_status": verification_status,
            "target_ref": verification.get("target_ref"),
            "checks": checks,
        }, phase="verification")
    return selected


def record_outcome(conn, job_id, invocation_id, result):
    """Append outcome evidence without modifying the pre-computation decision."""
    decisions = db.refs(conn, job_id, "routing_decision")
    if result["tool"] == "verify_solution":
        return _verification_outcomes(conn, job_id, invocation_id, result, decisions)
    if result["tool"] not in {"run_solver", "run_python"}:
        return None
    associated = [row for row in decisions if row["invocation_id"] == invocation_id]
    if not associated:
        return None
    run = next((row for row in db.refs(conn, job_id, "run") if row.get("invocation_id") == invocation_id), None)
    selected = None
    for decision in associated:
        # A later formulation proposed by generic Python has its own durable
        # run record, but is not attributable to a different pre-solve revision.
        bound_run = run if (run and run.get("problem_ref") == decision["problem_ref"]
                            and run.get("problem_sha256", decision["problem_sha256"]) == decision["problem_sha256"]) else None
        actual = _project(bound_run, _RUN_FIELDS) if bound_run else None
        if actual is not None and bound_run.get("solver_metadata"):
            # Python-generated metadata may contain arbitrary user content or code.
            # Its original, sanitized record remains available through the run ref.
            actual["generated_method_metadata_recorded"] = True
        detail = {
            "run_ref": bound_run["ref"] if bound_run else None,
            "run_sha256": bound_run["sha256"] if bound_run else None,
            "candidate_refs": bound_run["candidate_refs"] if bound_run else [],
            "actual": actual,
        }
        if run and not bound_run:
            detail["post_python_run_ref"] = run["ref"]
        selected = _record_result(conn, job_id, decision, invocation_id, result, detail, phase="dispatch")
    return selected


def routing_decisions(conn, job_id):
    return {
        "schema_version": ROUTING_SCHEMA,
        "decisions": db.refs(conn, job_id, "routing_decision"),
        "outcomes": db.refs(conn, job_id, "routing_outcome"),
    }
