"""Short references to exact, job-owned solver cards on the model wire only."""
from collections import Counter
import json

from p_mc_optimizer.domain.models import strict_json_loads

from . import adaptive_execution, routing, storage as db
from .problems.executable import executable_problem_sha256, is_executable


def card_refs(job, problem, eligible, environment):
    """Tie each unambiguous pair to its revision, qualification and runtime, not page order."""
    fingerprint = environment.get("fingerprint")
    if not fingerprint or fingerprint != (job.get("runtime_environment") or {}).get("fingerprint"):
        return {}
    policy = (routing.POLICY_VERSION, problem.get("routing_requirement", "auto"),
              job.get("configuration_policy", "off"), job.get("execution_policy", "off"),
              job.get("fixed_method_requested", False), adaptive_execution.POLICY_SHA256)
    scope = (job["job_id"], problem["ref"], problem["sha256"], problem["revision"],
             problem.get("input_bindings", []), problem.get("tolerances"), policy, fingerprint)
    pairs = [((card["solver_id"], card.get("config_id")), "card_" + db.digest((scope, card))[:20])
             for card in eligible if card["solver_id"] != "run_python"]
    keys = Counter(key for key, token in pairs)
    tokens = Counter(token for key, token in pairs)
    return {key: token for key, token in pairs if keys[key] == tokens[token] == 1}


def _issued(conn, job):
    """An eligible but never delivered row isn't a reference offered to this job."""
    rows = conn.execute("SELECT result FROM agent_invocations WHERE job=? AND tool='list_capabilities' "
                        "AND status='succeeded' AND result IS NOT NULL", (job["job_id"],))
    return {(item["card_ref"], item["id"], item.get("config_id"))
            for row in rows for item in (json.loads(row["result"]).get("data") or {}).get("items", ())
            if item.get("card_ref")}


def _invalid(field, code="INVALID_CARD_REFERENCE"):
    return db.RefError(code, "ارجاع کارت با روش، تنظیم یا نسخهٔ فعال این کار سازگار نیست.", {
        "field_path": field,
        "repair_hint": "با problem_ref فعال دوباره list_capabilities را بخوان و card_ref همان ردیف مجاز را بده.",
    })


def resolve_arguments(conn, job, raw, executor):
    """Expand a native tool call before approval, hashing, quota admission and replay."""
    try:
        args = strict_json_loads(raw, limit=2 * 1024 * 1024)
    except ValueError:
        return raw  # Let the existing argument validator diagnose malformed JSON.
    if not isinstance(args, dict):
        return raw
    stage = args.get("adaptive_stage")
    fields = []
    if "card_ref" in args:
        fields.append((args, "", "card_ref"))
    if isinstance(stage, dict) and "peer_card_ref" in stage:
        fields.append((stage, "peer_", "adaptive_stage.peer_card_ref"))
    if not fields:
        return raw
    active = job.get("active_problem_ref")
    if not active or args.get("problem_ref") != active or args.get("problem") is not None:
        raise _invalid("problem_ref")
    problem = db.get_ref(conn, job["job_id"], active, {"problem"})
    digest = executable_problem_sha256(problem) if is_executable(problem) else db.digest(problem["problem"])
    if digest != problem["sha256"]:
        raise _invalid("problem_ref")
    # Check live eligibility too, including qualification, budget and runtime.
    # The canonical dispatcher still performs all its normal checks at execution.
    _, route, _, environment = executor.route_snapshot(conn, job, problem, {"tool": "list_capabilities"})
    issued = _issued(conn, job)
    available = {token: pair for pair, token in card_refs(job, problem, route["eligible"], environment).items()
                 if (token, *pair) in issued}
    for target, prefix, path in fields:
        token = target.pop(prefix + "card_ref")
        if not isinstance(token, str) or token not in available:
            raise _invalid(path)
        solver, config = available[token]
        if prefix and (stage.get("phase") != "comparison" or config is None):
            raise _invalid(path)
        for field, value in ((prefix + "solver_id", solver), (prefix + "config_id", config)):
            if field in target and target[field] != value:
                raise _invalid(path, "CARD_REFERENCE_CONFLICT")
            if value is not None:
                target[field] = value
    return db.dump(args)
