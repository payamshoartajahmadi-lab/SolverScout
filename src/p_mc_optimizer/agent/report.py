"""Render stored records and optional narrative from one snapshot."""
from collections import defaultdict
from html import escape
import json
from pathlib import Path
import re
from statistics import median

from markdown_it import MarkdownIt

from . import storage as db
from .adaptive_binding import ADAPTIVE_KINDS, ADAPTIVE_PHASES, execution_trace, result_binding
from .contracts import AgentReportSnapshot
from .report_math import report_math
from .report_sections import report_sections
from .routing_records import ROUTING_KINDS, routing_decisions
from .selector_records import SELECTOR_KINDS, selector_decisions
from .workspace_read import answer_projection, event_rows, report_view, verification_summary, workspace_snapshot


def result_candidates(record):
    return {record["ref"]} if record["kind"] == "candidate" else set(record["candidate_refs"])


FINAL_REF_KINDS = {
    "problem_ref": ("problem",),
    "result_refs": ("run", "candidate"),
    "verification_refs": ("verification",),
    "source_refs": ("source",),
}
FINAL_REF_HINTS = {
    "problem_ref": "شناسهٔ صورت‌بندی همین کار را از خروجی ابزار کپی کن.",
    "result_refs": "شناسهٔ اجرا یا جواب همین صورت‌بندی را از خروجی ابزار محاسباتی کپی کن.",
    "verification_refs": "شناسهٔ بررسی همین صورت‌بندی و نتیجه را از خروجی verify_solution کپی کن.",
    "source_refs": "source_ref ثبت‌شدهٔ خروجی search_sources یا read_source را وارد کن.",
}
FINAL_REF_SUGGESTION_LIMIT = 10


def _final_ref(conn, job, final, field, index=None, *, candidate_refs=()):
    value = getattr(final, field)
    if index is not None:
        value = value[index]
    kinds = FINAL_REF_KINDS[field]
    try:
        return db.get_ref(conn, job, value, kinds)
    except db.RefError as error:
        path = field if index is None else f"{field}[{index}]"
        marks = ",".join("?" for _ in kinds)
        query = f"SELECT ref FROM agent_refs WHERE job=? AND kind IN ({marks})"
        params = (job, *kinds)
        if field in {"result_refs", "verification_refs"}:
            query += " AND json_extract(payload, '$.problem_ref') IS ?"
            params += (final.problem_ref,)
        if field == "verification_refs":
            query += """ AND (json_extract(payload, '$.target_ref') IN (SELECT value FROM json_each(?))
                OR EXISTS (SELECT 1 FROM json_each(agent_refs.payload, '$.candidate_refs')
                           WHERE value IN (SELECT value FROM json_each(?))))"""
            params += (db.dump(final.result_refs), db.dump(sorted(candidate_refs)))
        rows = conn.execute(query + " ORDER BY rowid DESC LIMIT ?", (*params, FINAL_REF_SUGGESTION_LIMIT + 1))
        refs = [row["ref"] for row in rows]
        hint = FINAL_REF_HINTS[field]
        if field == "source_refs" and not refs:
            hint += " در این کار منبع پژوهشی ثبت نشده است. source_refs را [] بگذار."
        raise db.RefError(error.code, error.message_fa, {
            "field_path": path,
            "expected": list(kinds),
            "repair_hint": hint,
            "allowed_refs": refs[:FINAL_REF_SUGGESTION_LIMIT],
            "allowed_refs_truncated": len(refs) > FINAL_REF_SUGGESTION_LIMIT,
        }) from None


