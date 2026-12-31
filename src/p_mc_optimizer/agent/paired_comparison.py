"""One model request, two independently admitted P7 pilots, one native tool reply."""
import json

from pydantic import ValidationError

from p_mc_optimizer.domain.models import strict_json_loads

from . import adaptive_execution as execution, storage as db
from .contracts import ComparisonRequest, ToolResult, ToolUsage
from .tools import argument_error


def proposal(calls):
    for item in calls:
        function = item["function"]
        if function["name"] != "run_solver":
            continue
        try:
            args = strict_json_loads(function["arguments"], limit=2 * 1024 * 1024)
        except ValueError:
            continue  # Normal argument validation rejects malformed JSON.
        if isinstance(args, dict) and "comparison" in args:
            return args
    return None


def expand(job, calls):
    """Recreate the same two internal calls on resume without rewriting the transcript."""
    raw = proposal(calls)
    frozen = job.get("pending_comparison_sha256")
    if raw is None and not frozen:
        return None
    if raw is None or frozen != db.digest(calls):
        raise db.RefError("COMPARISON_REQUEST_CHANGED", "درخواست ذخیره‌شدهٔ مقایسه تغییر کرده است.")
    if len(calls) != 1:
        raise db.RefError("COMPARISON_ONLY", "مقایسه را به‌تنهایی در یک درخواست run_solver بفرست.")
    if job.get("execution_policy") != "adaptive_v1" or job.get("fixed_method_requested"):
        raise db.RefError("COMPARISON_DISABLED", "برای این کار مقایسهٔ تطبیقی مجاز نیست.")
    try:
        request = ComparisonRequest.model_validate(raw)
    except ValidationError as error:
        raise argument_error("run_solver", error, repair_hint=(
            "دو کارت متمایز، دلیل مقایسه و سهم زمان و ارزیابی هر پایلوت را در comparison بده."
        )) from error
    if request.profile_ref and job.get("configuration_policy") != "ela_de_v1":
        raise db.RefError("COMPARISON_PROFILE_DISABLED", "تحلیل ویژگی برای این کار فعال نیست.")
    comparison = request.comparison
    parent = calls[0]["id"]
    calls_out = []
    for index, token in enumerate(comparison.card_refs):
        args = {"problem_ref": request.problem_ref, "card_ref": token,
                "evaluation_limit": comparison.evaluation_limit, "time_limit_seconds": comparison.time_limit_seconds,
                "adaptive_stage": {"phase": "comparison", "basis": "explicit",
                                   "peer_card_ref": comparison.card_refs[1 - index]}}
        if request.profile_ref and index == 0:
            args["profile_ref"] = request.profile_ref
        pair = {"provider_call_id": parent, "request_sha256": frozen, "position": index + 1,
                "reason": comparison.reason, "card_refs": comparison.card_refs}
        calls_out.append({"id": parent if index == 0 else "peer:" + parent, "comparison_pair": pair,
                          "function": {"name": "run_solver", "arguments": db.dump(args)}})
    return calls_out


def _total(usages):
    # For display only. The ledger charges each actual invocation and never this envelope.
    totals = {key: sum(u.get(key, 0) for u in usages)
              for key in ("elapsed_seconds", "compute_seconds", "cleanup_seconds")}
    counts = [u["objective_evaluations"] for u in usages if type(u.get("objective_evaluations")) is int]
    unknown = any(u.get("evaluation_accounting") in {"partial", "unmetered"} for u in usages)
    return ToolUsage(**totals, objective_evaluations=sum(counts) if counts else None,
                     evaluation_accounting="partial" if unknown else "metered" if counts else "not_applicable")


def result(conn, job, message_id, calls):
    """Use the same checked plans and scoring rule as main admission, scoped to this request."""
    identity = job["job_id"]
    pilots, plans, usages = [], [], []
    failure = None
    for index, item in enumerate(calls):
        pair = item["comparison_pair"]
        pilot = {"card_ref": pair["card_refs"][index], "status": "NOT_RUN"}
        pilots.append(pilot)
        key = (identity, message_id, item["id"])
        row = conn.execute("SELECT * FROM agent_invocations WHERE job=? AND message_id=? AND call_id=?", key).fetchone()
        rejected = None if row else conn.execute(
            "SELECT result FROM agent_unadmitted WHERE job=? AND message_id=? AND call_id=?", key).fetchone()
        if not row and not rejected:
            continue
        record = json.loads((row or rejected)["result"] or "{}")
        pilot["status"] = row["status"] if row else "rejected"
        if record.get("error"):
            failure = record["error"]
            pilot["error_code"] = failure["code"]
        if not row:
            continue
        pilot.update(invocation_id=row["id"], usage=record.get("usage"))
        usages.append(record.get("usage") or {"evaluation_accounting": "unmetered"})
        try:
            plan = execution._plan_of(conn, identity, row)
            if (not plan or plan.get("comparison_pair") != pair or plan["phase"] != "comparison"
                    or plan["problem_ref"] != job.get("active_problem_ref")):
                continue
            if execution._pilot_score(conn, identity, plan) is None:
                continue
            pilot.update(solver_id=plan["chosen"]["solver_id"], config_id=plan["chosen"]["config_id"],
                         quota=plan["quota"], seconds=plan["seconds"], seed=plan["seed"])
            outcome = execution._latest_outcome(conn, identity, plan)
            run = db.get_ref(conn, identity, outcome["run_ref"], {"run"})
            pilot.update(run_ref=run["ref"], reported_objective_values=run["reported_objective_values"])
            plans.append(plan)
        except (KeyError, ValueError, TypeError, AttributeError, IndexError, OverflowError):
            failure = {"code": "P7_EVIDENCE_INVALID", "message_fa": "شواهد اجرای مقایسه قابل تأیید نیست."}
    winner = execution._comparison_winner(conn, identity, plans)
    selected = None
    if winner:
        selected = next({k: p[k] for k in ("solver_id", "config_id", "card_ref")} for p in pilots
                        if (p["solver_id"], p["config_id"]) == execution._card_key(winner))
    elif not failure:
        failure = {"code": "P7_COMPARISON_INCOMPLETE", "message_fa": "دو اجرای کامل با سهم برابر ثبت نشد. برنده‌ای تعیین نشد."}
    status = "succeeded" if selected else "rejected" if pilots[0]["status"] == "rejected" else "failed"
    return ToolResult(tool="run_solver", invocation_id=None, status=status, usage=_total(usages), error=failure,
                      data={"schema_version": "agent.comparison/1", "problem_ref": job.get("active_problem_ref"),
                            "comparison_status": "COMPLETE" if selected else "INCOMPLETE",
                            "pilots": pilots, "comparison_winner": selected}).model_dump(mode="json")
