"""Opt-in, pre-dispatch planning over the agent's existing invocation ledger.

The invocation is the reservation owner. Plans and settlements describe that
owner; no second counter charges an evaluation or releases a reservation.
"""
from decimal import Decimal, InvalidOperation
import json
from math import isfinite

from p_mc_optimizer.catalog.budget_policy import POLICY_DEFINITION as CATALOG_BUDGET_POLICY
from p_mc_optimizer.domain.models import strict_json_loads
from p_mc_optimizer.selector import POLICY_SHA256 as SELECTOR_SHA256, POLICY_VERSION as SELECTOR_VERSION

from . import configuration_profile as ela, model_refs, storage as db
from .contracts import Budget, ComparisonRequest
from .problems.scipy_solver import LP, MILP, SLSQP, SLSQPParameters

POLICY = {
    "schema_version": "adaptive_policy.v1",
    "policy_id": "adaptive_v1",
    "comparison_rounds": 1,
    "comparison_candidates": 2,
    "comparison_repeats": 1,
    "comparison_tie": "solver_id_then_config_id",
    "comparison_completion": "equal_full_metered_quota_same_revision_seed_and_time",
    "comparison_seed": "job_base_seed",
    "remaining_seed": "job_base_seed_plus_invocation_ordinal_mod_2**32_unless_explicit",
    "main_stages": 1,
    "refinement_stages": 1,
    "refinement_method": SLSQP,
    "refinement_parameters": {**SLSQPParameters().model_dump(mode="json"), "x0": "verified_previous_main_candidate"},
    "minimum_catalog_fe": "qualified_population_plus_two",
    "minimum_refinement_fe": "variable_count_plus_one",
    "minimum_main_seconds_after_comparison": 1,
    "stage_allocations": "explicit_tool_limits_with_independent_reserves",
    "intervening_reserves": "protect_pending_check_tool_slots_and_final_model_slot_and_time",
    "progress": {"enabled": False, "window": None, "minimum_observations": None, "threshold": None,
                 "metric": "(u-v)/max(1,abs(u)) in internal minimization direction", "rule": "strictly_below_threshold"},
    "selector_activation": "blocked_observation_only",
}
POLICY_SHA256 = db.digest(POLICY)
KINDS = {"execution_plan", "execution_outcome", "execution_rejection"}
COMPUTE = {"run_solver", "run_python", "verify_solution", ela.TOOL}


def _deny(code, text, **details):
    raise db.RefError(code, text, details)


def _number(value):
    try:
        return type(value) in (float, int) and isfinite(value) and value >= 0
    except (OverflowError, TypeError):
        return False


def _count(value):
    return type(value) is int and value >= 0


def free_evaluations(total, known, reserved, verification, unknown=0):
    """Independent integer counts; unknown and active reservations are disjoint."""
    if not all(_count(n) for n in (total, known, reserved, verification, unknown)):
        raise ValueError("FE ledger entries must be nonnegative integers")
    return total - known - reserved - verification - unknown


def progress(window, *, sense, expected_count, threshold):
    """Pure control, not an operational trigger until a policy is validated."""
    result = {"status": "NOT_EVALUABLE", "relative_improvement": None, "switch_considerable": False}
    if (sense not in {"minimize", "maximize"} or type(expected_count) is not int or expected_count < 2
            or not isinstance(window, (list, tuple)) or len(window) != expected_count
            or not all(_number(abs(v)) if type(v) in (int, float) else False for v in window)
            or not _number(threshold)):
        return result
    try:
        sign = 1 if sense == "minimize" else -1
        normalized = [sign * Decimal(str(value)) for value in window]
        if any(right > left for left, right in zip(normalized, normalized[1:])):
            return result
        first, last = normalized[0], normalized[-1]
        improvement = (first - last) / max(Decimal(1), abs(first))
        return {"status": "EVALUATED", "relative_improvement": str(improvement),
                "switch_considerable": improvement < Decimal(str(threshold))}
    except (InvalidOperation, ArithmeticError, ValueError):
        return result


def _intact(record):
    return record["sha256"] == db.digest({k: v for k, v in record.items() if k not in {"ref", "sha256", "kind"}})


def _row(conn, job_id, invocation_id):
    row = conn.execute("SELECT * FROM agent_invocations WHERE job=? AND id=?", (job_id, invocation_id)).fetchone()
    if row is None:
        _deny("P7_RESERVATION_CONFLICT", "رزرو فراخوانی در دفتر همین کار پیدا نشد.")
    return row


def _plan_of(conn, job_id, row):
    binding = json.loads(row["arguments"])
    if not binding.get("execution_plan_ref"):
        return None
    plan = db.get_ref(conn, job_id, binding["execution_plan_ref"], {"execution_plan"})
    if (not _intact(plan) or plan["sha256"] != binding.get("execution_plan_sha256")
            or plan["invocation_id"] != row["id"] or plan["job_id"] != job_id):
        _deny("P7_RESERVATION_CONFLICT", "رزرو و برنامهٔ اجرای ثبت‌شده هم‌خوان نیستند.")
    return plan


def _usage(row):
    result = json.loads(row["result"]) if row["result"] else None
    usage = (result or {}).get("usage", {})
    data = (result or {}).get("data") or {}
    value, accounting = usage.get("objective_evaluations"), usage.get("evaluation_accounting")
    known = value if _count(value) else 0
    complete = (accounting == "metered" and _count(value) or accounting == "not_applicable" and value in (None, 0))
    if row["tool"] == "run_solver" and data.get("history_complete") is False:
        complete = False
    if row["status"] in {"reserved", "outcome_unknown"} or result is None:
        complete = False
    if row["tool"] not in COMPUTE:
        complete = True
    if row["tool"] in COMPUTE and accounting == "not_applicable" and row["status"] not in {"rejected", "succeeded"}:
        complete = False
    return known, bool(complete), usage, data, result


_DEFAULT_BUDGET = Budget().model_dump()


