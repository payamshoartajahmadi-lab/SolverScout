"""Job-local, read-only binding of P7 warm starts and verified results."""

import json
import math

from . import storage as db
from .problems.scipy_solver import SLSQP, SLSQPParameters
from .workspace_read import verification_summary

ADAPTIVE_KINDS = {"execution_plan", "execution_outcome", "execution_rejection"}
ADAPTIVE_PHASES = {"comparison", "main", "refinement"}


def evaluation_contract(problem):
    """Freeze the evaluator/model identity and explicit variable order."""
    model = problem["problem"]
    return {
        "problem_sha256": problem["sha256"],
        "schema_version": model.get("schema_version"),
        "deterministic": model.get("deterministic"),
        "variable_order": [row["name"] for row in model.get("variables", [])],
        "variables": [{key: row.get(key) for key in ("name", "type", "lower", "upper")}
                      for row in model.get("variables", [])],
        "objective_senses": [row["sense"] for row in model.get("objectives", [])],
        "tolerances": model.get("tolerances", problem.get("tolerances")),
        "input_bindings": problem.get("input_bindings", []),
    }


def _intact(record):
    payload = {key: value for key, value in record.items() if key not in {"ref", "kind", "sha256"}}
    try:
        return db.digest(payload) == record["sha256"]
    except (KeyError, TypeError, ValueError, OverflowError):
        return False


def _same_problem(record, problem, *, explicit=False):
    return (record.get("problem_ref") == problem["ref"]
            and record.get("problem_sha256", None if explicit else problem["sha256"]) == problem["sha256"]
            and record.get("problem_revision", None if explicit else problem["revision"]) == problem["revision"])


def _finite(value):
    try:
        return type(value) in (float, int) and math.isfinite(value)
    except OverflowError:
        return False


def _record_data_matches(record, data, ref_key):
    payload = {key: value for key, value in record.items() if key not in {"ref", "kind", "sha256"}}
    return data.get(ref_key) == record["ref"] and {key: value for key, value in data.items() if key != ref_key} == payload


def _point(problem, values):
    model = problem["problem"]
    if (model.get("schema_version") != "agent.problem/1"
            or model.get("deterministic") is not True or len(model["objectives"]) != 1
            or db.digest(model) != problem["sha256"] or not isinstance(values, dict)):
        return None
    variables = model["variables"]
    names = [row["name"] for row in variables]
    if len(set(names)) != len(names) or set(values) != set(names):
        return None
    point = []
    for row in variables:
        value, lower, upper = values[row["name"]], row["lower"], row["upper"]
        if (row["type"] != "real" or not all(_finite(number) for number in (value, lower, upper))
                or not lower <= value <= upper):
            return None
        point.append(float(value))
    return point


def _terminal_invocation(conn, job_id, invocation_id, tool):
    row = conn.execute("SELECT status, result, reserved FROM agent_invocations WHERE job=? AND id=? AND tool=?",
                       (job_id, invocation_id, tool)).fetchone()
    if row is None or row["reserved"] != 0 or not row["result"]:
        return None
    result = json.loads(row["result"])
    if (result.get("invocation_id") != invocation_id or result.get("tool") != tool
            or result.get("status") != row["status"]):
        return None
    return result


def _settled_outcome(outcomes, plan):
    """Take only the current, intact terminal record of that reservation."""
    previous = None
    for row in outcomes:
        if row.get("plan_ref") != plan["ref"]:
            continue
        if (not _intact(row) or row.get("plan_sha256") != plan["sha256"]
                or row.get("supersedes_outcome_ref") != (previous or {}).get("ref")):
            return None
        previous = row
    return previous if previous and previous.get("settled") is True else None


def _own_plan(conn, job_id, problem, plan):
    if (not _intact(plan) or plan.get("schema_version") != "execution_plan.v1"
            or plan.get("job_id") != job_id or not _same_problem(plan, problem, explicit=True)
            or plan.get("evaluation_contract") != evaluation_contract(problem)):
        return False
    try:
        route = db.get_ref(conn, job_id, plan["routing_decision_ref"], {"routing_decision"})
    except (db.RefError, KeyError):
        return False
    chosen, proposed = plan.get("chosen") or {}, route.get("proposed") or {}
    return (_intact(route) and route["sha256"] == plan.get("routing_decision_sha256")
            and route.get("job_id") == job_id and route.get("decision") == "dispatch"
            and route.get("invocation_id") == plan["invocation_id"]
            and _same_problem(route, problem, explicit=True)
            and all(chosen.get(key) == proposed.get(key) for key in ("solver_id", "config_id", "catalog_hash")))


