"""P11 read-only replay. No production dispatch hook, solver or budget mutation."""

from p_mc_optimizer.catalog.budget_policy import ALLOWLIST

from . import adaptive_binding as binding, adaptive_execution as ae, routing, storage as db
from .problems.scipy_solver import SLSQP
from .progress_history import evaluate_history


POLICY_SHA256 = "0ee645958ee049698befdf108bbc141713f3b79acc9d3ccf61f7f890c8dc6d81"
KIND = "synthetic_contract"
SCHEMA = "progress_observation.v2"


def _require(ok, reason):
    if not ok:
        raise db.RefError(reason, "شاهد کافی برای این تصمیم فرضی ثبت نشده است.")


def _identity(card):
    return {k: card[k] for k in ("solver_id", "config_id", "version", "catalog_hash") if k in card}


def _qualified(route, card):
    admitted = ae._card(route, card["solver_id"], card["config_id"])
    # P5 omits availability on eligible options. Only horizon-controlled cards
    # require a separate numeric-policy certificate in addition to qualification.
    hashes = ["config_id", "catalog_hash", "qualification_sha256"]
    if card["solver_id"] in ALLOWLIST or card.get("certificate_hash") is not None:
        hashes.append("certificate_hash")
    _require(admitted == card and card.get("available", True) is True
             and isinstance(card.get("version"), str) and card["version"]
             and all(isinstance(card.get(k), str) and routing.SHA256.fullmatch(card[k])
                     for k in hashes),
             "P11_CARD_INVALID")
    return ae._minimum(card)


def _check_settlements(conn, identity, plans, trace):
    """An old settlement cannot attest to a changed reservation or a different charge."""
    expected_tools = {"main": "run_solver", "comparison": "run_solver", "verification": "verify_solution",
                      "profile": ae.ela.TOOL}
    owners = {p["invocation_id"] for p in plans}
    recorded = {ref for ref, tool in conn.execute(
        "SELECT id,tool FROM agent_invocations WHERE job=?", (identity,)) if tool in ae.COMPUTE}
    _require(owners == recorded and len(owners) == len(plans), "P7_RESERVATION_CONFLICT")
    prior = {}
    for plan in plans:
        _require(plan["prior_plan_ref"] == prior.get("ref")
                 and plan["prior_plan_sha256"] == prior.get("sha256"), "P11_WRONG_BOUNDARY")
        prior = plan
        ref, phase = plan["invocation_id"], plan["phase"]
        outcome = binding._settled_outcome(trace["outcomes"], plan)
        result = binding._terminal_invocation(conn, identity, ref, expected_tools[phase])
        _require(outcome and result and result["status"] == "succeeded"
                 and outcome["job_id"] == identity and outcome["invocation_id"] == ref
                 and outcome["phase"] == phase and outcome["status"] == result["status"]
                 and outcome["usage"] == result["usage"], "P11_SETTLEMENT_MISMATCH")
        owner = ae._row(conn, identity, ref)
        key = db.digest({"status": owner["status"], "reserved": owner["reserved"], "result": result})
        usage = result["usage"]
        _require(key == outcome["invocation_outcome_sha256"] and usage["evaluation_accounting"] == "metered"
                 and ae._count(usage["objective_evaluations"]) and 0 < usage["objective_evaluations"] <= plan["quota"]
                 and ae._number(usage["compute_seconds"]) and usage["compute_seconds"] <= plan["seconds"],
                 "P11_SETTLEMENT_MISMATCH")
        if phase == "verification":
            # A later recheck must not hide a missing or corrupted earlier record.
            try:
                check = db.get_ref(conn, identity, outcome.get("verification_ref"), {"verification"})
            except db.RefError:
                check = None
            _require(check and binding._intact(check) and check["sha256"] == outcome["verification_sha256"]
                     and check["execution_plan_ref"] == plan["ref"] and check["execution_plan_sha256"] == plan["sha256"]
                     and check["invocation_id"] == ref and check["candidate_refs"] == outcome["candidate_refs"]
                     and binding._record_data_matches(check, result["data"], "verification_ref"),
                     "P11_MAIN_VERIFICATION_MISMATCH")