def ledger(conn, job, *, current_id=None, after=False, include_usage=False):
    """Read charges and live reservations once, directly from agent_invocations."""
    identity = job["job_id"]
    rows = conn.execute("SELECT * FROM agent_invocations WHERE job=? ORDER BY rowid", (identity,)).fetchall()
    known = reserved_fe = unknown_fe = 0
    compute = reserved_seconds = reserved_active_seconds = 0.0
    incomplete = False
    unknown_unbounded = False
    unresolved = []
    phases = {}
    ticket = job.get("profile_sampling") or {}
    stats = {"search_invocations": 0, "python_invocations": 0, "cleanup_seconds": 0.,
             "known_solver_objective_evaluations": 0, "known_verification_objective_evaluations": 0,
             "known_profile_objective_evaluations": 0,
             "unknown_profile_objective_evaluations": ticket.get("unknown_charged", 0),
             "unmetered_compute_calls": 0}
    has_count = False
    for row in rows:
        if row["id"] == current_id and not after:
            continue
        try:
            plan = _plan_of(conn, identity, row)
        except db.RefError:
            if not include_usage:
                raise
            # Reporting must still account for spent work after a broken binding.
            plan = None
            incomplete = unknown_unbounded = True
        count, complete, usage, _, result = _usage(row)
        if row["tool"] == ela.TOOL and row["status"] in {"reserved", "outcome_unknown"} and result is None:
            open_count = ticket.get("known_started")
            if ticket.get("invocation_id") == row["id"] and _count(open_count):
                count = open_count
        if include_usage:
            has_count |= _count(usage.get("objective_evaluations"))
            stats["cleanup_seconds"] += usage.get("cleanup_seconds", 0.)
            stats["unmetered_compute_calls"] += usage.get("evaluation_accounting") in {"partial", "unmetered"}
            stats["search_invocations"] += row["tool"] == "search_sources"
            stats["python_invocations"] += row["tool"] == "run_python"
            if row["tool"] == "run_solver":
                stats["known_solver_objective_evaluations"] += count
            elif row["tool"] == "verify_solution":
                stats["known_verification_objective_evaluations"] += count
            elif row["tool"] == ela.TOOL:
                stats["known_profile_objective_evaluations"] += count
        known += count
        spent = usage.get("compute_seconds", 0)
        if not _number(spent):
            incomplete = True
        else:
            compute += spent
        quota = plan.get("quota") if plan else None
        if plan is None and row["tool"] == ela.TOOL and ticket.get("invocation_id") == row["id"]:
            quota = ela.PROFILE_FE
        if row["tool"] in COMPUTE:
            if (plan is not None and row["status"] not in {"reserved", "outcome_unknown"}
                    and row["id"] != current_id):
                try:
                    outcome = _latest_outcome(conn, identity, plan)
                except db.RefError:
                    if not include_usage:
                        raise
                    outcome = None
                if outcome is None or outcome.get("settled") is not True:
                    complete = False
            if row["status"] == "reserved":
                unresolved.append(row["id"])
                if _count(quota):
                    reserved_fe += max(0, quota - count)
                else:
                    incomplete = True
                    unknown_unbounded = True
            elif not complete:
                incomplete = True
                if row["status"] == "outcome_unknown":
                    unresolved.append(row["id"])
                if _count(quota):
                    unknown = max(0, quota - count)
                    unknown_fe += unknown
                    if row["tool"] == ela.TOOL and row["id"] == ticket.get("invocation_id"):
                        stats["unknown_profile_objective_evaluations"] = unknown
                else:
                    unknown_unbounded = True
            if row["status"] in {"reserved", "outcome_unknown"}:
                reserved_seconds += max(0.0, row["reserved"] - (spent if _number(spent) else 0))
                elapsed = usage.get("elapsed_seconds", 0)
                if not _number(elapsed):
                    incomplete = True
                    elapsed = 0
                reserved_active_seconds += max(0.0, row["reserved"] - elapsed)
            if _count(quota) and count > quota:
                incomplete = True
        phase = plan.get("phase") if plan else row["tool"]
        bucket = phases.setdefault(phase, {"known_fe": 0, "compute_seconds": 0.0, "invocations": 0})
        bucket["known_fe"] += count
        bucket["compute_seconds"] += spent if _number(spent) else 0
        bucket["invocations"] += 1
    budget = {**_DEFAULT_BUDGET, **job.get("budget", {})}
    calls = conn.execute("SELECT count(*) FROM agent_model_calls WHERE job=?", (identity,)).fetchone()[0]
    unknown_seconds = job.get("unknown_compute_seconds_charged", 0.)
    unknown_active = job.get("unknown_active_seconds_charged", 0.)
    total_seconds = budget["compute_seconds"]
    total_fe = budget["objective_evaluations"]
    remaining_fe = None if total_fe is None else free_evaluations(total_fe, known, reserved_fe, 0, unknown_fe)
    free_compute_seconds = total_seconds - compute - reserved_seconds - unknown_seconds
    free_active_seconds = budget["active_seconds"] - job.get("active_seconds", 0.) - unknown_active - reserved_active_seconds
    remaining_seconds = min(free_compute_seconds, free_active_seconds)
    profile_count = sum(phases.get(phase, {}).get("known_fe", 0) for phase in ("profile", ela.TOOL))
    book = {"known_fe": known, "reserved_fe": reserved_fe, "unknown_fe_charged": unknown_fe, "unknown_fe_unbounded": unknown_unbounded,
            "total_fe": known if not incomplete and not unresolved else None,
            "fe_limit": total_fe, "free_fe": remaining_fe, "coverage": "partial" if incomplete or unresolved else "complete",
            "compute_seconds": compute, "reserved_seconds": reserved_seconds, "reserved_active_seconds": reserved_active_seconds,
            "unknown_compute_seconds_charged": unknown_seconds,
            "unknown_active_seconds_charged": unknown_active, "free_seconds": remaining_seconds,
            "free_compute_seconds": free_compute_seconds, "free_active_seconds": free_active_seconds,
            "model_timeout_seconds": budget["model_timeout_seconds"],
            "profile_breakdown": {"preflight_known_fe": min(profile_count, ela.PREFLIGHT_EVALUATIONS),
                                  "profile_sample_known_fe": max(0, profile_count - ela.PREFLIGHT_EVALUATIONS)},
            "tool_used": len(rows), "tool_limit": budget["tool_invocations"], "tools_remaining": budget["tool_invocations"] - len(rows),
            "model_used": calls, "model_limit": budget["model_calls"], "models_remaining": budget["model_calls"] - calls,
            "unresolved": unresolved, "phases": phases}
    if include_usage:
        if job.get("configuration_policy") != ela.POLICY:
            for key in ("known_profile_objective_evaluations", "known_verification_objective_evaluations",
                        "unknown_profile_objective_evaluations"):
                del stats[key]
        if book["coverage"] == "complete" and not has_count:
            stats["evaluation_coverage"] = "not_applicable"
        else:
            stats["evaluation_coverage"] = book["coverage"]
        book["usage"] = stats
    return book


def fixed_method_budget(book, *, dispatch=False):
    """The model turn is already debited at tool admission, including after review."""
    turns = book["models_remaining"] + int(dispatch)
    slots = book["tools_remaining"]
    # A solve needs its own turn and tool slot, then a check and a final response.
    return {"calls_after_solve_required": 2, "calls_after_check_required": 1,
            "can_solve": turns >= 3 and slots >= 2,
            "can_verify": turns >= 2 and slots >= 1,
            "optional_turns_before_solve": max(0, min(turns - 3, slots - 2))}


def fixed_tool_allowed(budget, name):
    """Offer and enforce the same limits, even on a resumed tool batch."""
    if not budget or budget["optional_turns_before_solve"]:
        return True
    if name == "verify_solution":
        return budget["can_verify"]
    return budget["can_solve"] and name in {"run_solver", "run_python"}