def _bound_run(conn, job_id, problem, plan, outcome):
    if (not _own_plan(conn, job_id, problem, plan) or not _intact(outcome)
            or outcome.get("schema_version") != "execution_outcome.v1"
            or outcome.get("job_id") != job_id or outcome.get("phase") != plan["phase"]
            or outcome.get("plan_ref") != plan["ref"] or outcome.get("plan_sha256") != plan["sha256"]
            or outcome.get("invocation_id") != plan["invocation_id"]
            or not _same_problem(outcome, problem, explicit=True) or outcome.get("settled") is not True):
        return None
    result = _terminal_invocation(conn, job_id, plan["invocation_id"], "run_solver")
    if not result or result["status"] not in {"succeeded", "partial", "timed_out", "cancelled", "failed"}:
        return None
    usage, result_data = result.get("usage") or {}, result.get("data") or {}
    if (usage.get("evaluation_accounting") != "metered" or type(usage.get("objective_evaluations")) is not int
            or usage["objective_evaluations"] < 0 or outcome.get("status") != result["status"]
            or outcome.get("usage") != usage or not outcome.get("run_ref")
            or result_data.get("run_ref") != outcome["run_ref"]):
        return None
    try:
        run = db.get_ref(conn, job_id, outcome["run_ref"], {"run"})
    except db.RefError:
        return None
    chosen = plan["chosen"]
    if (not _intact(run) or run["sha256"] != outcome.get("run_sha256")
            or run.get("invocation_id") != plan["invocation_id"] or not _same_problem(run, problem, explicit=True)
            or run.get("execution_plan_ref") != plan["ref"] or run.get("execution_plan_sha256") != plan["sha256"]
            or run.get("trusted") is not True or run.get("origin") != "registered_solver"
            or run.get("status") != result["status"] or run.get("candidate_refs") != outcome.get("candidate_refs")
            or run.get("seed") != plan.get("seed")
            or type(plan.get("quota")) is not int or run.get("evaluation_limit") != plan["quota"]
            or usage["objective_evaluations"] > plan["quota"]
            or any(run.get(key) != chosen.get(key) for key in ("solver_id", "config_id", "catalog_hash"))
            or (chosen.get("version") is not None and run.get("solver_version") != chosen["version"])
            or not _record_data_matches(run, result_data, "run_ref")):
        return None
    config = chosen.get("config_id")
    if config and (run.get("base_config_id") != config or run.get("effective_config_id") != config
                   or db.digest(run.get("parameters")) != db.digest(chosen.get("parameters"))):
        return None
    if plan["phase"] == "refinement":
        source = plan.get("input_binding") or {}
        point, parameters = _point(problem, source.get("values")), run.get("parameters")
        if (not _same_problem(source, problem, explicit=True)
                or source.get("variable_order") != evaluation_contract(problem)["variable_order"]
                or point is None or db.digest(source.get("x0")) != db.digest(point)
                or db.digest(source.get("effective_parameters")) != db.digest(SLSQPParameters(x0=point).model_dump(mode="json"))
                or not isinstance(parameters, dict) or db.digest(parameters) != db.digest(source["effective_parameters"])
                or ("x0" in run and db.digest(run["x0"]) != db.digest(point))):
            return None
    return run


def _verified_checks(conn, job_id, problem, run, candidate, outcomes):
    """Yield only checks tied to a settled, metered verification of these values."""
    for verification in db.refs(conn, job_id, "verification"):
        if (not _intact(verification) or not _same_problem(verification, problem, explicit=True)
                or verification.get("target_ref") not in {candidate["ref"], run["ref"]}):
            continue
        refs, checks = verification.get("candidate_refs", []), verification.get("candidates", [])
        if (len(refs) != len(checks) or len(set(refs)) != len(refs)
                or refs.count(candidate["ref"]) != 1 or any(ref not in run["candidate_refs"] for ref in refs)):
            continue
        result = _terminal_invocation(conn, job_id, verification.get("invocation_id"), "verify_solution")
        usage = (result or {}).get("usage") or {}
        if (not result or result["status"] != "succeeded"
                or not _record_data_matches(verification, result.get("data") or {}, "verification_ref")
                or usage.get("evaluation_accounting") != "metered"
                or type(usage.get("objective_evaluations")) is not int or usage["objective_evaluations"] < 1):
            continue
        try:
            plan = db.get_ref(conn, job_id, verification.get("execution_plan_ref"), {"execution_plan"})
        except db.RefError:
            continue
        if (not _intact(plan) or plan.get("schema_version") != "execution_plan.v1"
                or plan["sha256"] != verification.get("execution_plan_sha256") or plan.get("phase") != "verification"
                or plan.get("job_id") != job_id or plan.get("invocation_id") != verification["invocation_id"]
                or not _same_problem(plan, problem, explicit=True)
                or plan.get("evaluation_contract") != evaluation_contract(problem)):
            continue
        outcome = _settled_outcome(outcomes, plan)
        if (outcome is None or outcome.get("schema_version") != "execution_outcome.v1"
                or outcome.get("job_id") != job_id or outcome.get("phase") != "verification"
                or outcome.get("invocation_id") != plan["invocation_id"] or not _same_problem(outcome, problem, explicit=True)
                or outcome.get("verification_ref") != verification["ref"]
                or outcome.get("verification_sha256") != verification["sha256"]
                or outcome.get("status") != result["status"] or outcome.get("usage") != usage
                or outcome.get("candidate_refs") != refs):
            continue
        check = checks[refs.index(candidate["ref"])]
        if (check.get("candidate_ref") != candidate["ref"]
                or check.get("candidate_sha256") != candidate["sha256"]
                or check.get("values") != candidate.get("values")
                or _point(problem, check.get("values")) is None):
            continue
        yield verification, check


