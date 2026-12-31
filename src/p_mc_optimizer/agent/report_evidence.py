"""Read-only evidence binding shared by chat, the workspace and report exports."""
from . import adaptive_binding, storage as db
from .problems.executable import executable_problem_sha256, is_executable
from .workspace_read import answer_projection, presentation_from_report, verification_summary


def _pick(record, *keys):
    return {key: record[key] for key in keys if key in record}


def _stage_record(plan, outcome, records, steps, problem, *, legacy):
    """Only an intact settlement can identify the record produced by this invocation."""
    kind = "verification" if plan["phase"] == "verification" else "run"
    record = records.get(outcome.get(f"{kind}_ref"))
    # The earliest P7 snapshots have the same plan, outcome and record hashes
    # but predate binding_status. Never accept a mismatch on a producing record.
    if not record or outcome.get("binding_status", "BOUND" if legacy else None) != "BOUND":
        return None
    if (record.get("kind") != kind
            or record.get("job_id", plan["job_id"]) != plan["job_id"]
            or record["sha256"] != outcome.get(f"{kind}_sha256") or not adaptive_binding._intact(record)
            or not adaptive_binding._same_problem(record, problem, explicit=True)
            or record.get("execution_plan_ref") != plan["ref"]
            or record.get("execution_plan_sha256") != plan["sha256"]
            or record.get("invocation_id") != plan["invocation_id"]
            or record.get("candidate_refs") != outcome.get("candidate_refs")):
        return None
    if steps is not None:
        step = steps.get(plan["invocation_id"], {})
        tool = "run_python" if record.get("solver_id") == "python.generated" else "run_solver"
        if kind == "verification":
            tool = "verify_solution"
        if (step.get("tool") != tool or step.get("status") != outcome["status"]
                or step.get("usage") != outcome.get("usage")):
            return None
    if kind == "run":
        chosen = plan.get("chosen") or {}
        if (record.get("status") != outcome["status"]
                or any(record.get(k) != chosen[k] for k in ("solver_id", "config_id") if k in chosen)):
            return None
    return record


def _selected_is_bound(facts, selected, records, settled):
    """Do not restore an untrusted method or score from a second copy in the answer."""
    try:
        run, plan = settled[selected["run_ref"]]
        verification, _ = settled[selected["verification_ref"]]
        candidate = records[selected["candidate_ref"]]
        row = facts["selected"]
        if "presentation" in facts:
            cached = facts["presentation"]
            expected = {
                "problem_ref": facts["problem_ref"], "presented_candidate_ref": candidate["ref"],
                "presented_run_ref": run["ref"], "solution": candidate.get("solution", candidate.get("values")),
                "objective_values": row["check"]["objective_values"],
                **verification_summary(row["check"], candidate, run),
            }
            if not isinstance(cached, dict) or db.digest(_pick(cached, *expected)) != db.digest(expected):
                return False
        return (run["kind"] == "run" and verification["kind"] == "verification"
                and selected["phase"] == plan["phase"] and selected["plan_ref"] == plan["ref"]
                and selected["plan_sha256"] == plan["sha256"]
                and candidate["kind"] == "candidate" and adaptive_binding._intact(candidate)
                and adaptive_binding._same_problem(candidate, facts["problem"], explicit=True)
                and candidate["invocation_id"] == run["invocation_id"]
                and candidate["execution_plan_ref"] == plan["ref"]
                and candidate["execution_plan_sha256"] == plan["sha256"]
                and candidate["run_ref"] == run["ref"] and candidate["ref"] in run["candidate_refs"]
                and verification["target_ref"] in {run["ref"], candidate["ref"]}
                and any(db.digest(row["check"]) == db.digest(check) for check in verification["candidates"])
                and row["check"]["candidate_ref"] == candidate["ref"]
                and row["check"]["candidate_sha256"] == candidate["sha256"]
                and db.digest(row["candidate"]) == db.digest(candidate) and db.digest(row["run"]) == db.digest(run)
                and verification["sha256"] == selected["verification_sha256"]
                and db.digest(adaptive_binding._link(row)) == db.digest(selected))
    except (KeyError, TypeError, IndexError, ValueError, OverflowError):
        return False