def remaining_budget(book, budget):
    """Job balances and the portion spendable on a new solve before a fresh check."""
    budget = {**_DEFAULT_BUDGET, **budget}
    fe = None if book["free_fe"] is None else max(0, book["free_fe"])
    solver_fe = None if fe is None else max(0, fe - 1)
    if fe is not None and book["coverage"] == "partial":
        solver_fe = 0
    return {"objective_evaluations": fe, "evaluation_coverage": book["coverage"],
            "compute_seconds": max(0., book["free_compute_seconds"]),
            "active_seconds": max(0., book["free_active_seconds"]),
            "solver_objective_evaluations": solver_fe,
            "solver_seconds": max(0., min(book["free_seconds"] - budget["verification_reserve_seconds"],
                                          budget["per_tool_seconds"]))}


def tool_budget(book, budget, call):
    """Apply tool-local limits *after* withholding the job's independent check."""
    available = remaining_budget(book, budget)
    tool = call.get("tool")
    seconds = available["solver_seconds"]
    if tool == "verify_solution":
        seconds = max(0., min(book["free_seconds"], budget.get("per_tool_seconds", _DEFAULT_BUDGET["per_tool_seconds"])))
    if tool in COMPUTE:
        seconds = min(seconds, call.get("timeout", seconds))
    fe = available["solver_objective_evaluations" if tool == "run_solver" else "objective_evaluations"]
    requested = call.get("fe_remaining")
    if requested is not None:
        fe = requested if fe is None else min(fe, requested)
    result = {"objective_evaluations": fe, "compute_seconds": seconds, "active_seconds": available["active_seconds"],
            "evaluation_coverage": available["evaluation_coverage"]}
    if tool == "run_solver":
        # P6/P10 observe the job balance before allocation. Only the worker's
        # share is reduced by the verification reserve and any explicit limit.
        result["solver_objective_evaluations"] = fe
        if available["objective_evaluations"] is not None:
            result["objective_evaluations"] = available["objective_evaluations"]
    elif tool == "list_capabilities":
        result["solver_objective_evaluations"] = available["solver_objective_evaluations"]
    return result


def _plans(conn, job_id):
    plans = db.refs(conn, job_id, "execution_plan")
    for plan in plans:
        if not _intact(plan):
            _deny("P7_RESERVATION_CONFLICT", "هش یکی از برنامه‌های اجرای قبلی معتبر نیست.")
        owner = _row(conn, job_id, plan["invocation_id"])
        bound = _plan_of(conn, job_id, owner)
        if bound is None or bound["ref"] != plan["ref"]:
            _deny("P7_RESERVATION_CONFLICT", "مالک برنامهٔ اجرای قبلی با رزرو ثبت‌شده یکسان نیست.")
    return plans


def _stage_scope(route, problem):
    evidence = route["evidence"]
    n = evidence.get("variable_count")
    return (route["decision"] == "dispatch" and route["problem_ref"] == problem["ref"]
            and route["problem_sha256"] == problem["sha256"] and route["problem_revision"] == problem["revision"]
            and evidence.get("representation") == "expression" and evidence.get("deterministic") is True
            and evidence.get("objective_count") == 1 and type(n) is int and 2 <= n <= 30
            and evidence.get("variable_type_counts") == {"real": n}
            and evidence.get("distinct_finite_bound_count") == n and evidence.get("constraint_count") == 0
            and evidence.get("bounded_catalog_compatible") is True)


def _card(route, solver, config, *, catalog=True):
    eligible = [r for r in route["eligible"] if r.get("solver_id") == solver and r.get("config_id") == config]
    if len(eligible) != 1:
        _deny("P7_CONFIG_REQUIRED", "روش یا تنظیم دقیق در فهرست مجاز همین تصمیم یافت نشد.", solver_id=solver, config_id=config)
    card = eligible[0]
    if card["evaluation_accounting"] != "metered":
        _deny("P7_SCOPE_UNSUPPORTED", "مسیر تطبیقی به شمارش کامل ارزیابی نیاز دارد.")
    if catalog and (not solver.startswith("mealpy:") or not config or card.get("implementation_id") != solver
                    or card.get("configuration_status") != "qualified" or not card.get("catalog_hash")):
        _deny("P7_CONFIG_REQUIRED", "تنظیم صریح و تأییدشدهٔ Catalog برای این مرحله لازم است.")
    return card


def _card_key(card):
    return card.get("solver_id"), card.get("config_id") or ""


def _minimum(card):
    population = (card.get("parameters") or {}).get("pop_size")
    if not _count(population) or population <= 0:
        _deny("P7_STARTUP_BUDGET", "حد آغاز تنظیم از کارت قابل تعیین نیست.")
    return CATALOG_BUDGET_POLICY["setup_evaluations"] + population + 1


def _latest_outcome(conn, job_id, plan):
    matched = [item for item in db.refs(conn, job_id, "execution_outcome") if item.get("plan_ref") == plan["ref"]]
    for item in matched:
        if (not _intact(item) or item.get("plan_sha256") != plan["sha256"] or item.get("invocation_id") != plan["invocation_id"]):
            _deny("P7_RESERVATION_CONFLICT", "پیوند تسویهٔ مرحله معتبر نیست.")
    return matched[-1] if matched else None


def _pair_matches(conn, job_id, row, pair, problem_ref, quota, seconds, chosen, peer):
    """Check the durable native request, not a model-supplied exception flag."""
    from .method_cards import _issued

    if not isinstance(pair, dict) or type(pair.get("position")) is not int or pair["position"] not in (1, 2):
        return False
    record = conn.execute("SELECT payload FROM agent_messages WHERE job=? AND id=?",
                          (job_id, row["message_id"])).fetchone()
    if not record:
        return False
    message = json.loads(record["payload"])
    calls = message.get("tool_calls") or []
    if message.get("role") != "assistant" or len(calls) != 1 or calls[0]["function"]["name"] != "run_solver":
        return False
    try:
        request = ComparisonRequest.model_validate(strict_json_loads(calls[0]["function"]["arguments"]))
    except (ValueError, KeyError, TypeError):
        return False
    # Preserve the digest of the native call, including its short problem name.
    if request.problem_ref != problem_ref:
        bindings = message.get("ref_bindings")
        if (not isinstance(bindings, dict) or bindings.get(request.problem_ref) != problem_ref
                or model_refs.for_job(conn, job_id).get(request.problem_ref) != problem_ref):
            return False
    proposal = request.comparison
    position = pair["position"]
    expected = {"request_sha256": db.digest(calls), "provider_call_id": calls[0]["id"],
                "position": position, "reason": proposal.reason, "card_refs": proposal.card_refs}
    if (pair != expected or db.digest(json.loads(row["arguments"]).get("comparison_pair")) != db.digest(pair)
            or row["call_id"] != ("" if position == 1 else "peer:") + expected["provider_call_id"]
            or proposal.evaluation_limit != quota
            or proposal.time_limit_seconds != seconds):
        return False
    cards = (chosen, peer) if position == 1 else (peer, chosen)
    issued = _issued(conn, {"job_id": job_id})
    return all((token, *_card_key(card)) in issued for token, card in zip(proposal.card_refs, cards, strict=True))