def verified_results(conn, job, problem, *, plans=None, outcomes=None, phases=ADAPTIVE_PHASES):
    """One authoritative, immutable linkage per verified candidate and originating phase."""
    if not problem:
        return []
    identity = job["job_id"]
    plans = db.refs(conn, identity, "execution_plan") if plans is None else plans
    outcomes = db.refs(conn, identity, "execution_outcome") if outcomes is None else outcomes
    good = []
    for plan in plans:
        if plan.get("phase") not in phases or plan.get("problem_ref") != problem["ref"]:
            continue
        outcome = _settled_outcome(outcomes, plan)
        if outcome is None or not (run := _bound_run(conn, identity, problem, plan, outcome)):
            continue
        for ref in run["candidate_refs"]:
            try:
                candidate = db.get_ref(conn, identity, ref, {"candidate"})
            except db.RefError:
                continue
            if (not _intact(candidate) or not _same_problem(candidate, problem, explicit=True)
                    or candidate.get("invocation_id") != run["invocation_id"]
                    or candidate.get("execution_plan_ref") != plan["ref"]
                    or candidate.get("execution_plan_sha256") != plan["sha256"]
                    or candidate.get("run_ref") != run["ref"]
                    or candidate.get("variable_order") != evaluation_contract(problem)["variable_order"]
                    or candidate.get("origin") != "registered_solver"
                    or _point(problem, candidate.get("values")) is None):
                continue
            verifications = list(_verified_checks(conn, identity, problem, run, candidate, outcomes))
            if not verifications:
                continue
            verification, check = verifications[-1]
            summary = verification_summary(check, candidate, run)
            objectives = check.get("objective_values")
            if (summary["validation_status"] != "passed" or summary["feasible"] is not True
                    or summary["verification_level"] != "registered_expression"
                    or not isinstance(objectives, list) or len(objectives) != 1 or not _finite(objectives[0])):
                continue
            good.append({"candidate": candidate, "check": check, "run": run, "verification_ref": verification["ref"],
                         "verification_sha256": verification["sha256"],
                         "plan_ref": plan["ref"], "plan_sha256": plan["sha256"], "phase": plan["phase"]})
    return good


def _best(problem, candidates):
    sense = problem["problem"]["objectives"][0]["sense"]
    select = min if sense == "minimize" else max
    # Earlier durable phase and candidate order win ties.
    return select(candidates, key=lambda row: row["check"]["objective_values"][0]) if candidates else None


def prepare_refinement(conn, job, problem, args, previous_plan):
    """Bind the SLSQP x0 to an independently verified candidate of the exact prior main."""
    stage = args.get("adaptive_stage") or {}
    if (args.get("parameters") or args.get("solver_id") != SLSQP
            or not previous_plan or previous_plan.get("phase") != "main"
            or job.get("active_problem_ref") != problem["ref"]):
        raise db.RefError("P7_REFINEMENT_SOURCE_INVALID", "پالایش از جواب بررسی‌شدهٔ مرحلهٔ اصلی و با تنظیم‌های پیش‌فرض SLSQP آغاز می‌شود.",
                          {"expected_parameters": {}})
    rows = verified_results(conn, job, problem, plans=[previous_plan], phases={"main"})
    selected = _best(problem, rows)
    if selected is None or stage.get("source_candidate_ref") != selected["candidate"]["ref"]:
        raise db.RefError("P7_REFINEMENT_SOURCE_INVALID", "منشأ نقطهٔ آغاز برای همین نسخه و مرحلهٔ اصلی احراز نشد.",
                          {"expected_candidate_ref": selected["candidate"]["ref"] if selected else None})
    candidate, run = selected["candidate"], selected["run"]
    point = _point(problem, candidate["values"])
    return {
        "schema_version": "refinement_input.v1",
        "source_candidate_ref": candidate["ref"], "source_candidate_sha256": candidate["sha256"],
        "source_run_ref": run["ref"], "source_run_sha256": run["sha256"],
        "source_plan_ref": selected["plan_ref"], "source_plan_sha256": selected["plan_sha256"],
        "source_verification_ref": selected["verification_ref"],
        "source_verification_sha256": selected["verification_sha256"],
        "problem_ref": problem["ref"], "problem_sha256": problem["sha256"], "problem_revision": problem["revision"],
        "variable_order": evaluation_contract(problem)["variable_order"], "values": candidate["values"],
        "x0": point, "effective_parameters": SLSQPParameters(x0=point).model_dump(mode="json"),
        "objective_value": selected["check"]["objective_values"][0],
    }