def comparison_metadata(facts, plan):
    """Only attribute a reason to an intact comparison of this job and revision."""
    pair = plan.get("comparison_pair")
    problem = facts.get("problem") or {}
    if (not isinstance(pair, dict) or plan.get("phase") != "comparison" or plan.get("kind") != "execution_plan"
            or not problem.get("ref") or problem["ref"] != facts.get("problem_ref")
            or not plan.get("job_id") or plan["job_id"] != (facts.get("identity") or {}).get("job_id")
            or not adaptive_binding._same_problem(plan, problem, explicit=True) or not adaptive_binding._intact(plan)
            or type(pair.get("position")) is not int or pair["position"] not in (1, 2)
            or not isinstance(pair.get("reason"), str)):
        return None
    return _pick(pair, "position", "reason")


def selection_evidence(facts, identity):
    """Project the saved decision, never rerank pilots or expose invocation arguments."""
    problem = facts.get("problem") or {}
    if (not problem.get("ref") or problem["ref"] != facts.get("problem_ref")
            or (facts.get("identity") or {}).get("job_id", identity) != identity):
        return {}

    def current(row):
        return (row.get("job_id") == identity and row.get("problem_ref") == problem["ref"]
                and row.get("problem_sha256") == problem.get("sha256")
                and row.get("problem_revision") == problem.get("revision"))

    data = {}
    route = next((r for r in reversed((facts.get("routing_decision") or {}).get("decisions", []))
                  if current(r) and r.get("decision") == "dispatch"), None)
    if route:
        data["routing"] = _pick(route, "family", "routing_requirement", "reason_codes")
    profile = facts.get("configuration_profile") or {}
    if profile.get("profile_ref") and current(profile.get("source") or {}):
        brief = next((step["configuration_profile"] for step in facts.get("steps", [])
                      if step.get("tool") == "profile_problem" and step.get("status") == "succeeded"
                      and (step.get("configuration_profile") or {}).get("profile_ref") == profile["profile_ref"]), {})
        data["profile"] = _pick(brief, "status", "sample_count", "interaction_strength", "quadratic_model_r2",
                                "implementation_id", "proposed_config_id", "effective_config_id", "reason")
        data["profile"]["stages"] = [_pick(stage, "phase", "known_started", "history_complete")
                                      for stage in facts.get("configuration_profile_stages", [])]

    trace = facts.get("execution_trace") or {}
    if not trace:
        return data
    if trace.get("progress_observation"):
        from .progress_replay import saved_observation

        if observation := saved_observation(facts, identity):
            data["progress_replay"] = observation
    outcomes = trace.get("outcomes", [])
    records = {r["ref"]: r for r in facts.get("records", [])
               if r.get("problem_ref") == problem["ref"] and r.get("ref") and r.get("sha256")}
    steps = None
    if "steps" in facts:
        steps = {s["invocation_id"]: s for s in facts["steps"] if s.get("invocation_id")}
    legacy = bool(steps) and all(o.get("schema_version") == "execution_outcome.v1" and "binding_status" not in o
                                 for o in outcomes if o.get("run_ref") or o.get("verification_ref"))
    settled = {}
    for plan in trace.get("plans", []):
        if not current(plan) or not plan.get("ref") or not plan.get("phase") or not plan.get("invocation_id"):
            continue
        stage = {"phase": plan["phase"]}
        data.setdefault("stages", []).append(stage)
        # Keep uncertainty visible even for older reports without verifiable payloads.
        latest = next((r for r in reversed(outcomes) if r.get("plan_ref") == plan["ref"]), None)
        if (latest and current(latest) and latest.get("invocation_id") == plan["invocation_id"]
                and latest.get("plan_sha256") == plan.get("sha256") and latest.get("status") == "outcome_unknown"):
            unknown_usage = latest.get("usage") if adaptive_binding._intact(latest) else {}
            stage.update(status="outcome_unknown", settled=False, usage=_pick(
                unknown_usage or {}, "objective_evaluations", "evaluation_accounting", "compute_seconds"))
        if plan.get("kind") != "execution_plan" or not adaptive_binding._intact(plan):
            continue
        stage.update(_pick(plan, "quota", "seconds", "seed", "reason_code"))
        pair = comparison_metadata(facts, plan)
        if pair and pair["position"] == 1:
            data["comparison_reason"] = pair["reason"]
        if plan.get("chosen"):
            stage["planned"] = _pick(plan["chosen"], "solver_id", "config_id")
        if plan.get("reason_code") == "COMPARISON_WINNER_MAIN" and plan.get("comparison_winner"):
            data["comparison_winner"] = _pick(plan["comparison_winner"], "solver_id", "config_id")
        outcome = adaptive_binding._settled_outcome(outcomes, plan)
        if (not outcome or not current(outcome) or outcome.get("kind") != "execution_outcome"
                or outcome.get("phase") != plan["phase"]
                or outcome.get("invocation_id") != plan["invocation_id"] or outcome.get("status") == "outcome_unknown"):
            continue
        stage.update(_pick(outcome, "status", "settled", "termination_reason"))
        stage["usage"] = _pick(outcome.get("usage") or {}, "objective_evaluations", "evaluation_accounting",
                               "compute_seconds")
        if record := _stage_record(plan, outcome, records, steps, problem, legacy=legacy):
            settled[record["ref"]] = record, plan
            stage[record["kind"]] = _pick(record, "solver_id", "config_id", "reported_objective_values",
                                           "verification_status")
    pilots = [stage["run"] for stage in data.get("stages", ())
              if stage["phase"] == "comparison" and stage.get("status") == "succeeded" and stage.get("run")]
    if pilots:
        data["comparison_counts"] = {
            "executions": len(pilots), "distinct_methods": len({p["solver_id"] for p in pilots}),
            "distinct_configurations": len({(p["solver_id"], p["config_id"]) for p in pilots if p.get("config_id")}),
        }
    if len(pilots) < 2:
        data.pop("comparison_winner", None)
    binding = facts.get("result_binding") or {}
    if current(binding):
        selected = binding.get("selected")
        if ((not selected and binding.get("status") == "NO_VERIFIED_CANDIDATE" and not facts.get("selected"))
                or (selected and binding.get("status") == "VERIFIED"
                    and _selected_is_bound(facts, selected, records, settled))):
            data["result"] = _pick(binding, "status", "refinement_decision", "reason_code")
            if selected:
                data["result"]["selected"] = _pick(selected, "phase", "solver_id", "config_id", "objective_value")
    return data