def _pilot_score(conn, job_id, plan):
    """Both the peer gate and final comparison require the same complete pilot."""
    outcome = _latest_outcome(conn, job_id, plan)
    if (not outcome or outcome["status"] != "succeeded" or not outcome["settled"]
            or outcome["usage"].get("objective_evaluations") != plan["quota"] or not outcome.get("run_ref")):
        return None
    row = _row(conn, job_id, plan["invocation_id"])
    _, accounted, usage, data, result = _usage(row)
    if (row["status"] != "succeeded" or row["reserved"] != 0 or not accounted or usage != outcome["usage"]
            or data.get("run_ref") != outcome["run_ref"] or result.get("invocation_id") != plan["invocation_id"]):
        return None
    try:
        run = db.get_ref(conn, job_id, outcome["run_ref"], {"run"})
    except db.RefError:
        return None
    chosen = plan["chosen"]
    values = run.get("reported_objective_values")
    if (not _intact(run) or run["sha256"] != outcome["run_sha256"] or run.get("history_complete") is not True
            or run.get("trusted") is not True or run.get("origin") != "registered_solver" or run.get("status") != "succeeded"
            or run.get("seed") != plan["seed"] or run.get("evaluation_limit") != plan["quota"]
            or run.get("successful_evaluations") != plan["quota"] or run.get("invocation_id") != plan["invocation_id"]
            or run.get("execution_plan_ref") != plan["ref"] or run.get("execution_plan_sha256") != plan["sha256"]
            or run.get("problem_sha256") != plan["problem_sha256"] or run.get("problem_revision") != plan["problem_revision"]
            or run.get("solver_id") != chosen["solver_id"] or run.get("config_id") != chosen["config_id"]
            or run.get("catalog_hash") != chosen["catalog_hash"] or run.get("solver_version") != chosen["version"]
            or run.get("certificate_hash") != chosen.get("certificate_hash")
            or run.get("qualification_sha256") != chosen.get("qualification_sha256")
            or run.get("parameters") != chosen["parameters"] or not isinstance(values, list) or len(values) != 1
            or type(values[0]) not in (int, float) or not isfinite(values[0])):
        return None
    if pair := plan.get("comparison_pair"):
        from .adaptive_binding import _bound_run, _settled_outcome

        problem = db.get_ref(conn, job_id, plan["problem_ref"], {"problem"})
        stamp = db.digest({"status": row["status"], "reserved": row["reserved"], "result": result})
        if (plan["message_id"] != row["message_id"] or outcome.get("binding_status") != "BOUND"
                or outcome.get("invocation_outcome_sha256") != stamp or db.digest(problem["problem"]) != problem["sha256"]
                or not _pair_matches(conn, job_id, row, pair, plan["problem_ref"], plan["quota"], plan["seconds"],
                                     chosen, plan["peer"])
                or _settled_outcome(db.refs(conn, job_id, "execution_outcome"), plan) != outcome
                or not _bound_run(conn, job_id, problem, plan, outcome)):
            return None
    sign = -1 if plan["objective_sense"] == "maximize" else 1
    return sign * values[0], _card_key(chosen), chosen


def completed_pair_pilot(conn, job_id, message_id, pair):
    """Allow only the internal second leg of this exact, still-current request."""
    if not isinstance(pair, dict) or type(pair.get("position")) is not int or pair["position"] != 2:
        return False
    try:
        plans = _plans(conn, job_id)
        active = [p for p in plans if p["phase"] in {"comparison", "main", "refinement"}]
        if len(active) != 1:
            return False
        first = active[0]
        job = db.get_job(conn, job_id)
        return (first["phase"] == "comparison" and first["policy_sha256"] == POLICY_SHA256
                and first["message_id"] == message_id and first["problem_ref"] == job.get("active_problem_ref")
                and first.get("comparison_pair") == {**pair, "position": 1}
                and _pilot_score(conn, job_id, first) is not None)
    except (KeyError, ValueError, TypeError, AttributeError, IndexError, OverflowError):
        return False


def _comparison_winner(conn, job_id, pilots):
    if len(pilots) != 2:
        return None
    first, second = pilots
    equal = (first["quota"] == second["quota"] and first["seconds"] == second["seconds"]
             and first["seed"] == second["seed"] and first["evaluation_contract"] == second["evaluation_contract"]
             and first["chosen"] == second["peer"] and first["peer"] == second["chosen"])
    if not equal:
        return None
    if "comparison_pair" in first or "comparison_pair" in second:
        pair = first.get("comparison_pair")
        if (not pair or pair["position"] != 1 or second.get("comparison_pair") != {**pair, "position": 2}
                or first["message_id"] != second["message_id"]):
            return None
    scored = [_pilot_score(conn, job_id, plan) for plan in pilots]
    return None if None in scored else min(scored, key=lambda a: a[:2])[2]


def _budget_guard(book, *, fe, seconds, verify_fe, verify_seconds, tools, models):
    if book["unresolved"] or book["coverage"] != "complete":
        _deny("P7_RESERVATION_CONFLICT", "تسویه یا مالکیت رزرو قبلی روشن نیست.")
    if (book["free_fe"] is None or book["free_fe"] < fe + verify_fe or book["free_compute_seconds"] < seconds + verify_seconds
            or book["free_active_seconds"] < seconds + verify_seconds + models * book["model_timeout_seconds"]
            or book["tools_remaining"] < tools or book["models_remaining"] < models):
        _deny("P7_BUDGET_EXHAUSTED", "سهم مستقل مرحله و ذخیرهٔ بررسی و گزارش در بودجه نمی‌گنجد.",
              fe_required=fe + verify_fe, seconds_required=seconds + verify_seconds,
              tools_required=tools, models_required=models,
              active_seconds_required=seconds + verify_seconds + models * book["model_timeout_seconds"], available=book)


def _route(conn, identity, routing_ref, call, problem):
    if routing_ref is None:
        return None
    route = db.get_ref(conn, identity, routing_ref, {"routing_decision"})
    if (not _intact(route) or route["job_id"] != identity or route["invocation_id"] != call["id"]
            or route["problem_ref"] != (problem or {}).get("ref")):
        _deny("P7_RESERVATION_CONFLICT", "تصمیم P5 به فراخوانی یا صورت‌بندی دیگری مربوط است.")
    return route


def _target_count(conn, identity, args, problem):
    target = db.get_ref(conn, identity, args["target_ref"], {"candidate", "run"})
    if target.get("problem_ref") != problem["ref"] or not _intact(target):
        _deny("P7_SCOPE_UNSUPPORTED", "هدف بررسی باید به همان نسخهٔ مسئله تعلق داشته باشد.")
    return 1 if target["kind"] == "candidate" else len(target["candidate_refs"])