def _bound_stage(conn, identity, problem, plan, trace, environment):
    """Require the same settled tool/run identity for a pilot and for the main run."""
    outcome = binding._settled_outcome(trace["outcomes"], plan)
    _require(outcome and outcome["status"] == "succeeded" and outcome["binding_status"] == "BOUND",
             "P11_NOT_SETTLED")
    run = binding._bound_run(conn, identity, problem, plan, outcome)
    chosen = plan["chosen"]
    _require(run and run.get("implementation_id") == chosen["implementation_id"]
             and run.get("qualification_sha256") == chosen["qualification_sha256"]
             and run.get("certificate_hash") == chosen.get("certificate_hash")
             and run.get("runtime_fingerprint") == environment
             and all(outcome.get(key) == run[key] for key in ("base_config_id", "effective_config_id", "seed")),
             "P11_RUN_MISMATCH")
    return outcome, run


def _boundary(conn, job, problem, fixture, trace):
    identity = job["job_id"]
    # Re-read plan owners. Never let a summary or selector recommendation stand in for them.
    plans = ae._plans(conn, identity)
    _require(plans == trace["plans"] and all(
        p["policy_sha256"] == ae.POLICY_SHA256 and p["selector_applied"] is False
        and binding._same_problem(p, problem, explicit=True) for p in plans), "P11_VERSION_MISMATCH")
    main = [p for p in plans if p["phase"] == "main"]
    _require(len(main) == 1 and all(p["phase"] in {"profile", "comparison", "main", "verification"}
                                   for p in plans)
             and all(p["phase"] == "verification" for p in plans[plans.index(main[0]) + 1:]),
             "P11_WRONG_BOUNDARY")
    _check_settlements(conn, identity, plans, trace)
    plan = main[0]
    route = db.get_ref(conn, identity, plan["routing_decision_ref"], {"routing_decision"})
    requirement = problem.get("routing_requirement", "auto")
    _require(job.get("fixed_method_requested") is False
             and plan["user_request"]["fixed_method_requested"] is False
             and requirement in {"auto", "global_approximate"} and route["routing_requirement"] == requirement
             and route["family"] not in {"linear", "mixed_integer_linear", "assignment"}
             and not problem.get("assignment_binding"), "P7_FIXED_OR_EXACT")
    classification = routing.classify_problem(problem, requirement=requirement)
    _require(db.digest(problem["problem"]) == problem["sha256"]
             and classification["family"] in {"bounded_continuous", "smooth_nonlinear"}
             and route["family"] == classification["family"] and route["evidence"] == classification["evidence"]
             and ae._stage_scope(route, problem) and route["hard_fe"] is True
             and plan["objective_sense"] == problem["problem"]["objectives"][0]["sense"],
             "P7_SCOPE_UNSUPPORTED")
    cards = route["eligible"]
    _require(cards == plan["eligible"] and fixture["cards_sha256"] == db.digest(cards)
             and route["environment_fingerprint"] == route["frozen_environment_fingerprint"]
             == job["runtime_environment"]["fingerprint"], "P11_SNAPSHOT_MISMATCH")
    current = plan["chosen"]
    _require(plan["quota"] >= _qualified(route, current), "P7_STARTUP_BUDGET")
    pilots = [p for p in plans if p["phase"] == "comparison"]
    if pilots:
        _require(len(pilots) == 2 and ae._card_key(pilots[0]["chosen"]) != ae._card_key(pilots[1]["chosen"]),
                 "P7_COMPARISON_MISMATCH")
        for pilot in pilots:
            card = pilot["chosen"]
            pilot_route = db.get_ref(conn, identity, pilot["routing_decision_ref"], {"routing_decision"})
            _require(card["version"] == current["version"], "P11_VERSION_MISMATCH")
            _require(pilot["eligible"] == pilot_route["eligible"] == cards
                     and pilot_route["environment_fingerprint"] == pilot_route["frozen_environment_fingerprint"]
                     == route["environment_fingerprint"]
                     and pilot["objective_sense"] == plan["objective_sense"] and pilot["seed"] == job["base_seed"]
                     and card["catalog_hash"] == current["catalog_hash"]
                     and card.get("pilot_500_compatible") is True and pilot["quota"] >= _qualified(route, card),
                     "P7_COMPARISON_MISMATCH")
            _bound_stage(conn, identity, problem, pilot, trace, route["environment_fingerprint"])
        _require(ae._comparison_winner(conn, identity, pilots) == plan["comparison_winner"] == current,
                 "P7_COMPARISON_MISMATCH")
    outcome, run = _bound_stage(conn, identity, problem, plan, trace, route["environment_fingerprint"])
    return plan, route, outcome, run