def _problem_matches(facts, active_ref, identity):
    problem = facts.get("problem") or {}
    if not problem.get("ref") or problem["ref"] != facts.get("problem_ref"):
        return False
    if active_ref and problem["ref"] != active_ref:
        return False
    if (facts.get("identity") or {}).get("job_id", identity) != identity:
        return False
    workspace = facts.get("workspace") or {}
    if workspace.get("active_problem_ref") and workspace["active_problem_ref"] != problem["ref"]:
        return False
    for saved in (*workspace.get("formulations", ()), *facts.get("records", ())):
        if saved.get("ref") == problem["ref"] and any(
            key in saved and saved[key] != problem.get(key) for key in ("revision", "sha256")
        ):
            return False
    if is_executable(problem):
        return executable_problem_sha256(problem) == problem["sha256"]
    if "schema_version" not in problem["problem"] and adaptive_binding._intact(problem):
        return True  # Legacy unversioned inline record, hashed as a whole.
    return db.digest(problem["problem"]) == problem["sha256"]


def _direct_bound(facts, identity):
    """Direct jobs predate plans; validate the persisted refs without requiring a P7 settlement."""
    problem, row = facts["problem"], facts["selected"]
    if "revision" not in problem:
        problem = {**problem, "revision": None}
    records = {r["ref"]: r for r in facts["records"]}
    candidate, check, run = row["candidate"], row["check"], row.get("run")
    verification = records[row["verification_ref"]]
    if candidate["kind"] != "candidate" or verification["kind"] != "verification":
        return False
    for item in (candidate, verification, run):
        if item is not None and (
            item != records[item["ref"]] or not adaptive_binding._intact(item)
            or item.get("job_id", identity) != identity or not adaptive_binding._same_problem(item, problem)
        ):
            return False
    if run and (run["kind"] != "run" or candidate["ref"] not in run["candidate_refs"]
                or candidate.get("run_ref", run["ref"]) != run["ref"]
                or candidate.get("invocation_id", run.get("invocation_id")) != run.get("invocation_id")):
        return False
    if not run and candidate.get("run_ref"):
        return False
    if verification["target_ref"] != candidate["ref"] and (not run or verification["target_ref"] != run["ref"]):
        return False
    # Some older snapshots omit the verification invocation ID or the step log.
    if verification.get("invocation_id") and facts.get("steps"):
        steps = [s for s in facts["steps"] if s.get("invocation_id") == verification["invocation_id"]]
        if len(steps) != 1 or steps[0]["tool"] != "verify_solution" or steps[0]["status"] != "succeeded":
            return False
    index = verification["candidate_refs"].index(candidate["ref"])
    if (db.digest(verification["candidates"][index]) != db.digest(check)
            or check.get("candidate_ref", candidate["ref"]) != candidate["ref"]
            or check.get("candidate_sha256", candidate["sha256"]) != candidate["sha256"]):
        return False
    if "values" in check:
        # The expression checker converts finite ints to floats and -0.0 to 0.0.
        # Use numeric equality without accepting booleans or changing tolerances.
        values, checked = candidate.get("values"), check["values"]
        if (not isinstance(values, dict) or not isinstance(checked, dict) or values != checked
                or not all(adaptive_binding._finite(v) for v in (*values.values(), *checked.values()))):
            return False
    summary = verification_summary(check, candidate, run)
    if summary["validation_status"] != "passed" or not check.get("objective_values"):
        return False
    expected = {
        "problem_ref": problem["ref"], "presented_candidate_ref": candidate["ref"],
        "presented_run_ref": run["ref"] if run else None,
        "solution": candidate.get("solution", candidate.get("values")), "objective_values": check["objective_values"],
        **_pick(summary, "validation_status", "verification_level", "feasible"),
    }
    # Some older exports have no cached view or producing-run field.
    cached = facts.get("presentation") or {}
    return all(db.digest(cached[key]) == db.digest(value) for key, value in expected.items() if key in cached)