def check_final(conn, job, final, *, require_verification=False):
    model = _final_ref(conn, job, final, "problem_ref") if final.problem_ref else None
    results = [_final_ref(conn, job, final, "result_refs", index) for index in range(len(final.result_refs))]
    candidates = set().union(*(result_candidates(record) for record in results))
    verifications = [_final_ref(conn, job, final, "verification_refs", index, candidate_refs=candidates)
                     for index in range(len(final.verification_refs))]
    for index in range(len(final.source_refs)):
        _final_ref(conn, job, final, "source_refs", index)
    for field, records in (("result_refs", results), ("verification_refs", verifications)):
        for index, record in enumerate(records):
            if record.get("problem_ref") != final.problem_ref:
                raise db.RefError("FINAL_REVISION_MISMATCH", "ارجاع نهایی به صورت‌بندی دیگری مربوط است.", {
                    "field_path": f"{field}[{index}]",
                    "expected": list(FINAL_REF_KINDS[field]),
                    "repair_hint": FINAL_REF_HINTS[field],
                })
    for index, verification in enumerate(verifications):
        if not (verification["target_ref"] in final.result_refs or
                candidates.intersection(verification["candidate_refs"])):
            raise db.RefError("FINAL_VERIFICATION_MISMATCH", "بررسی به نتیجهٔ ارجاع‌شده تعلق ندارد.", {
                "field_path": f"verification_refs[{index}]",
                "expected": list(FINAL_REF_KINDS["verification_refs"]),
                "repair_hint": FINAL_REF_HINTS["verification_refs"],
            })

    active_ref = db.get_job(conn, job).get("active_problem_ref")
    active = db.get_ref(conn, job, active_ref, {"problem"}) if active_ref else None
    if (_requires_global_optimality(active) and final.answer_type == "computed_result"
            and active_ref != final.problem_ref):
        raise db.RefError("FINAL_REVISION_MISMATCH", "این نتیجه باید به نسخهٔ فعال با الزام تضمین بهینگی مربوط باشد.",
                          {"field_path": "problem_ref", "expected": active_ref})
    global_required = _requires_global_optimality(model)
    if (require_verification or global_required) and final.answer_type == "computed_result":
        _, eligible = _verified_candidates(model, db.refs(conn, job, "candidate"), verifications, final, results)
        if not eligible:
            raise db.RefError("VERIFICATION_REQUIRED", "جواب عددی موفق به بررسی پذیرفته‌شدهٔ همان نامزد نیاز دارد.", {
                "field_path": "verification_refs",
                "expected": "passed verification refs for the presented candidate and model revision",
                "actual_type": "array",
                "repair_hint": "verify_solution را برای همان candidate_ref یا run_ref اجرا کن و ارجاع بررسی موفق "
                               "را وارد کن. اگر بررسی موفق قابل ثبت نیست، partial_result را با وضعیت واقعی بفرست.",
            })
        if global_required and not _global_optimal_candidates(model, eligible, db.refs(conn, job, "run")):
            raise db.RefError("GLOBAL_OPTIMALITY_REQUIRED",
                              "نتیجهٔ محاسبه‌شده به جواب بررسی‌شده از اجرای ثبت‌شده با وضعیت بهینه نیاز دارد.", {
                "field_path": "result_refs",
                "expected": "verified candidate of exact registered solver reporting optimality",
                "repair_hint": "اگر حل‌گر بهینگی را گزارش نکرده یا فاصلهٔ MIP مثبت یا نامعلوم است، "
                               "نتیجهٔ شدنی را با وضعیت partial_result و محدودیت آن گزارش کن.",
            })
    if final.answer_type in {"computed_result", "partial_result"}:
        saved_job = db.get_job(conn, job)
        if saved_job.get("execution_policy") == "adaptive_v1":
            trace = execution_trace(conn, saved_job)
            if any(row.get("phase") in ADAPTIVE_PHASES for row in trace["plans"]):
                if active_ref and final.problem_ref and active_ref != final.problem_ref:
                    raise db.RefError("P7_FINAL_REVISION_MISMATCH", "جواب تطبیقی باید به صورت‌بندی فعال تعلق داشته باشد.",
                                      {"expected_problem_ref": active_ref})
                binding, best, _ = result_binding(conn, saved_job, active, trace)
                if binding is not None and best is None and final.answer_type == "computed_result":
                    raise db.RefError("P7_VERIFICATION_REQUIRED", "برای نتیجهٔ تطبیقی هنوز جواب بررسی‌شده ثبت نشده است.",
                                      {"repair_hint": "در صورت عدم امکان بررسی، partial_result و علت محدودیت را گزارش کن."})
                if best is not None:
                    explicit = {row["ref"] for row in results if row["kind"] == "candidate"}
                    allowed = explicit or candidates
                    if best["candidate"]["ref"] not in allowed or best["verification_ref"] not in final.verification_refs:
                        raise db.RefError("P7_BEST_RESULT_REQUIRED", "نتیجه باید بهترین جواب بررسی‌شدهٔ مراحل تطبیقی را حفظ کند.",
                                          {"problem_ref": active_ref, "result_refs": [best["candidate"]["ref"]],
                                           "run_ref": best["run"]["ref"], "verification_refs": [best["verification_ref"]],
                                           "repair_hint": "جواب با منشأ و بررسی همین نقطه ارائه شود."})