def _check_main_verification(conn, problem, trace, main, run, result):
    """Require a verified main when checks exist, independent of additional pilot checks."""
    # _boundary permits only verification plans after main. Use those independent
    # reservations, not the presence of a (possibly deleted) verification record.
    checks = trace["plans"][trace["plans"].index(main) + 1:]
    if not checks:
        return
    expected = {}
    links = (result or {}).get("verified", [])
    verified = {link["candidate_ref"]: (link["verification_ref"], link["verification_sha256"]) for link in links}
    for check in checks:
        outcome = binding._settled_outcome(trace["outcomes"], check)
        _require(outcome and outcome["binding_status"] == "BOUND" and outcome["candidate_refs"],
                 "P11_MAIN_VERIFICATION_MISMATCH")
        for ref in outcome["candidate_refs"]:
            expected.setdefault(ref, []).append((outcome["verification_ref"], outcome["verification_sha256"]))
    for ref, history in expected.items():
        # result_binding only attests to the last check. Validate earlier links
        # against the same candidate and run, even when the recheck is valid.
        _require(verified.get(ref) == history[-1], "P11_MAIN_VERIFICATION_MISMATCH")
        if len(history) > 1:
            candidate = db.get_ref(conn, main["job_id"], ref, {"candidate"})
            origin = db.get_ref(conn, main["job_id"], candidate["run_ref"], {"run"})
            matching = {(v["ref"], v["sha256"]) for v, _ in binding._verified_checks(
                conn, main["job_id"], problem, origin, candidate, trace["outcomes"])}
            _require(set(history) <= matching, "P11_MAIN_VERIFICATION_MISMATCH")
    _require(any(
        link["phase"] == "main" and link["plan_ref"] == main["ref"] and link["plan_sha256"] == main["sha256"]
        and link["run_ref"] == run["ref"] and link["run_sha256"] == run["sha256"]
        and link["candidate_ref"] in expected for link in links), "P11_MAIN_VERIFICATION_MISMATCH")


