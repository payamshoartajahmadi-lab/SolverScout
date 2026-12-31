"""Validate saved Agent evidence without solving or accessing the analyst's reference."""
from math import isfinite
import re

from p_mc_optimizer.agent import adaptive_binding, storage
from p_mc_optimizer.agent.problems import AgentProblem
from p_mc_optimizer.agent.problems.mealpy_solver import compatible_problem_input
from p_mc_optimizer.problems.registry import freeze_problem
from p_mc_optimizer.profiling.configuration import ConfigurationDecision, ConfigurationProfile
from p_mc_optimizer.selection.policies import derive_seed


def _require(condition, code):
    if not condition:
        raise ValueError(code)


def _finite(value):
    return type(value) in (int, float) and isfinite(value)


def _card(run, card):
    return (all(run[k] == card[k] for k in ("solver_id", "config_id", "catalog_hash", "qualification_sha256",
                                           "parameters"))
            and card.get("certificate_hash") == run.get("certificate_hash")
            and card["version"] == run["solver_version"] and card["evaluation_accounting"] == "metered")


def _profile(job, model, facts, seed, de, step, first):
    profile = facts["configuration_profile"]
    decision = facts["configuration_decision"]
    ConfigurationProfile.model_validate_json(storage.dump(profile))
    ConfigurationDecision.model_validate_json(storage.dump(decision))
    revision = freeze_problem(compatible_problem_input(AgentProblem.model_validate(model["problem"])),
                              problem_id=model["ref"], revision_no=model["revision"])
    _require(revision.problem_math_hash == profile["problem_math_hash"], "PROFILE_MATH_MISMATCH")
    source = profile["source"]
    summary = step["configuration_profile"]
    stages = facts["configuration_profile_stages"]
    _require(facts["configuration_policy"] == "ela_de_v1" and decision["route"] == "agent"
             and source["job_id"] == job and adaptive_binding._same_problem(source, model, explicit=True)
             and decision["catalog_hash"] == de["catalog_hash"] and decision["profile_sha256"] == profile["sha256"]
             and decision["profile_ref"] == profile["profile_ref"] == summary["profile_ref"] == first["profile_ref"]
             and first["decision_sha256"] == decision["sha256"], "PROFILE_BINDING")
    recommendation, = [x for x in decision["recommendations"] if x["implementation_id"] == de["solver_id"]]
    _require(summary["effective_config_id"] == recommendation["effective_config_id"] == de["config_id"]
             and recommendation["qualification_report_sha256"] == de["qualification_sha256"]
             and summary["reason"] == recommendation["reason"], "PROFILE_RECOMMENDATION")
    _require([s["known_started"] for s in stages] == [8, 492] and [s["phase"] for s in stages] == ["preflight", "profile"]
             and all(s["history_complete"] and s["seed"] == derive_seed(seed, profile["problem_math_hash"], s["phase"])
                     for s in stages) and stages[1]["seed"] == source["sampling_seed"]
             and stages[1]["history_sha256"] == source["history_sha256"] == summary["history_sha256"]
             and sum(s["known_started"] for s in stages) == step["usage"]["objective_evaluations"]
             == summary["new_objective_evaluations"] <= 500 and not summary["reused"], "PROFILE_SAMPLING")
    return dict(preflight_seed=stages[0]["seed"], profile_seed=stages[1]["seed"],
                de_proposed_config_id=recommendation["proposed_config_id"],
                de_proposed_population=recommendation["proposed_population"],
                de_effective_population=recommendation["effective_population"], p2_reason=recommendation["reason"])