def _requires_global_optimality(model):
    return (model or {}).get("routing_requirement") == "global_optimality_required"


def _global_optimal_candidates(model, eligible, runs):
    from .problems.scipy_solver import LP, MILP
    from .problems.structured_solver import SCHEDULING_SOLVER

    model_ref, model_sha = model["ref"], model["sha256"]
    exact_methods = {LP, MILP, SCHEDULING_SOLVER}

    def certified(row, run):
        candidate = row["candidate"]
        if (run.get("problem_ref") != model_ref or run.get("problem_sha256", model_sha) != model_sha
                or candidate["ref"] not in run.get("candidate_refs", ())
                or candidate.get("invocation_id") is None
                or candidate["invocation_id"] != run.get("invocation_id")
                or candidate.get("run_ref", run["ref"]) != run["ref"]
                or run.get("trusted") is not True or run.get("origin") != "registered_solver"
                or run.get("solver_id") not in exact_methods or run.get("status") != "succeeded"
                or run.get("optimality_status") != "solver_reported_optimal"
                or run.get("backend_status") != "optimal"
                or verification_summary(row["check"], candidate)["feasible"] is not True):
            return False
        gap = run.get("mip_gap")
        integer_problem = any(variable.get("type") in {"integer", "binary"}
                              for variable in model["problem"].get("variables", ()))
        if run["solver_id"] == MILP and integer_problem:
            return type(gap) in (int, float) and gap == 0
        return gap is None or type(gap) in (int, float) and gap == 0

    result = []
    for row in eligible:
        if run := next((run for run in runs if certified(row, run)), None):
            result.append({**row, "run": run})
    return result


def _verified_candidates(model, candidates, verifications, final=None, result_records=()):
    if model is None:
        return {}, []
    model_ref = model["ref"]
    model_hash = model["sha256"]
    allowed = None
    if final is not None:
        explicit = {record["ref"] for record in result_records if record["kind"] == "candidate"}
        allowed = explicit or set().union(*(result_candidates(record) for record in result_records))
    owned = {row["ref"]: row for row in candidates if row.get("problem_ref") == model_ref}
    checks, accepted = {}, {}
    for verification in verifications:
        if verification.get("problem_ref") != model_ref:
            continue
        if verification.get("problem_sha256", model_hash) != model_hash:
            continue
        for ref, check in zip(verification["candidate_refs"], verification.get("candidates", [])):
            if ref not in owned or (allowed is not None and ref not in allowed):
                continue
            candidate = owned[ref]
            if check.get("candidate_ref", ref) != ref or check.get("candidate_sha256", candidate["sha256"]) != candidate["sha256"]:
                continue
            if candidate.get("problem_sha256", model_hash) != model_hash:
                continue
            checks[ref] = check
            if verification_summary(check, candidate)["validation_status"] == "passed" and check.get("objective_values"):
                accepted[ref] = {"candidate": candidate, "check": check, "verification_ref": verification["ref"]}
    # Durable candidate order decides ties, independently of verification order.
    return checks, [accepted[ref] for ref in owned if ref in accepted]


def _mode(usage):
    active = [value for field, value in (("live_api_attempts", "live_api"), ("offline_model_calls", "offline_fixture"),
                                         ("replay_model_calls", "replay"), ("unknown_model_calls", "unknown_legacy"))
              if usage.get(field)]
    return active[0] if len(active) == 1 else "mixed" if active else "unknown_legacy"