def execution_trace(conn, job):
    """Read the recorded evidence; this never admits or settles work."""
    from .adaptive_execution import ledger

    identity = job["job_id"]
    try:
        recorded_ledger = ledger(conn, job)
    except (ValueError, KeyError, TypeError, ArithmeticError):
        recorded_ledger = {"coverage": "partial", "reason_code": "P7_EVIDENCE_INVALID", "total_fe": None}
    records = [row for row in db.refs(conn, identity) if row["kind"] in ADAPTIVE_KINDS]
    return {"schema_version": "execution_trace.v1", "execution_policy": job.get("execution_policy", "off"),
            "plans": [row for row in records if row["kind"] == "execution_plan"],
            "outcomes": [row for row in records if row["kind"] == "execution_outcome"],
            "rejections": [row for row in records if row["kind"] == "execution_rejection"],
            "sequence": [{"ref": row["ref"], "sha256": row["sha256"], "kind": row["kind"]} for row in records],
            "ledger": recorded_ledger}


def _link(row):
    if row is None:
        return None
    run, candidate = row["run"], row["candidate"]
    return {
        "plan_ref": row["plan_ref"], "plan_sha256": row["plan_sha256"], "phase": row["phase"],
        "run_ref": run["ref"], "run_sha256": run["sha256"], "solver_id": run["solver_id"],
        "version": run.get("solver_version"), "seed": run.get("seed"), "config_id": run.get("config_id"),
        "base_config_id": run.get("base_config_id"), "effective_config_id": run.get("effective_config_id"),
        "catalog_hash": run.get("catalog_hash"),
        "candidate_ref": candidate["ref"], "candidate_sha256": candidate["sha256"],
        "verification_ref": row["verification_ref"], "verification_sha256": row["verification_sha256"],
        "objective_value": row["check"]["objective_values"][0], "values": candidate["values"],
    }


def result_binding(conn, job, problem, trace=None):
    """Return P7 result binding and the full rows needed by the existing report."""
    trace = execution_trace(conn, job) if trace is None else trace
    if problem is None or not any(plan.get("phase") in ADAPTIVE_PHASES for plan in trace["plans"]):
        return None, None, []
    relevant = [row for row in trace["plans"] if row.get("problem_ref") == problem["ref"]
                and row.get("phase") in ADAPTIVE_PHASES]
    if not relevant:
        return None, None, []
    verified = verified_results(conn, job, problem, plans=relevant, outcomes=trace["outcomes"])
    selected = _best(problem, verified)
    prior = _best(problem, [row for row in verified if row["phase"] != "refinement"])
    refinement = _best(problem, [row for row in verified if row["phase"] == "refinement"])
    status = "VERIFIED" if selected else "NO_VERIFIED_CANDIDATE"
    if not any(row["phase"] == "refinement" for row in relevant):
        decision = "REFINEMENT_NOT_ATTEMPTED"
    elif refinement is None:
        decision = "REFINEMENT_UNVERIFIED"
    elif prior is None:
        decision = "ORIGINAL_UNVERIFIED"
    elif selected == refinement:
        decision = "REFINEMENT_IMPROVED"
    else:
        decision = "PREVIOUS_NOT_WORSE"
    value = {"schema_version": "result_binding.v1", "job_id": job["job_id"], "status": status,
             "reason_code": None if selected else "NO_BOUND_VERIFIED_POINT",
             "problem_ref": problem["ref"], "problem_sha256": problem["sha256"], "problem_revision": problem["revision"],
             "objective_sense": problem["problem"]["objectives"][0]["sense"],
             "selected": _link(selected), "previous": _link(prior), "refinement": _link(refinement),
             "refinement_decision": decision, "verified": [_link(row) for row in verified]}
    return value, selected, verified
