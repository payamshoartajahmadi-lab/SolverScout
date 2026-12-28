"""Read-only projections of the durable records belonging to one agent job."""
import json

from p_mc_optimizer.domain.models import strict_json_loads

from . import storage as db
from .feedback import response_diagnosis


_DETAIL_LIMIT = 12_000


def _arguments(value):
    raw = json.loads(value)["raw"]
    try:
        return strict_json_loads(raw, limit=2 * 1024 * 1024)
    except (ValueError, RecursionError):
        return raw


def _bounded_detail(value):
    if value is None:
        return None
    content = db.dump(value)
    if len(content) <= _DETAIL_LIMIT:
        return value
    return {"truncated": True, "preview": content[:_DETAIL_LIMIT], "full_size_bytes": len(content.encode())}


def _title(text):
    line = next((line.strip() for line in (text or "").splitlines() if line.strip()), "")
    return line if len(line) <= 100 else line[:100].rstrip() + "…"


def job_summaries(conn):
    rows = conn.execute(
        """SELECT j.id, j.status, j.document,
                  (SELECT json_extract(m.payload, '$.content') FROM agent_messages m
                   WHERE m.job=j.id ORDER BY m.seq LIMIT 1) AS submitted
           FROM agent_jobs j ORDER BY j.rowid DESC LIMIT 100"""
    )
    return [{"job_id": row["id"], "status": row["status"],
             "created_at": json.loads(row["document"])["created_at"],
             "title": _title(row["submitted"])} for row in rows]


def _formulation_origin(provenance, invocation):
    explicit = provenance.get("stage")
    if explicit in {"review_proposal", "post_python", "registered_problem"}:
        return explicit
    if invocation is None:
        return "unknown"
    if invocation["tool"] == "register_problem":
        return "registered_problem"
    if invocation["tool"] == "run_python":
        args = _arguments(invocation["arguments"])
        if not isinstance(args, dict):
            return "unknown"
        # Older revisions did not label the stage. A Python call with no
        # supplied model can only register a revision after receiving its result.
        if not args.get("problem") and not args.get("problem_ref"):
            return "post_python"
    return "tool_input"


def workspace_snapshot(conn, job, *, active_problem_ref=None):
    identity = job["job_id"]
    first = conn.execute("SELECT payload,created FROM agent_messages WHERE job=? ORDER BY seq LIMIT 1",
                         (identity,)).fetchone()
    submitted = json.loads(first["payload"]) if first else {}
    text = submitted.get("content") if submitted.get("role") == "user" else None
    upload_refs = {row["ref"] for row in conn.execute(
        "SELECT ref FROM agent_uploads WHERE job=?", (identity,))}
    inputs = [db.file_metadata(row) for row in db.file_refs(conn, identity) if row["ref"] in upload_refs]
    formulations = []
    rows = conn.execute(
        """SELECT ref, digest, payload, created FROM agent_refs
           WHERE job=? AND kind='problem' ORDER BY rowid""", (identity,),
    ).fetchall()
    for row in rows:
        revision = json.loads(row["payload"])
        provenance = revision.get("provenance") or {}
        invocation = conn.execute("SELECT tool,arguments FROM agent_invocations WHERE job=? AND id=?",
                                  (identity, provenance.get("invocation_id"))).fetchone()
        formulations.append({**revision, "ref": row["ref"], "sha256": row["digest"],
                             "registered_at": row["created"],
                             "origin": _formulation_origin(provenance, invocation)})
    review = job.get("review") or {"pending": None, "approved": None, "history": []}
    pending = review.get("pending") or {}
    if active_problem_ref is None:
        active_problem_ref = (pending.get("problem_ref") or job.get("active_problem_ref")
                              or (formulations[-1]["ref"] if formulations else None))
    return {"title": _title(text), "model": job["profile"]["model"],
            "submitted": {"text": text, "files": inputs, "time": first["created"] if first else None},
            "formulations": formulations, "active_problem_ref": active_problem_ref,
            "review_formulation": job.get("review_formulation", False), "review": review}