def _unavailable(report, reason):
    """Remove conflicting copies from all exports, retaining the original archive and usage."""
    facts = report["facts"]
    problem = facts.get("problem") if reason != "PROBLEM_MISMATCH" else None
    saved = _pick(facts, "identity", "provider", "steps", "events", "workspace", "python_backend")
    if not problem and saved.get("workspace"):
        saved["workspace"] = _pick(saved["workspace"], "submitted", "title")
    saved.update(problem=problem, problem_ref=(problem or {}).get("ref"), evidence_error=reason,
                 selected=None, verified_candidates=[], comparisons=[], records=[])
    saved["presentation"] = answer_projection(problem, None, [], [], {}, report["usage"],
                                              report["termination_reason"], steps=saved.get("steps", ()))
    message = "پیوند جواب با صورت‌بندی و شواهد ثبت‌شده تأیید نشد. فقط اطلاعات قابل استناد نمایش داده می‌شود."
    saved["presentation"]["validation_label_fa"] = message
    return {**report, "facts": saved, "final": None, "answer_markdown": message,
            "narrative_origin": "deterministic_fallback"}


def validated_report(report, *, active_problem_ref=None, job_id=None):
    """Return a read-only report projection and its compact, allowlisted selection evidence."""
    facts = report["facts"]
    identity = job_id or report["job_id"]
    if identity != report["job_id"]:
        return _unavailable(report, "PROBLEM_MISMATCH"), {}
    final = report.get("final")
    if final is not None and not isinstance(final, dict):
        return _unavailable(report, "ANSWER_MISMATCH"), {}
    if active_problem_ref and (final or {}).get("problem_ref") not in (None, active_problem_ref):
        return _unavailable(report, "PROBLEM_MISMATCH"), {}
    if not report.get("schema_version") and not any(
            key in facts for key in ("problem_ref", "records", "result_binding", "presentation")):
        return report, {}  # Legacy text-only reports.
    try:
        selected = facts.get("selected")
        cached = facts.get("presentation") or {}
        # Early method-only archives have no check or model snapshot to validate.
        # Keep historical metadata separate from a verified numerical answer.
        if (not report.get("schema_version") and not selected and not facts.get("problem")
                and not facts.get("result_binding") and not facts.get("execution_trace") and facts.get("records")
                and cached.get("presented_candidate_ref") and not cached.get("objective_values")
                and not cached.get("solution") and "validation_status" not in cached
                and (not active_problem_ref or active_problem_ref == facts.get("problem_ref"))
                and all(r.get("kind") == "run" and r.get("problem_ref") == facts.get("problem_ref")
                        and "sha256" not in r for r in facts.get("records", []))):
            view = presentation_from_report(facts, report["usage"], report["termination_reason"])
            return {**report, "facts": {**facts, "presentation": view}}, {}
        has_answer = (selected or (facts.get("result_binding") or {}).get("selected")
                      or cached.get("presented_candidate_ref") or cached.get("validation_status") == "passed"
                      or cached.get("objective_values") or cached.get("solution"))
        plans = (facts.get("execution_trace") or {}).get("plans", [])
        adaptive = "result_binding" in facts or any(
            plan.get("phase") in adaptive_binding.ADAPTIVE_PHASES and plan.get("problem_ref") == facts.get("problem_ref")
            for plan in plans)
        if (has_answer or adaptive) and not _problem_matches(facts, active_problem_ref, identity):
            return _unavailable(report, "PROBLEM_MISMATCH"), {}
        rows = facts.get("records", [])
        if has_answer and len({row["ref"] for row in rows}) != len(rows):
            return _unavailable(report, "ANSWER_MISMATCH"), {}
        selection = selection_evidence(facts, identity)
        if has_answer:
            valid = (selection.get("result", {}).get("selected") if adaptive
                     else selected and _direct_bound(facts, identity))
            if not valid:
                return _unavailable(report, "ANSWER_MISMATCH"), {}
            if final and final.get("answer_type") == "computed_result":
                results, checks = final.get("result_refs"), final.get("verification_refs")
                candidate = selected["candidate"]["ref"]
                run = (selected.get("run") or {}).get("ref")
                if (final.get("problem_ref") != facts["problem_ref"]
                        or not isinstance(results, list) or not isinstance(checks, list)
                        or selected["verification_ref"] not in checks
                        or (candidate not in results and (not run or run not in results))):
                    return _unavailable(report, "ANSWER_MISMATCH"), {}
        if "presentation" not in facts:
            return report, selection
        # An independent damaged pilot cannot invalidate an otherwise verified main answer.
        clean = [r for r in rows if r.get("kind") not in ("run", "verification", "candidate")
                 or adaptive_binding._intact(r)]
        if len(clean) != len(rows):
            facts = {**facts, "records": clean, "comparisons": []}
        presentation = presentation_from_report(facts, report["usage"], report["termination_reason"])
        presentation.pop("comparison_counts", None)
        if selected:
            candidate = selected["candidate"]["ref"]
            checked = answer_projection(facts["problem"], selected, (), (selected["candidate"],),
                                        {candidate: selected["check"]}, report["usage"], report["termination_reason"])
            status = checked["candidate_statuses"][0]
            presentation.update({k: v for k, v in status.items() if k != "candidate_ref"})
            presentation["checks_summary"] = checked["checks_summary"]
            presentation["candidate_statuses"] = [
                status if entry["candidate_ref"] == candidate else entry
                for entry in presentation["candidate_statuses"]
            ]
        if counts := selection.get("comparison_counts"):
            presentation["comparison_counts"] = counts
        return {**report, "facts": {**facts, "presentation": presentation}}, selection
    except (KeyError, TypeError, AttributeError, IndexError, ValueError, OverflowError):
        return _unavailable(report, "ANSWER_MISMATCH"), {}