def comparisons(runs, problem, checks_by_ref=None):
    if problem is None or len(problem["objectives"]) != 1:
        return []
    checks_by_ref = checks_by_ref or {}
    groups = defaultdict(list)
    for run in runs:
        limit = run.get("evaluation_limit")
        if run.get("trusted") and limit and run.get("seed") is not None:
            groups[(run["problem_ref"], limit)].append(run)

    def rankable_value(run, quota):
        consumption = run.get("usage", {})
        known = consumption.get("objective_evaluations")
        if (run.get("status") != "succeeded" or not run["candidate_refs"]
                or run.get("termination_reason") not in {"solver_stop", "evaluation_budget"}
                or consumption.get("evaluation_accounting") != "metered"
                or type(known) is not int or not 0 < known <= quota):
            return None
        check = checks_by_ref.get(run["candidate_refs"][0])
        if check is not None:
            values = check["objective_values"] if check.get("status") == "verified_feasible" else []
        elif run.get("history_complete"):
            # The trusted legacy evaluator validates domain and evaluates
            # unconstrained MEALPY trials as part of their complete histories.
            values = run.get("reported_objective_values")
        else:
            values = None
        return values[0] if values else None

    result = []
    for (_, quota), group in groups.items():
        by_solver = defaultdict(list)
        for run in group:
            identity = run["solver_id"]
            if run.get("configuration_origin") == "base_catalog" and run.get("config_id"):
                identity = f'{identity} [{run["config_id"]}]'
            by_solver[identity].append(run)
        if len(by_solver) < 2:
            continue
        seeds = {tuple(sorted(row["seed"] for row in rows)) for rows in by_solver.values()}
        values = {run["ref"]: rankable_value(run, quota) for run in group}
        seed_set = next(iter(seeds))
        eligible = (len(seeds) == 1 and len(seed_set) == len(set(seed_set))
                    and all(value is not None for value in values.values()))
        row = {"status": "complete" if eligible else "partial", "criterion": "median_original_objective",
               "evaluation_limit": quota, "run_refs": [x["ref"] for x in group], "tie_atol": 1e-12,
               "seeds_by_solver": {name: sorted(run["seed"] for run in rows) for name, rows in by_solver.items()},
               "nonrankable_run_refs": [ref for ref, value in values.items() if value is None]}
        if eligible:
            scores = {name: median(values[x["ref"]] for x in rows) for name, rows in by_solver.items()}
            best = (min if problem["objectives"][0]["sense"] == "minimize" else max)(scores.values())
            row.update(scores=scores, winner=min(name for name, score in scores.items() if abs(score - best) <= 1e-12))
        else:
            row["reason"] = "همهٔ اجراها با بذرهای منطبق و خروجی معتبر پایان نیافتند."
        result.append(row)
    return result