def _store_plan(conn, job, row, plan):
    current = _row(conn, job["job_id"], row["id"])
    if current["status"] != "reserved" or current["result"] or current["arguments"] != row["arguments"]:
        _deny("P7_RESERVATION_CONFLICT", "مالک رزرو در زمان ثبت برنامه تغییر کرد.")
    stored = json.loads(current["arguments"])
    if stored.get("execution_plan_ref"):
        _deny("P7_RESERVATION_CONFLICT", "این فراخوانی قبلاً برنامهٔ اجرا دریافت کرده است.")
    ref = db.add_ref(conn, job["job_id"], "execution_plan", plan)
    checksum = db.digest(plan)
    stored.update(execution_plan_ref=ref, execution_plan_sha256=checksum)
    changed = conn.execute("UPDATE agent_invocations SET arguments=? WHERE id=? AND job=? AND status='reserved' AND result IS NULL AND arguments=?",
                           (db.dump(stored), row["id"], job["job_id"], row["arguments"])).rowcount
    if changed != 1:
        _deny("P7_RESERVATION_CONFLICT", "مالک رزرو در زمان ثبت برنامه تغییر کرد.")
    return {"ref": ref, "sha256": checksum, "kind": "execution_plan", **plan}


def admit(conn, job, call, args, problem, routing_ref, remaining, *, cancelled=False):
    """Validate and seal a plan before a worker can start, in the caller's transaction."""
    request = args.get("adaptive_stage") if call["tool"] == "run_solver" else None
    pair = call.get("comparison_pair")
    if ("comparison_pair" in args or "comparison_pair" in (request or {})
            or pair is not None and (not isinstance(pair, dict) or (request or {}).get("phase") != "comparison")):
        _deny("P7_COMPARISON_MISMATCH", "مجوز مقایسه فقط از درخواست ثبت‌شدهٔ همین تصمیم معتبر است.")
    if job.get("execution_policy") != POLICY["policy_id"]:
        if request is not None:
            _deny("P7_DISABLED", "سیاست تطبیقی برای این کار فعال نیست.")
        return None
    identity, tool = job["job_id"], call["tool"]
    current = db.get_job(conn, identity)
    if cancelled or current.get("cancel_requested") or not _number(call.get("timeout")) or call["timeout"] <= 0:
        _deny("P7_EXECUTION_STOPPED", "این کار لغو شده یا مهلت اجرای ابزار پایان یافته است.")
    row = _row(conn, identity, call["id"])
    if row["tool"] != tool or row["status"] != "reserved" or row["result"] or _plan_of(conn, identity, row):
        _deny("P7_RESERVATION_CONFLICT", "رزرو فراخوانی دیگر برای اعزام تازه قابل استفاده نیست.")
    if (json.loads(row["arguments"]).get("comparison_pair") != pair
            or pair is not None and (row["message_id"] != call.get("message_id")
                                     or current.get("active_problem_ref") != args.get("problem_ref"))):
        _deny("P7_COMPARISON_MISMATCH", "درخواست مقایسه با رزرو این فراخوانی هم‌خوان نیست.")
    book = ledger(conn, current, current_id=call["id"])
    if book["unresolved"]:
        _deny("P7_RESERVATION_CONFLICT", "فراخوانی محاسباتی دیگری هنوز تسویه نشده است.")
    all_plans = _plans(conn, identity)
    adaptive = [p for p in all_plans if p["phase"] in {"comparison", "main", "refinement"}]
    route = _route(conn, identity, routing_ref, call, problem)
    previous = all_plans[-1] if all_plans else None
    phase = request["phase"] if request else "verification" if tool == "verify_solution" else "profile" if tool == ela.TOOL else "direct"
    chosen = route.get("proposed") if route else None
    peer = input_binding = winner = None
    quota, seconds = remaining.get("objective_evaluations"), call["timeout"]
    seed = args.get("seed")
    if seed is None and tool in {"run_solver", "run_python"} and call.get("ordinal") is not None:
        seed = (job["base_seed"] + call["ordinal"]) % (2**32)
    verify_fe = verify_seconds = future_tools = future_models = 0
    reserve_fe, reserve_seconds = 0, 0
    reason = "P5_DIRECT_PATH_PRESERVED"
    objective_sense = None
    if problem and isinstance(problem.get("problem"), dict) and len(problem["problem"].get("objectives", [])) == 1:
        objective_sense = problem["problem"]["objectives"][0].get("sense")
    from .adaptive_binding import evaluation_contract
    problem_contract = evaluation_contract(problem) if problem else None
    if request is not None:
        if request.get("basis") == "selector":
            _deny("P7_SELECTOR_INACTIVE", "پیشنهاد P6 در حالت مشاهده مجوز اجرای تطبیقی ندارد.")
        if request.get("basis") == "progress":
            _deny("P7_PROGRESS_DISABLED", "آستانه و پنجرهٔ عملیاتی تغییر مبتنی بر پیشرفت هنوز مصوب نیستند.")
        if (job.get("fixed_method_requested") or route and (route.get("routing_requirement") == "global_optimality_required"
                or route.get("family") in {"linear", "mixed_integer_linear", "assignment"} or args["solver_id"] in {LP, MILP})):
            _deny("P7_FIXED_OR_EXACT", "درخواست روش ثابت یا مسیر دقیق بدون تغییر تطبیقی اجرا می‌شود.")
        if any(p.get("policy_sha256") != POLICY_SHA256 for p in adaptive):
            _deny("P7_POLICY_CHANGED", "سیاست مرحلهٔ پیشین با سیاست فعلی تطبیق ندارد؛ اجرای تطبیقی تازه مجاز نیست.")
        paired_second = pair is not None and pair.get("position") == 2
        if paired_second and not completed_pair_pilot(conn, identity, call["message_id"], pair):
            _deny("P7_COMPARISON_INCOMPLETE", "اجرای نخست همین درخواست مقایسه کامل و قابل استناد نیست.")
        if not paired_second and any(p.get("message_id") == call.get("message_id") for p in adaptive):
            _deny("P7_STAGE_LIMIT", "هر مرحلهٔ تطبیقی باید پس از نتیجهٔ مرحلهٔ پیشین در یک تصمیم مدل تازه پیشنهاد شود.")
        if not route or not problem or args.get("problem_ref") != problem["ref"] or not _stage_scope(route, problem) or book["free_fe"] is None:
            _deny("P7_SCOPE_UNSUPPORTED", "این مرحله به صورت‌بندی ثبت‌شده، حقیقی، قطعی، تک‌هدفه، کراندار و سقف FE نیاز دارد.")
        if any(p["problem_ref"] != problem["ref"] or p["problem_sha256"] != problem["sha256"] for p in adaptive):
            _deny("P7_STAGE_LIMIT", "مراحل یک نسخه به نسخهٔ تازه منتقل نمی‌شوند؛ ادامهٔ تطبیقی این کار مجاز نیست.")
        if any(p["phase"] == "direct" and p.get("problem_ref") == problem["ref"] for p in all_plans):
            _deny("P7_STAGE_LIMIT", "پس از اجرای مستقیم، آغاز یک دور تطبیقی تازه مجاز نیست.")
        # Explicit limits remain exact. The P5 admission may already have capped them.
        quota = args.get("evaluation_limit")
        seconds = args.get("time_limit_seconds")
        if (not _count(quota) or quota <= 0 or quota > remaining["objective_evaluations"]
                or not _number(seconds) or seconds <= 0 or seconds > call["timeout"]):
            _deny("P7_BUDGET_EXHAUSTED", "سهم صریح FE و زمان باید کامل و در سقف رزرو فعلی باشد.")
        verify_fe, verify_seconds, future_tools, future_models = 1, job["budget"]["verification_reserve_seconds"], 1, 2
        pilots = [p for p in adaptive if p["phase"] == "comparison"]
        main = [p for p in adaptive if p["phase"] == "main"]
        refinement = [p for p in adaptive if p["phase"] == "refinement"]
        if phase in {"main", "comparison"}:
            chosen = _card(route, args["solver_id"], args.get("config_id"))
            catalog = call.get("catalog_configuration") or {}
            if (catalog.get("implementation_id") != chosen["solver_id"] or catalog.get("config_id") != chosen["config_id"]
                    or catalog.get("catalog_hash") != chosen["catalog_hash"]):
                _deny("P7_CONFIG_REQUIRED", "کارت پیشنهادی با مجوز رزرو فعلی تطبیق ندارد.")
            minimum = _minimum(chosen)
            if quota < minimum:
                _deny("P7_STARTUP_BUDGET", "سهم برای شروع تنظیم تأییدشده کافی نیست.", minimum_fe=minimum)
        if phase == "comparison":
            if (main or refinement or len(pilots) >= 2 or request.get("basis", "explicit") != "explicit"
                    or (pilots and any(p["phase"] == "verification" and p.get("prior_plan_ref") == pilots[0]["ref"] for p in all_plans))):
                _deny("P7_STAGE_LIMIT", "سقف یک دور مقایسه پیش از اجرای اصلی رعایت نشده است.")
            peer = _card(route, request.get("peer_solver_id"), request.get("peer_config_id"))
            if (pilots and (pair is not None or "comparison_pair" in pilots[0]) and not paired_second
                    or pair is not None and not _pair_matches(conn, identity, row, pair, problem["ref"],
                                                            quota, seconds, chosen, peer)):
                _deny("P7_COMPARISON_MISMATCH", "دو مرحلهٔ مقایسه باید از همان درخواست و همان کارت‌های ثبت‌شده باشند.")
            if any(option.get("pilot_500_compatible") is not True for option in (chosen, peer)):
                _deny("PILOT_500_UNQUALIFIED", "هر دو تنظیم مرحلهٔ مقایسه باید مجوز پایلوت داشته باشند.")
            if _card_key(peer) == _card_key(chosen) or peer["catalog_hash"] != chosen["catalog_hash"]:
                _deny("P7_COMPARISON_MISMATCH", "دو تنظیم متمایز در یک snapshot برای مقایسه لازم است.")
            if quota < _minimum(peer):
                _deny("P7_STARTUP_BUDGET", "سهم برابر برای شروع تنظیم دوم کافی نیست.", minimum_fe=_minimum(peer))
            seed = job["base_seed"]
            if args.get("seed") not in (None, seed):
                _deny("P7_COMPARISON_MISMATCH", "بذر دو اجرای مقایسه باید همان بذر پایهٔ کار باشد.")
            reserve_fe, reserve_seconds = max(minimum, _minimum(peer)), POLICY["minimum_main_seconds_after_comparison"]
            future_tools, future_models = 2, 3
            if not pilots:
                reserve_fe += quota
                reserve_seconds += seconds
                future_tools += 1
                if pair is None:
                    future_models += 1
                reason = "COMPARISON_FIRST_EQUAL_PAIR_FROZEN"
            else:
                first = pilots[0]
                prior_outcome = _latest_outcome(conn, identity, first)
                if prior_outcome is None or not prior_outcome["settled"]:
                    _deny("P7_RESERVATION_CONFLICT", "مقایسهٔ قبلی هنوز تسویه نشده است.")
                if (first["chosen"] != peer or first["peer"] != chosen or first["quota"] != quota
                        or first["seconds"] != seconds or first["seed"] != seed or first["evaluation_contract"] != problem_contract):
                    _deny("P7_COMPARISON_MISMATCH", "تنظیم، سهم، بذر، یا هویت اجرای دوم با برنامهٔ مقایسه تطبیق ندارد.")
                reason = "COMPARISON_SECOND_EQUAL_PAIR"
        elif phase == "main":
            if main or refinement:
                _deny("P7_STAGE_LIMIT", "فقط یک اجرای اصلی در این سیاست مجاز است.")
            winner = _comparison_winner(conn, identity, pilots)
            if request.get("basis") == "comparison" or winner is not None:
                if winner is None:
                    _deny("P7_COMPARISON_INCOMPLETE", "مقایسهٔ کامل و برابر برای تعیین برنده موجود نیست.")
                if chosen != winner:
                    _deny("P7_COMPARISON_MISMATCH", "تنظیم اجرای اصلی با نتیجهٔ مقایسهٔ ثبت‌شده یکسان نیست.")
                reason = "COMPARISON_WINNER_MAIN"
            else:
                reason = "EXPLICIT_QUALIFIED_MAIN_WITHOUT_COMPARISON_CLAIM" if pilots else "EXPLICIT_QUALIFIED_MAIN"
        elif phase == "refinement":
            if len(main) != 1 or refinement or request.get("basis", "explicit") != "explicit" or args["solver_id"] != SLSQP:
                _deny("P7_STAGE_LIMIT", "یک پالایش محلی مجاز پس از اجرای اصلی قابل برنامه‌ریزی است.")
            chosen = _card(route, SLSQP, None, catalog=False)
            if quota < len(problem_contract["variable_order"]) + 1:
                _deny("P7_STARTUP_BUDGET", "سهم پالایش برای نقطهٔ اولیه و مشاهدهٔ محلی کافی نیست.")
            from .adaptive_binding import prepare_refinement
            input_binding = prepare_refinement(conn, current, problem, args, main[0])
            reason = "VERIFIED_CATALOG_POINT_LOCAL_REFINEMENT"
        else:
            _deny("P7_STAGE_LIMIT", "مرحلهٔ تطبیقی ناشناخته است.")
        _budget_guard(book, fe=quota + reserve_fe, seconds=seconds + reserve_seconds, verify_fe=verify_fe,
                      verify_seconds=verify_seconds, tools=future_tools, models=future_models)
    elif tool == "verify_solution" and adaptive:
        quota = _target_count(conn, identity, args, problem)
        if quota <= 0 or quota > (remaining.get("objective_evaluations") or 0):
            _deny("P7_BUDGET_EXHAUSTED", "سهم بررسی مستقل برای نامزدهای این ارجاع کافی نیست.")
        _budget_guard(book, fe=quota, seconds=seconds, verify_fe=0, verify_seconds=0, tools=0, models=1)
        reason = "INDEPENDENT_VERIFICATION_RESERVED"
    elif tool == ela.TOOL:
        if adaptive:
            _deny("P7_STAGE_LIMIT", "نمونه‌گیری تازه پس از آغاز مراحل تطبیقی مجاز نیست.")
        quota = ela.PROFILE_FE
        if book["free_fe"] is not None:
            verify_fe, verify_seconds, future_tools, future_models = 1, job["budget"]["verification_reserve_seconds"], 2, 3
            # Existing P2 also preserves its minimum solver quota of 500.
            _budget_guard(book, fe=quota + 500, seconds=seconds + 1, verify_fe=verify_fe,
                          verify_seconds=verify_seconds, tools=future_tools, models=future_models)
        reason = "P2_PROFILE_BUDGET_PRESERVED"
    elif adaptive and tool in {"run_solver", "run_python"}:
        _deny("P7_STAGE_LIMIT", "پس از شروع مراحل تطبیقی، اعزام مستقیم خارج از برنامه مجاز نیست.")
    elif current.get("fixed_method_requested"):
        # Match the direct-path admission check in the persisted execution plan.
        if phase == "direct":
            future_tools, future_models = 1, 2
        elif phase == "verification":
            future_models = 1
        if book["tools_remaining"] < future_tools or book["models_remaining"] < future_models:
            _deny("FIXED_METHOD_RESERVE_REQUIRED", "سهم بررسی مستقل یا گزارش نهایی باقی نمانده است.")
    plan = {"schema_version": "execution_plan.v1", "job_id": identity, "invocation_id": call["id"], "phase": phase,
            "message_id": call.get("message_id"), "status": "reserved", "policy_id": POLICY["policy_id"], "policy_sha256": POLICY_SHA256,
            "selector_policy_version": SELECTOR_VERSION, "selector_policy_sha256": SELECTOR_SHA256,
            "selector_applied": False, "problem_ref": (problem or {}).get("ref"), "problem_sha256": (problem or {}).get("sha256"),
            "problem_revision": (problem or {}).get("revision"), "evaluation_contract": problem_contract,
            "variable_order": (problem_contract or {}).get("variable_order"), "objective_sense": objective_sense,
            "routing_decision_ref": routing_ref, "routing_decision_sha256": (route or {}).get("sha256"),
            "prior_plan_ref": (previous or {}).get("ref"), "prior_plan_sha256": (previous or {}).get("sha256"),
            "user_request": {"execution_policy": current.get("execution_policy"), "fixed_method_requested": current.get("fixed_method_requested", False),
                             "review_formulation": current.get("review_formulation", False),
                             "formulation_review": json.loads(row["arguments"]).get("formulation_review"), "adaptive_stage": request,
                             "message_ref": next((m["id"] for m in reversed(db.messages(conn, identity)) if m.get("role") == "user"), None)},
            "eligible": (route or {}).get("eligible", []), "chosen": chosen, "peer": peer, "comparison_winner": winner,
            "quota": quota, "seconds": seconds, "invocation_reserved_seconds": row["reserved"], "seed": seed, "input_binding": input_binding, "ledger": book,
            "verification_reserve_fe": verify_fe, "verification_reserve_seconds": verify_seconds,
            "future_comparison_main_fe": reserve_fe, "future_comparison_main_seconds": reserve_seconds,
            "future_tools": future_tools, "future_model_calls": future_models,
            "future_model_active_seconds": future_models * job["budget"]["model_timeout_seconds"], "reason_code": reason,
            "start_kind": "fresh_worker" if phase in {"main", "comparison", "refinement", "direct"} else phase}
    if pair is not None:
        plan["comparison_pair"] = pair
    stored = _store_plan(conn, current, row, plan)
    if request is not None or (tool == "verify_solution" and adaptive):
        call["fe_remaining"] = quota
        call["timeout"] = seconds
    if request is not None:
        args["seed"] = seed
        if input_binding is not None:
            args["parameters"] = input_binding["effective_parameters"]
    return stored