def _next_step(conn, job, problem, policy, fixture, trace, plan, route, evidence, result):
    chosen = plan["chosen"]
    card = chosen
    action, reason = "continue", "P11_PROGRESS_SUFFICIENT"
    source = None
    if evidence["switch_considerable"]:
        peers = [c for c in route["eligible"] if c["solver_id"].startswith("mealpy:")
                 and c["solver_id"] != chosen["solver_id"]]
        if peers:
            _require(fixture["previous_switches"] < policy["max_switches"], "P11_SWITCH_LIMIT")
            _require(len(peers) == 1, "P11_AMBIGUOUS_ALTERNATIVE")
            card, = peers
            _require(card["catalog_hash"] == chosen["catalog_hash"]
                     and card["config_id"] != chosen["config_id"], "P11_SNAPSHOT_MISMATCH")
            _require(card["version"] == chosen["version"], "P11_VERSION_MISMATCH")
            action, reason = "switch", "P11_SLOW_DISTINCT_METHOD"
        else:
            _require(any(c["solver_id"] == SLSQP for c in route["eligible"]), "P11_NO_ALTERNATIVE")
            card = ae._card(route, SLSQP, None, catalog=False)
            selected = (result or {}).get("selected")
            _require(route["routing_requirement"] == "auto" and card.get("available", True) is True
                     and route["evidence"]["smoothness_established"] is True
                     and selected and selected["plan_ref"] == plan["ref"], "P7_REFINEMENT_SOURCE_INVALID")
            args = {"solver_id": SLSQP, "adaptive_stage": {"phase": "refinement",
                                                          "source_candidate_ref": selected["candidate_ref"]}}
            source = binding.prepare_refinement(conn, job, problem, args, plan)
            action, reason = "refine", "P11_SLOW_VERIFIED_LOCAL"
    minimum = len(source["variable_order"]) + 1 if source else _qualified(route, card)
    _require(policy["next_fe"] >= minimum, "P7_STARTUP_BUDGET")
    reserve = policy["reserve"]
    seconds = policy["next_seconds"]
    _require(seconds <= job["budget"]["per_tool_seconds"], "P7_BUDGET_EXHAUSTED")
    ae._budget_guard(trace["ledger"], fe=policy["next_fe"], seconds=seconds,
                     verify_fe=reserve["verification_fe"],
                     verify_seconds=max(reserve["verification_seconds"], job["budget"]["verification_reserve_seconds"]),
                     tools=reserve["tool_slots"], models=reserve["model_slots"])
    return {"action": action, "reason_code": reason, "target": _identity(card),
            "start_kind": "verified_point" if source else "fresh_worker",
            "seed": fixture["next_seed"], "input_binding": source,
            "quota": policy["next_fe"], "seconds": seconds}


def _observe(conn, job, problem, policy, trace, result):
    fixture = job["progress_fixture"]
    row = {"schema_version": SCHEMA, "data_kind": KIND, "policy_sha256": POLICY_SHA256,
           "job_id": job["job_id"], "problem_ref": problem["ref"], "problem_sha256": problem["sha256"],
           "problem_revision": problem["revision"], "applied": False, "worker_dispatches": 0,
           "trace_sha256": db.digest(trace), "result_sha256": db.digest(result),
           "ledger_sha256": db.digest(trace["ledger"]), "action": "stop", "target": None,
           "start_kind": "none", "seed": None, "input_binding": None, "progress": None}
    try:
        _require(db.digest(policy) == fixture["policy_sha256"] == POLICY_SHA256
                 and ae.POLICY_SHA256 == policy["p7_policy_sha256"]
                 and job["execution_policy"] == ae.POLICY["policy_id"], "P11_VERSION_MISMATCH")
        _require(job["status"] == "running" and job["cancel_requested"] is False, "P7_EXECUTION_STOPPED")
        _require(ae._count(fixture["previous_switches"]) and ae._count(fixture["next_seed"])
                 and fixture["next_seed"] < 2**32, "P11_INVALID_HISTORY")
        book = trace["ledger"]
        _require(book["coverage"] == "complete" and not book["unresolved"]
                 and not book["unknown_fe_charged"] and not book["unknown_fe_unbounded"]
                 and not book["reserved_fe"] and not book["unknown_compute_seconds_charged"]
                 and not book["unknown_active_seconds_charged"], "P7_RESERVATION_CONFLICT")
        plan, route, outcome, run = _boundary(conn, job, problem, fixture, trace)
        _check_main_verification(conn, problem, trace, plan, run, result)
        row.update(plan_ref=plan["ref"], plan_sha256=plan["sha256"], run_ref=run["ref"], run_sha256=run["sha256"],
                   outcome_ref=outcome["ref"], outcome_sha256=outcome["sha256"],
                   history_sha256=run.get("progress_history_sha256"), current=_identity(plan["chosen"]),
                   threshold=policy["threshold"], sense=plan["objective_sense"])
        progress = evaluate_history(run, outcome["usage"], sense=plan["objective_sense"], policy=policy)
        row["progress"] = progress
        _require(progress["status"] == "EVALUATED", progress["reason_code"])
        row.update(_next_step(conn, job, problem, policy, fixture, trace, plan, route, progress, result))
    except db.RefError as error:
        row["reason_code"] = error.code
    except (ValueError, KeyError, TypeError, IndexError, AttributeError, ArithmeticError):
        row["reason_code"] = "P11_INVALID_EVIDENCE"
    return dict(row, sha256=db.digest(row))