def _adaptive(job, model, facts, seed, cards, steps, runs, verification):
    trace = facts["execution_trace"]
    plans = trace["plans"]
    phases = ["profile", "comparison", "comparison", "main", "verification"]
    _require(trace["execution_policy"] == "adaptive_v1" and not trace["rejections"]
             and [p["phase"] for p in plans] == phases and len(trace["outcomes"]) == len(plans), "ADAPTIVE_TRACE")
    for p, out, step in zip(plans, trace["outcomes"], steps, strict=True):
        _require(all(adaptive_binding._intact(r) and r["job_id"] == job
                     and adaptive_binding._same_problem(r, model, explicit=True) for r in (p, out))
                 and p["evaluation_contract"] == adaptive_binding.evaluation_contract(model)
                 and out["plan_ref"] == p["ref"] and out["plan_sha256"] == p["sha256"]
                 and out["phase"] == p["phase"] and out["status"] == "succeeded" and out["settled"] is True
                 and out["invocation_id"] == p["invocation_id"] == step["invocation_id"]
                 and out["usage"]["objective_evaluations"] == step["usage"]["objective_evaluations"], "ADAPTIVE_SETTLEMENT")
    _, left, right, main, check = plans
    _require(left["chosen"] == right["peer"] and right["chosen"] == left["peer"]
             and left["seconds"] == right["seconds"] == 10 and left["quota"] == right["quota"] == 500
             and all(c["pilot_500_compatible"] is True for c in cards.values())
             and _card(runs[0], cards["DE"]) and _card(runs[1], cards["ABC"]), "UNEQUAL_PILOTS")
    for plan, out, run in zip(plans[1:4], trace["outcomes"][1:4], runs, strict=True):
        _require(plan["seed"] == out["seed"] == seed and plan["quota"] == run["evaluation_limit"]
                 and plan["ref"] == run["execution_plan_ref"] and plan["sha256"] == run["execution_plan_sha256"]
                 and run["ref"] == out["run_ref"] and run["sha256"] == out["run_sha256"]
                 and _card(run, plan["chosen"]),
                 "ADAPTIVE_RUN")
    winner = min(runs[:2], key=lambda r: (r["reported_objective_values"][0], r["solver_id"], r["config_id"]))
    if winner is runs[0]:
        _require(runs[2]["profile_ref"] == winner["profile_ref"]
                 and runs[2]["decision_sha256"] == winner["decision_sha256"], "DE_WINNER_PROFILE")
    _require(main["comparison_winner"] == main["chosen"] and _card(winner, main["chosen"])
             and main["seconds"] == 30, "WRONG_PILOT_WINNER")
    last = trace["outcomes"][-1]
    _require(last["verification_ref"] == verification["ref"] and last["verification_sha256"] == verification["sha256"]
             and verification["execution_plan_ref"] == check["ref"] and check["quota"] == 1, "ADAPTIVE_VERIFICATION")
    return _profile(job, model, facts, seed, cards["DE"], steps[0], runs[0]) | {"pilot_winner": winner["solver_id"]}