def settle(conn, job, invocation_id):
    """Record each distinct durable outcome once. Unknown charges remain unresolved."""
    if job.get("execution_policy") != POLICY["policy_id"]:
        return None
    identity = job["job_id"]
    row = _row(conn, identity, invocation_id)
    if row["status"] == "reserved":
        return None
    plan_error = False
    try:
        plan = _plan_of(conn, identity, row)
    except (ValueError, KeyError, TypeError):
        plan = None
        plan_error = True
    count, complete, usage, data, result = _usage(row)
    key = db.digest({"status": row["status"], "reserved": row["reserved"], "result": result})
    prior = [p for p in db.refs(conn, identity, "execution_outcome") if p.get("invocation_id") == invocation_id]
    for old in prior:
        if old.get("invocation_outcome_sha256") == key and _intact(old):
            return old["ref"]
    if plan is None and row["tool"] not in COMPUTE:
        return None
    run = verification = None
    if plan is not None:
        if data.get("run_ref"):
            try:
                candidate = db.get_ref(conn, identity, data["run_ref"], {"run"})
            except db.RefError:
                candidate = None
            if (candidate and _intact(candidate) and candidate.get("invocation_id") == invocation_id
                    and candidate.get("problem_ref") == plan["problem_ref"]):
                run = candidate
        if data.get("verification_ref"):
            try:
                candidate = db.get_ref(conn, identity, data["verification_ref"], {"verification"})
            except db.RefError:
                candidate = None
            if (candidate and _intact(candidate) and candidate.get("invocation_id") == invocation_id
                    and candidate.get("problem_ref") == plan["problem_ref"]):
                verification = candidate
    quota = (plan or {}).get("quota")
    fully_settled = (complete and (not _count(quota) or count <= quota) and row["reserved"] == 0
                     and row["status"] not in {"reserved", "outcome_unknown"})
    binding_mismatch = plan_error or (bool(data.get("run_ref")) and run is None) or (bool(data.get("verification_ref")) and verification is None)
    if binding_mismatch:
        fully_settled = False
    if plan and plan["phase"] in {"comparison", "main", "refinement"} and row["status"] == "succeeded" and run is None:
        fully_settled = False
    try:
        book_after = ledger(conn, job, current_id=invocation_id, after=True)
    except (ValueError, KeyError, TypeError):
        book_after = {"coverage": "partial", "reason_code": "P7_EVIDENCE_INVALID"}
        fully_settled = False
    if not fully_settled:
        book_after.update(coverage="partial", total_fe=None)
    payload = {"schema_version": "execution_outcome.v1", "job_id": identity, "invocation_id": invocation_id,
               "invocation_outcome_sha256": key, "plan_ref": (plan or {}).get("ref"), "plan_sha256": (plan or {}).get("sha256"),
               "phase": (plan or {}).get("phase", "rejected"), "status": row["status"], "settled": fully_settled,
               "binding_status": "MISMATCH" if binding_mismatch else "BOUND" if run or verification else "NO_RESULT",
               "problem_ref": (plan or {}).get("problem_ref"), "problem_sha256": (plan or {}).get("problem_sha256"),
               "problem_revision": (plan or {}).get("problem_revision"), "usage": usage,
               "run_ref": (run or {}).get("ref"), "run_sha256": (run or {}).get("sha256"),
               "candidate_refs": (run or verification or {}).get("candidate_refs", []),
               "verification_ref": (verification or {}).get("ref"), "verification_sha256": (verification or {}).get("sha256"),
               "termination_reason": data.get("termination_reason") or ((result or {}).get("error") or {}).get("code"),
               "base_config_id": (run or {}).get("base_config_id"), "effective_config_id": (run or {}).get("effective_config_id"),
               "seed": (run or {}).get("seed"), "ledger_after": book_after,
               "supersedes_outcome_ref": prior[-1]["ref"] if prior else None}
    return db.add_ref(conn, identity, "execution_outcome", payload)