def replay(conn, job_id, policy):
    """Derive a single immutable observation from an explicitly synthetic SQLite snapshot.

    Read only. No raw job mutation, no new reservation and no P6 suggestion.
    The returned facts can be rendered by the ordinary report and assistant views.
    """
    job = db.get_job(conn, job_id)
    _require(job["job_id"] == job_id and (job.get("progress_fixture") or {}).get("data_kind") == KIND,
             "P11_SYNTHETIC_ONLY")
    problem = db.get_ref(conn, job_id, job["active_problem_ref"], {"problem"})
    trace = binding.execution_trace(conn, job)
    result, selected, _ = binding.result_binding(conn, job, problem, trace)
    # Keep decision inputs outside the replaceable row. Its trace_sha256 now
    # covers the original state even for stops that did not consume a seed.
    fixture = job["progress_fixture"]
    trace["progress_context"] = {
        "status": job.get("status"), "cancel_requested": job.get("cancel_requested"),
        "previous_switches": fixture.get("previous_switches"), "next_seed": fixture.get("next_seed"),
    }
    trace["progress_observation"] = _observe(conn, job, problem, policy, trace, result)
    return {"problem_ref": problem["ref"], "problem": problem, "execution_trace": trace,
            "result_binding": result, "selected": selected}


def saved_observation(facts, identity=None):
    """The report and the chat share this projection. Never infer again on read."""
    trace = facts.get("execution_trace") or {}
    row = trace.get("progress_observation")
    if not isinstance(row, dict):
        return None
    try:
        job_id = row["job_id"]
        problem = facts["problem"]
        context = trace.get("progress_context")
        # Older archives retain their results and usage, but cannot attest
        # to a hypothetical decision without its independent context.
        if not isinstance(context, dict) or not {
                "status", "cancel_requested", "previous_switches", "next_seed"}.issubset(context):
            return None
        if row["action"] != "stop" and (context["status"] != "running" or context["cancel_requested"] is not False
                                        or row["seed"] != context["next_seed"]):
            return None
        if (row["schema_version"] != SCHEMA or row["policy_sha256"] != POLICY_SHA256
                or row["data_kind"] != KIND or row["applied"] is not False or row["worker_dispatches"] != 0
                or row["action"] not in ("stop", "continue", "switch", "refine")
                or (identity is not None and job_id != identity)
                or ("identity" in facts and facts["identity"].get("job_id") != job_id)
                or (facts.get("result_binding") and facts["result_binding"].get("job_id") != job_id)
                or row["problem_ref"] != facts["problem_ref"] or not binding._same_problem(row, problem, explicit=True)
                or problem["sha256"] != db.digest(problem["problem"])
                or not binding._intact(row) or row["ledger_sha256"] != db.digest(trace["ledger"])
                or row["trace_sha256"] != db.digest({k: v for k, v in trace.items() if k != "progress_observation"})
                or row["result_sha256"] != db.digest(facts.get("result_binding"))
                or any(p["job_id"] != job_id for p in trace["plans"])):
            return None
        target = row["target"]
        movement = row["progress"] or {}
        return {"data_kind": KIND, "applied": False, "worker_dispatches": 0,
                "action": row["action"], "reason_code": row["reason_code"],
                "start_kind": row["start_kind"], "seed": row["seed"],
                "target": _identity(target) if target else None,
                "relative_improvement": movement.get("relative_improvement"), "threshold": row.get("threshold"),
                "window": [{"fe": p["fe"], "best_feasible": p["best_feasible"]} for p in movement.get("window", [])]}
    except (ValueError, KeyError, TypeError, ArithmeticError, AttributeError):
        return None