def event_rows(conn, identity, after_seq=0, limit=None, *, include_invocations=True, sanitize=None):
    query = """SELECT e.seq, e.created, e.payload, i.arguments, i.result
               FROM agent_events e
               LEFT JOIN agent_invocations i
                 ON i.id=json_extract(e.payload, '$.invocation_id') AND i.job=e.job
               WHERE e.job=? AND e.seq>? ORDER BY e.seq"""
    params = (identity, after_seq)
    if limit is not None:
        query += " LIMIT ?"
        params += (limit,)
    events = []
    for row in conn.execute(query, params):
        event = {"sequence": row["seq"], "time": row["created"], **json.loads(row["payload"])}
        if event["type"] == "contract_feedback" and event.get("code") == "INVALID_ASSISTANT_CONTENT":
            # Use the actual preceding response, even across a page boundary.
            if diagnosis := response_diagnosis(conn, identity, row["seq"]):
                event["diagnosis"] = diagnosis
        result = json.loads(row["result"]) if event["type"] == "tool_finished" and row["result"] else None
        if result is not None:
            elapsed = result.get("usage", {}).get("elapsed_seconds")
            if isinstance(elapsed, (int, float)) and elapsed > 0:
                event["duration_seconds"] = elapsed
            if error := result.get("error"):
                event["code"] = error.get("code")
        if include_invocations and row["arguments"] is not None:
            detail = {"arguments": _arguments(row["arguments"]), "result": result}
            if sanitize is not None:
                detail = sanitize(detail)
            event["invocation"] = {key: _bounded_detail(value) for key, value in detail.items()}
        events.append(event)
    return events


def event_page(conn, identity, after_seq, limit, *, sanitize):
    events = event_rows(conn, identity, after_seq, limit + 1, sanitize=sanitize)
    page = events[:limit]
    return {"events": page, "has_more": len(events) > limit,
            "next_after_seq": page[-1]["sequence"] if page else after_seq}


VALIDATION_LABELS = {
    "failed": "جواب پیشنهادی کنترل‌ها را نگذرانده است",
    "unavailable": "جواب محاسبه شد؛ بررسی کافی ثبت نشده است",
    "error": "بررسی جواب به دلیل خطای ارزیابی کامل نشد",
}
EVALUATOR_LIMIT = ("کنترل‌ها طبق ارزیاب تولیدشده برقرارند. اجرای جداگانهٔ این ارزیاب، "
                   "درستی معنایی آن را ثابت نمی‌کند.")
USAGE_LABELS = {
    "live_api_attempts": "تلاش ارسال به API",
    "offline_model_calls": "فراخوانی مدل آزمایشی آفلاین",
    "replay_model_calls": "بازپخش فراخوانی مدل",
    "unknown_model_calls": "رکورد مدل با منشأ نامعلوم",
    "model_call_records": "رکوردهای تماس مدل",
    "responses_received": "پاسخ‌های دریافت‌شده از مدل",
}
EVALUATION_LABELS = {
    "observed_solve_callbacks": "فراخوانی‌های مشاهده‌شدهٔ ارزیاب در حل",
    "observed_verification_callbacks": "فراخوانی‌های مشاهده‌شدهٔ ارزیاب در بررسی",
    "total_objective_evaluations": "شمار کل ارزیابی‌های تابع هدف (FE)",
}
METHOD_ORIGINS = {
    "generated_program": "اعلام‌شده توسط برنامهٔ حل تولیدشده",
    "registered_solver": "ثبت‌شده توسط حل‌گر برنامه",
}
SOLVE_PROVENANCE_LABELS = {
    "solve_code_sha256": "SHA-256 کد حل",
    "helper_version": "نسخهٔ helper",
    "runtime_fingerprint": "اثر انگشت محیط اجرا",
}

CATALOG_CONFIGURATION_LABELS = {
    "implementation_id": "شناسهٔ پیاده‌سازی",
    "config_id": "شناسهٔ پیکربندی پایه",
    "catalog_hash": "هش کاتالوگ",
    "effective_config_id": "شناسهٔ پیکربندی مؤثر",
    "configuration_origin": "منشأ پیکربندی",
    "configuration_selection": "نحوهٔ انتخاب",
    "phase": "مرحله",
    "catalog_trial_id": "شناسهٔ Trial",
    "parameters": "پارامترهای سازنده",
    "qualification_sha256": "هش گزارش صلاحیت پایه",
    "numeric_policy_id": "سیاست تنظیم بودجه",
    "certificate_hash": "هش گواهی عددی",
    "effective_parameters": "پارامترهای مؤثر اجرا",
}


def display_usage(usage):
    if "model_call_records" in usage:
        return usage
    return {**usage, "model_call_records": usage.get("model_calls"),
            "unknown_model_calls": usage.get("model_calls")}