def model_summary(conn, job):
    """Give the central agent only its own compact stage evidence, no P6 recommendation."""
    from .adaptive_binding import _same_problem, verified_results

    identity = job["job_id"]
    try:
        plans = _plans(conn, identity)
        # History and cost belong to the job. A proposed peer, scores and winner
        # belong only to the current formulation, including its exact revision.
        ref = job.get("active_problem_ref")
        problem = db.get_ref(conn, identity, ref, {"problem"}) if ref else None
        active = [p for p in plans if p["phase"] in {"comparison", "main", "refinement"}
                  and problem and _same_problem(p, problem, explicit=True)]
        pilots = [p for p in active if p["phase"] == "comparison"]
        winner = _comparison_winner(conn, identity, pilots)
        stages = []
        for plan in active:
            outcome = _latest_outcome(conn, identity, plan)
            chosen = plan["chosen"]
            stages.append({"phase": plan["phase"], "solver_id": chosen["solver_id"], "config_id": chosen.get("config_id"),
                           "quota": plan["quota"], "seconds": plan["seconds"], "seed": plan["seed"],
                           "status": (outcome or {}).get("status", "reserved"), "settled": (outcome or {}).get("settled", False),
                           "candidate_refs": (outcome or {}).get("candidate_refs", [])})
            # The transcript drops old tool calls. Keep the actual, linked scores
            # visible to the agent even after main solve, verification and refinement.
            if plan.get("comparison_pair") and _pilot_score(conn, identity, plan) is None:
                stages[-1]["candidate_refs"] = []
                continue
            if (outcome and outcome["settled"] and outcome.get("binding_status") == "BOUND"
                    and outcome["status"] == "succeeded" and outcome.get("run_ref")):
                run = db.get_ref(conn, identity, outcome["run_ref"], {"run"})
                if (_intact(run) and run["sha256"] == outcome["run_sha256"]
                        and run["invocation_id"] == plan["invocation_id"] and run["problem_ref"] == plan["problem_ref"]):
                    stages[-1].update(run_ref=run["ref"], reported_objective_values=run["reported_objective_values"],
                                      used_fe=outcome["usage"].get("objective_evaluations"))
        pending = None
        if len(pilots) == 1 and len(active) == 1 and "comparison_pair" not in pilots[0]:
            first = pilots[0]
            pending = {key: first["peer"].get(key) for key in ("solver_id", "config_id")}
            pending.update(quota=first["quota"], seconds=first["seconds"], seed=first["seed"],
                           peer_solver_id=first["chosen"]["solver_id"], peer_config_id=first["chosen"]["config_id"])
        refs = []
        if problem:
            refs = [{"candidate_ref": item["candidate"]["ref"], "verification_ref": item["verification_ref"],
                     "phase": item["phase"]} for item in verified_results(conn, job, problem)]
        return {"policy": POLICY["policy_id"], "stages": stages, "pending_comparison": pending,
                "comparison_winner": {k: winner[k] for k in ("solver_id", "config_id")} if winner else None,
                "comparison_status": "COMPLETE" if winner else "INCOMPLETE" if pilots else "NOT_RUN",
                "verified_candidates": refs, "progress_switch_enabled": False}
    except (ValueError, KeyError, TypeError, AttributeError, IndexError, OverflowError):
        return {"policy": POLICY["policy_id"], "status": "P7_EVIDENCE_INVALID"}