def _code_sha(provenance):
    manifest = Path(__file__).resolve().parents[3] / "MANIFEST.json"
    if not manifest.is_file():
        return provenance.get("git_commit_observed_at_startup")
    try:
        contents = json.loads(manifest.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return None
    if not isinstance(contents, dict):
        return None
    commit = contents.get("commit")
    if (contents.get("source_manifest_sha256") == provenance.get("source_manifest_sha256")
            and isinstance(commit, str) and re.fullmatch(r"[0-9a-f]{40}", commit)):
        return commit
    return None

def snapshot(conn, job, usage, final):
    from .configuration_profile import current_record

    identity = job["job_id"]
    trace = execution_trace(conn, job) if job.get("execution_policy") == "adaptive_v1" else None
    from .knowledge import method_trace, public_source
    all_records = db.refs(conn, identity)
    inventory = next((r for r in all_records if r["kind"] == "catalog_inventory"), {})
    evidence = method_trace(all_records, inventory)
    private = ROUTING_KINDS | SELECTOR_KINDS | ADAPTIVE_KINDS | {"configuration_profile", "catalog_inventory"}
    records = [public_source(r) if r["kind"] == "source" else r for r in all_records if r["kind"] not in private]
    for record in records:
        record.pop("storage_name", None)
    by_kind = defaultdict(list)
    for record in records:
        by_kind[record["kind"]].append(record)
    current = (final.problem_ref if final and final.problem_ref else job.get("active_problem_ref")
               or (by_kind["problem"][-1]["ref"] if by_kind["problem"] else None))
    if trace and any(row.get("phase") in ADAPTIVE_PHASES for row in trace["plans"]):
        current = job.get("active_problem_ref") or current
    model = next((row for row in by_kind["problem"] if row["ref"] == current), None)
    runs = [row for row in by_kind["run"] if row["problem_ref"] == current]
    global_result = _requires_global_optimality(model) and final and final.answer_type == "computed_result"
    policy_final = final if job.get("require_verification_for_computed_results") or global_result else None
    result_records = [row for row in records if policy_final and row["ref"] in policy_final.result_refs]
    verifications = [row for row in by_kind["verification"]
                     if not policy_final or row["ref"] in policy_final.verification_refs]
    checks_by_ref, good = _verified_candidates(model, by_kind["candidate"], verifications, policy_final, result_records)
    if global_result:
        good = _global_optimal_candidates(model, good, runs)
    selected = None
    if model is not None and good and len(model["problem"]["objectives"]) == 1:
        sense = model["problem"]["objectives"][0]["sense"]
        selected = (min if sense == "minimize" else max)(good, key=lambda row: row["check"]["objective_values"][0])
        selected["run"] = selected.get("run") or next(
            (row for row in runs if selected["candidate"]["ref"] in row["candidate_refs"]), None)
    adaptive_result = None
    if trace:
        adaptive_result, adaptive_best, adaptive_verified = result_binding(conn, job, model, trace)
        if adaptive_result is not None:
            selected, good = adaptive_best, adaptive_verified
            checks_by_ref.update({row["candidate"]["ref"]: row["check"] for row in good})

    invocation_rows = conn.execute("SELECT id,tool,status,arguments,result FROM agent_invocations WHERE job=? ORDER BY rowid",
                                   (identity,)).fetchall()
    steps = []
    for row in invocation_rows:
        result = db.json.loads(row["result"]) if row["result"] else {}
        step = {"invocation_id": row["id"], "tool": row["tool"], "status": row["status"],
                "usage": result.get("usage"), "error": result.get("error")}
        binding = db.json.loads(row["arguments"]).get("catalog_configuration")
        if binding:
            step["catalog_configuration"] = {key: binding[key] for key in (
                "implementation_id", "config_id", "catalog_hash", "selection_origin",
            )}
        association = db.json.loads(row["arguments"]).get("profile_association")
        if association:
            step["profile_association"] = association
        if row["tool"] == "profile_problem" and result.get("data"):
            step["configuration_profile"] = result["data"]
        steps.append(step)
    answer_view = answer_projection(model, selected, runs, by_kind["candidate"], checks_by_ref, usage,
                                    job["termination_reason"], final.answer_type if final else None, steps=steps)
    from p_mc_optimizer import __version__
    from p_mc_optimizer.runtime_provenance import startup

    provenance = startup()
    facts = {"presentation": answer_view,
             "identity": {"job_id": identity, "package_version": __version__,
                          "code_sha": _code_sha(provenance),
                          "source_manifest_sha256": provenance.get("source_manifest_sha256"),
                          "execution_mode": _mode(usage), "created_at": job.get("created_at"),
                          "model": job["profile"]["model"], "representation": answer_view["representation"]},
             "problem_ref": current, "problem": model, "records": records, "selected": selected,
             "verified_candidates": good, "steps": steps,
             "comparisons": comparisons(runs, model["problem"] if model else None, checks_by_ref),
             "provider": {"model": job["profile"]["model"], "revision": job["profile"]["revision"]},
             "workspace": workspace_snapshot(conn, job, active_problem_ref=current),
             "events": event_rows(conn, identity, include_invocations=False)}
    if evidence["claims"]:
        facts["method_evidence"] = evidence
    routing = routing_decisions(conn, identity)
    if routing["decisions"]:
        facts["routing_decision"] = routing
    selector = selector_decisions(conn, identity)
    if selector["decisions"]:
        from .selector_experience import experience_view

        facts["selector_decision"] = selector
        facts["selector_experience"] = experience_view(conn, identity, snapshot_status=job["status"])
    elif (job.get("selector_settings") or {}).get("settings", {}).get("mode") == "off":
        facts["selector_status"] = {"mode": "off", "reason_code": "SELECTOR_DISABLED", "applied": False}
    if trace and any(trace[key] for key in ("plans", "outcomes", "rejections")):
        facts["execution_trace"] = trace
    if adaptive_result is not None:
        facts["result_binding"] = adaptive_result
    if "python_backend" in job:
        facts["python_backend"] = job["python_backend"]
    if "configuration_policy" in job:
        facts["configuration_policy"] = job["configuration_policy"]
        try:
            profile = current_record(conn, job, current)
        except db.RefError as error:
            profile = None
            facts["configuration_profile_error"] = error.code
        if profile is not None:
            facts["configuration_profile"] = profile["configuration_profile"]
            facts["configuration_decision"] = profile["configuration_decision"]
            facts["configuration_profile_stages"] = profile["sample_stages"]
    answer = final.answer_markdown if final else (
        "اجرا پایان یافت. نتیجه‌ها و مصرف ثبت‌شده در گزارش آمده‌اند." if good else
        "اجرا پایان یافت. جواب عددی بررسی‌شده برای این نسخهٔ مسئله ثبت نشده است.")
    return AgentReportSnapshot(job_id=identity, status=job["status"], termination_reason=job["termination_reason"],
                               narrative_origin="llm" if final else "deterministic_fallback",
                               answer_markdown=answer, final=final, facts=facts, usage=usage).model_dump(mode="json")


def report_markdown(report):
    checked = AgentReportSnapshot.model_validate(report_view(report))
    presentation = checked.facts.get("presentation") or {}
    configuration = presentation.get("presented_configuration") or {}
    producing = ""
    if configuration:
        producing = ("تنظیم اجرای مولد جواب: `" + configuration["config_id"] + "` · اجرای `"
                     + presentation["presented_run_ref"] + "`\n\n")
    return ("# گزارش SolverScout\n\n" + checked.answer_markdown + "\n\n"
            + "منشأ متن: " + checked.narrative_origin + "\n\n"
            + "علت توقف: " + checked.termination_reason + "\n\n"
            + producing
            + "## شواهد اجرا\n\n````text\n"
            + db.dump({"facts": checked.facts, "usage": checked.usage}) + "\n````\n")


class _ReportMarkdown(MarkdownIt):
    def validateLink(self, url: str) -> bool:
        return url.lower().startswith(("https://", "http://", "#")) and super().validateLink(url)


def _image_as_text(renderer, tokens, idx, options, env):
    return escape(renderer.renderInlineAsText(tokens[idx].children, options, env))


# The JS preset disables raw HTML and enables tables. Images are rendered as text.
_REPORT_MARKDOWN = _ReportMarkdown("js-default").use(report_math)
_REPORT_MARKDOWN.add_render_rule("image", _image_as_text)


def render_answer_markdown(text: str, *, native_math: bool = True) -> str:
    return _REPORT_MARKDOWN.render(text, {"native_math": native_math})


def report_html(report, *, workspace=None, events=()):
    checked = AgentReportSnapshot.model_validate(report_view(report))
    text = render_answer_markdown(checked.answer_markdown)
    sections = report_sections(
        checked.facts.get("workspace") or workspace or {}, checked.facts.get("events", events),
        checked.facts, checked.usage, text, checked.narrative_origin, checked.termination_reason,
    )
    evidence = escape(db.dump({"facts": checked.facts, "usage": checked.usage}))
    return f"""<!doctype html>
<html lang="fa" dir="rtl">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy"
      content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>گزارش ذخیره‌شده SolverScout</title>
<style>
body {{ margin: 0; background: #f5f7fb; color: #172539; font: 1rem/1.8 system-ui, sans-serif; }}
main {{ max-width: 62rem; margin: auto; padding: 1.5rem clamp(1rem, 5vw, 3rem); }}
article, details {{ background: white; border: 1px solid #d5deea; border-radius: .7rem;
  padding: clamp(1rem, 4vw, 2rem); overflow-wrap: anywhere; }}
h1, h2, h3 {{ line-height: 1.4; }}
.report-section {{ margin-block: 1.5rem; }}
.submitted-text {{ white-space: pre-wrap; overflow-wrap: anywhere; unicode-bidi: plaintext; }}
.table-wrap, article {{ overflow-x: auto; }}
.table-wrap:focus-visible {{ outline: 2px solid #154e87; outline-offset: 3px; }}
article > :first-child {{ margin-top: 0; }}
article > :last-child {{ margin-bottom: 0; }}
table {{ border-collapse: collapse; width: 100%; }}
th, td {{ border: 1px solid #d5deea; padding: .5rem .75rem; text-align: start; }}
th, code, pre {{ background: #eef2f8; }}
code, pre {{ direction: ltr; unicode-bidi: isolate; }}
math {{ direction: ltr; unicode-bidi: isolate; }}
math[display="block"] {{ margin-block: .6em; }}
pre {{ padding: .8rem; text-align: left; white-space: pre-wrap; overflow-wrap: anywhere; }}
details {{ margin-top: 1rem; }}
summary {{ cursor: pointer; font-weight: 600; }}
a {{ color: #154e87; }}
</style>
</head>
<body>
<main>
<h1>گزارش ذخیره‌شده SolverScout</h1>
{sections}
<details><summary>شواهد و مصرف</summary><pre dir="ltr">{evidence}</pre></details>
</main>
</body>
</html>"""