def evaluation_usage(usage, steps):
    def observed(tool):
        counts = [(step.get("usage") or {}).get("observed_evaluator_calls")
                  for step in steps if step.get("tool") == tool]
        measured = [count for count in counts if type(count) is int and count >= 0]
        return sum(measured) if measured else None

    return {
        **display_usage(usage),
        "observed_solve_callbacks": observed("run_python"),
        "observed_verification_callbacks": observed("verify_solution"),
        "total_objective_evaluations": (usage.get("known_objective_evaluations")
                                        if usage.get("evaluation_coverage") == "complete" else None),
    }


def _registered_optimality(run):
    if run.get("trusted") is True and run.get("optimality_status") == "solver_reported_optimal":
        return "registered_solver_report"
    return None


def _candidate_runs(runs):
    by_candidate = {}
    for run in runs:
        for ref in run.get("candidate_refs", []):
            by_candidate.setdefault(ref, run)
    return by_candidate


def _method(run):
    path = run.get("solver_id")
    generated = path == "python.generated"
    declared = (run.get("solver_metadata") or {}) if generated else {}
    origin = None
    if generated and (declared.get("name") or declared.get("library")):
        origin = "generated_program"
    elif run.get("trusted") is True:
        origin = "registered_solver"
    registered_settings = {
        key: run[key] for key in ("solver_version", "parameters")
        if origin == "registered_solver" and run.get(key) is not None
    }
    if origin == "registered_solver" and path == "scipy.linprog.highs" and any(
        run.get(key) is not None for key in ("objective_bound", "mip_gap", "nodes")
    ):
        registered_settings["historical_lp_metadata"] = True
    return {
        "ref": run["ref"],
        "name": declared.get("name") if generated else path,
        "library": declared.get("library") if generated else (
            run.get("library") if origin == "registered_solver" else None),
        "method_origin": origin,
        "execution_path": path,
        "backend": run.get("backend"),
        "status": run.get("status"),
        "objective_values": run.get("reported_objective_values"),
        "compute_seconds": (run.get("usage") or {}).get("compute_seconds"),
        **{key: run.get(key) for key in SOLVE_PROVENANCE_LABELS},
        **registered_settings,
        **catalog_configuration(run),
    }


def registered_method_metadata(method):
    """Render saved settings and mark inapplicable fields in historical LP records."""
    metadata = {}
    if "solver_version" in method:
        metadata["نسخهٔ کتابخانهٔ حل‌گر"] = method["solver_version"]
    if "parameters" in method and "config_id" not in method:
        metadata["پارامترهای مؤثر"] = method["parameters"]
    if method.get("historical_lp_metadata"):
        metadata["محدودیت فرادادهٔ تاریخی"] = (
            "کران هدف، فاصلهٔ بهینگی و شمار گره‌های ذخیره‌شده برای این اجرای قدیمی LP قابل استناد نیستند."
        )
    return metadata


def catalog_configuration(run):
    if not run or run.get("trusted") is not True or run.get("configuration_origin") != "base_catalog":
        return {}
    return {key: run[key] for key in CATALOG_CONFIGURATION_LABELS if key in run}


def verification_summary(check, candidate=None, run=None):
    check, candidate, run = check or {}, candidate or {}, run or {}
    status = check.get("status", check.get("verification_status"))
    validation = check.get("validation_status")
    if validation is not None:
        feasible = check.get("feasible")
        level = check.get("verification_level") or "none"
    elif status in {"verified_feasible", "invalid_candidate"}:
        validation = "passed" if status == "verified_feasible" else "failed"
        controls = [*(check.get("domains") or ()), *(check.get("constraints") or ())]
        feasible = (None if any(row.get("error") for row in controls)
                    or (validation == "failed" and "values" not in check) else all(row["passed"] for row in controls))
        level = "registered_expression"
    else:
        validation, feasible, level = "unavailable", None, "none"
    if assignment := check.get("assignment_verification"):
        level = "expression_and_assignment_file"
        assignment_feasible = assignment.get("feasible")
        if assignment_feasible is False:
            feasible = False
        elif feasible is True and assignment_feasible is not True:
            feasible = None
    optimality = (_registered_optimality(run) or check.get("optimality_evidence")
                  or run.get("optimality_evidence") or candidate.get("optimality_evidence"))
    success_label = {"generated_evaluator": "جواب با ارزیاب تولیدشده کنترل شد",
                     "expression_and_assignment_file": "جواب و هزینهٔ تخصیص از روی فایل اصلی بررسی شد"}
    label = success_label.get(level, "جواب با کنترل‌های ثبت‌شده بررسی شد") if validation == "passed" else VALIDATION_LABELS[validation]
    return {"validation_status": validation, "verification_level": level, "feasible": feasible,
            "optimality_evidence": optimality or "none", "validation_label_fa": label,
            "verification_limit_fa": EVALUATOR_LIMIT if level == "generated_evaluator" and feasible else None}