def protected_actions(conn, job):
    """Keep the checking/final slots available between managed stages."""
    if job.get("execution_policy") != POLICY["policy_id"]:
        return None
    summary = model_summary(conn, job)
    if summary.get("status") == "P7_EVIDENCE_INVALID":
        return {"error": "P7_EVIDENCE_INVALID"}
    stages = summary["stages"]
    if not stages:
        return None
    latest = stages[-1]
    verified = {row["candidate_ref"] for row in summary["verified_candidates"]}
    pending_check = latest["phase"] in {"main", "refinement"} and bool(set(latest["candidate_refs"]) - verified)
    pending_main = latest["phase"] == "comparison"
    tools = 2 if pending_main else 1 if pending_check else 0
    verification_seconds = job["budget"]["verification_reserve_seconds"] if tools else 0
    # One final response is always reserved; a pending main/check may need
    # a later decision, for which the existing per-model timeout is reserved.
    model_slots = 3 if pending_main else 2 if pending_check else 1
    active_seconds = verification_seconds + model_slots * job["budget"]["model_timeout_seconds"]
    return {"tool_slots": tools, "active_seconds": active_seconds, "final_model_slots": 1}


def record_unadmitted(conn, job, message_id, call_id, tool, raw_arguments, reason):
    """Keep the original non-admission event in the chronological P7 trace."""
    if job.get("execution_policy") != POLICY["policy_id"]:
        return
    identity = job["job_id"]
    try:
        book = ledger(conn, job)
    except (ValueError, KeyError, TypeError, ArithmeticError):
        book = {"coverage": "partial", "total_fe": None, "reason_code": "P7_EVIDENCE_INVALID"}
    db.add_ref(conn, identity, "execution_rejection", {
        "schema_version": "execution_rejection.v1", "job_id": identity,
        "message_id": message_id, "tool_call_id": call_id, "phase": tool,
        "problem_ref": job.get("active_problem_ref"), "arguments_sha256": db.digest(raw_arguments),
        "policy_sha256": POLICY_SHA256, "reason_code": reason, "ledger": book,
    })