def _bind(report, problem, seed, route, cards):
    # Fixed-route records bind the candidate via the run's candidate_refs and
    # the shared invocation_id. Only adaptive records additionally carry run_ref.
    facts, job, usage = report["facts"], report["job_id"], report["usage"]
    _require(route in ("A", "F-DE", "F-ABC") and report["status"] == "completed"
             and report["termination_reason"] == "final_answer" and facts["identity"]["job_id"] == job
             and usage["live_api_attempts"] == 0 and usage["evaluation_coverage"] == "complete", "INVALID_JOB")
    adaptive = route == "A"
    records = facts["records"]
    _require(len({r["ref"] for r in records}) == len(records), "DUPLICATE_REFERENCE")
    model, = [r for r in records if r["kind"] == "problem"]
    expected = AgentProblem.model_validate(problem).model_dump(mode="json")
    _require(model == facts["problem"] and model["ref"] == facts["problem_ref"] == report["final"]["problem_ref"]
             and model["sha256"] == storage.digest(expected) == storage.digest(model["problem"]), "PROBLEM_MISMATCH")
    runs = [r for r in records if r["kind"] == "run"]
    candidates = [r for r in records if r["kind"] == "candidate"]
    verification, = [r for r in records if r["kind"] == "verification"]
    _require(all(adaptive_binding._intact(r) and adaptive_binding._same_problem(r, model, explicit=adaptive)
                 for r in [*runs, *candidates, verification]), "RECORD_BINDING")
    steps = [s for s in facts["steps"] if s["tool"] in ("profile_problem", "run_solver", "verify_solution")]
    quotas = [500, 500, 4499] if adaptive else [5999]
    run_steps = steps[1:-1] if adaptive else steps[:-1]
    _require(len(runs) == len(candidates) == len(quotas) and steps[-1]["tool"] == "verify_solution"
             and (not adaptive or steps[0]["tool"] == "profile_problem")
             and all(s["tool"] == "run_solver" for s in run_steps)
             and all(s["status"] == "succeeded" and s["usage"]["evaluation_accounting"] == "metered"
                     and type(s["usage"]["objective_evaluations"]) is int and s["usage"]["objective_evaluations"] > 0
                     and _finite(s["usage"]["compute_seconds"]) and s["usage"]["compute_seconds"] >= 0 for s in steps),
             "INVALID_STEPS")
    for run, candidate, step, quota in zip(runs, candidates, run_steps, quotas, strict=True):
        fe = step["usage"]["objective_evaluations"]
        _require(run["origin"] == "registered_solver" and run["status"] == "succeeded" and run["trusted"] is True
                 and run["history_complete"] is True and re.fullmatch("[a-f0-9]{64}", run["history_sha256"])
                 and run["evaluation_limit"] == quota and run["seed"] == seed
                 and run["usage"]["objective_evaluations"] == fe == run["successful_evaluations"] <= quota
                 and (quota != 500 or fe == quota) and run["implementation_id"] == run["solver_id"]
                 and run["config_id"] == run["base_config_id"] == run["effective_config_id"], "RUN_INCOMPLETE")
        value, = run["reported_objective_values"]
        _require(_finite(value) and run["candidate_refs"] == [candidate["ref"]]
                 and (not adaptive or candidate["run_ref"] == run["ref"])
                 and candidate["reported_objective_values"] == [value]
                 and step["invocation_id"] == run["invocation_id"] == candidate["invocation_id"]
                 and set(candidate["values"]) == {v["name"] for v in expected["variables"]}
                 and all(_finite(candidate["values"][v["name"]]) and v["lower"] <= candidate["values"][v["name"]] <= v["upper"]
                         for v in expected["variables"]), "CANDIDATE_BINDING")
    run, candidate = runs[-1], candidates[-1]
    check, = verification["candidates"]
    selected = facts["selected"]
    objective, = check["objective_values"]
    tolerances = expected["tolerances"]
    limit = tolerances["objective_atol"] + tolerances["objective_rtol"] * abs(objective)
    _require(_finite(objective) and abs(objective - run["reported_objective_values"][0]) <= limit
             and report["final"]["answer_type"] == "computed_result" and check["status"] == verification["verification_status"] == "verified_feasible"
             and verification["target_ref"] == run["ref"] and verification["candidate_refs"] == [candidate["ref"]]
             and check["values"] == candidate["values"] and not check["errors"] and not check["failed_constraint_count"]
             and all(d["passed"] for d in check["domains"]) and steps[-1]["invocation_id"] == verification["invocation_id"]
             and steps[-1]["usage"]["objective_evaluations"] == 1 and selected["verification_ref"] == verification["ref"]
             and selected["candidate"] == candidate and selected["run"] == run and selected["check"] == check
             and report["final"]["result_refs"] == [run["ref"]]
             and report["final"]["verification_refs"] == [verification["ref"]], "VERIFICATION_BINDING")
    extras = dict(pilot_winner=None, profile_seed=None, preflight_seed=None, p2_reason=None)
    if adaptive:
        bound = facts["result_binding"]["selected"]
        _require(bound["phase"] == "main" and bound["objective_value"] == objective
                 and bound["values"] == candidate["values"] and bound["seed"] == seed
                 and all(bound[k] == run[k] for k in ("config_id", "solver_id", "catalog_hash"))
                 and check["candidate_ref"] == candidate["ref"] and check["candidate_sha256"] == candidate["sha256"]
                 and all(bound[k + "_ref"] == row["ref"] and bound[k + "_sha256"] == row["sha256"]
                         for k, row in (("run", run), ("candidate", candidate), ("verification", verification))),
                 "RESULT_BINDING")
        extras.update(_adaptive(job, model, facts, seed, cards, steps, runs, verification))
    else:
        _require(not facts.get("execution_trace") and not facts.get("configuration_profile")
                 and _card(run, cards[route[2:]]), "FIXED_CONFIGURATION")
    costs = {}
    groups = {"profile": steps[:1] if adaptive else [], "pilot": run_steps[:-1],
              "solve": run_steps[-1:], "verify": steps[-1:]}
    for phase, rows in groups.items():
        costs[phase + "_fe"] = sum(s["usage"]["objective_evaluations"] for s in rows)
        costs[phase + "_seconds"] = sum(s["usage"]["compute_seconds"] for s in rows)
    _require(sum(costs[k + "_fe"] for k in groups) == usage["known_objective_evaluations"] <= 6000, "USAGE_MISMATCH")
    return dict(job_id=job, run_ref=run["ref"], candidate_ref=candidate["ref"], verification_ref=verification["ref"],
                solver_id=run["solver_id"], config_id=run["config_id"], verified_objective=objective,
                de_effective_config_id=runs[0]["config_id"] if route != "F-ABC" else None, **extras, **costs)


def bind(report, *, problem, seed, route, cards):
    """Admit only an independently verified result attached to this route's exact records."""
    try:
        return _bind(report, problem, seed, route, cards)
    except (KeyError, TypeError, IndexError, AttributeError, OverflowError) as exc:
        raise ValueError("MALFORMED_REPORT") from exc
    except ValueError as exc:
        if str(exc).isupper() and " " not in str(exc):
            raise
        raise ValueError("MALFORMED_REPORT") from exc