def answer_projection(model, selected, runs, candidates, checks, usage, termination_reason, answer_type=None, *, steps=()):
    model, selected = model or {}, selected or {}
    current = model.get("ref")
    candidate = selected.get("candidate")
    check = selected.get("check")
    related = [row for row in candidates if row.get("problem_ref") == current]
    runs_by_candidate = _candidate_runs(runs)
    if candidate and selected.get("run"):
        runs_by_candidate[candidate["ref"]] = selected["run"]
    summaries = [
        {"candidate_ref": row["ref"],
         **verification_summary(checks.get(row["ref"]), row, runs_by_candidate.get(row["ref"]))}
        for row in related
    ]
    outcome = verification_summary(check, candidate, selected.get("run"))
    if not candidate and summaries:
        for state in ("failed", "error", "unavailable"):
            if item := next((row for row in summaries if row["validation_status"] == state), None):
                outcome = {key: value for key, value in item.items() if key != "candidate_ref"}
                break
    if not candidate and not related:
        outcome["validation_label_fa"] = "جواب محاسبه‌شده‌ای برای این صورت‌بندی ثبت نشده است."
    producing_run = selected.get("run") or runs_by_candidate.get(candidate["ref"] if candidate else None)
    return {
        **outcome, "problem_ref": current, "representation": model.get("problem", {}).get("schema_version"),
        "presented_candidate_ref": candidate["ref"] if candidate else None, "answer_type": answer_type,
        "solution": candidate.get("solution", candidate.get("values")) if candidate else None,
        "objective_values": check.get("objective_values", []) if check else [],
        "checks_summary": [*(check.get("domains") or []), *(check.get("constraints") or []),
                           *(check.get("checks") or [])] if check else [],
        "candidate_statuses": summaries, "termination_reason": termination_reason,
        "usage": evaluation_usage(usage, steps), "methods": [_method(run) for run in runs],
        "presented_run_ref": producing_run["ref"] if producing_run else None,
        "presented_configuration": catalog_configuration(producing_run) or None,
    }


def presentation_from_report(facts, usage, termination_reason):
    records = facts.get("records") or []
    runs = [row for row in records if row["kind"] == "run" and row.get("problem_ref") == facts.get("problem_ref")]
    steps = facts.get("steps") or ()
    if "presentation" in facts:
        presentation = facts["presentation"]
        runs_by_candidate = _candidate_runs(runs)
        selected = facts.get("selected") or {}
        selected_run = selected.get("run") or {}
        selected_candidate = (selected.get("candidate") or {}).get("ref")
        if selected_candidate == presentation.get("presented_candidate_ref") and selected_run.get("ref"):
            producing = next((run for run in runs if run["ref"] == selected_run["ref"]
                              and selected_candidate in run.get("candidate_refs", ())), None)
            if producing:
                runs_by_candidate[selected_candidate] = producing
        candidates = [
            dict(row, optimality_evidence=optimality) if (
                optimality := _registered_optimality(runs_by_candidate.get(row["candidate_ref"], {}))) else row
            for row in presentation["candidate_statuses"]
        ]
        producing_run = runs_by_candidate.get(presentation["presented_candidate_ref"], {})
        selected_optimality = _registered_optimality(producing_run)
        return {**presentation, "candidate_statuses": candidates,
                "optimality_evidence": selected_optimality or presentation["optimality_evidence"],
                "presented_run_ref": producing_run.get("ref"),
                "presented_configuration": catalog_configuration(producing_run) or None,
                "methods": [_method(run) for run in runs], "usage": evaluation_usage(usage, steps)}
    selected = facts.get("selected") or {}
    return answer_projection(facts.get("problem"), selected, runs, (), {}, usage, termination_reason, steps=steps)


def report_view(report):
    """Refresh the presentation on export without rewriting the stored evidence."""
    facts = report["facts"]
    if "presentation" not in facts:
        return report
    view = presentation_from_report(facts, report["usage"], report["termination_reason"])
    return {**report, "facts": {**facts, "presentation": view}}
