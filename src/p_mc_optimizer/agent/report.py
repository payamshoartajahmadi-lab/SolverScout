"""Render stored records and optional narrative from one snapshot."""
from collections import defaultdict
from html import escape
from statistics import median

from markdown_it import MarkdownIt

from . import storage as db
from .contracts import AgentReportSnapshot
from .report_math import report_math
from .report_sections import report_sections
from .workspace_read import event_rows, workspace_snapshot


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
    "source_refs": "فقط source_ref ثبت‌شدهٔ خروجی search_sources را وارد کن. فایل ورودی از data_refs "
                   "صورت‌بندی و سوابق ابزار قابل پیگیری است.",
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


def check_final(conn, job, final):
    if final.problem_ref:
        _final_ref(conn, job, final, "problem_ref")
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
            by_solver[run["solver_id"]].append(run)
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


def snapshot(conn, job, usage, final):
    identity = job["job_id"]
    records = db.refs(conn, identity)
    for record in records:
        record.pop("storage_name", None)
    by_kind = defaultdict(list)
    for record in records:
        by_kind[record["kind"]].append(record)
    current = (final.problem_ref if final and final.problem_ref else
               by_kind["problem"][-1]["ref"] if by_kind["problem"] else None)
    model = next((row for row in by_kind["problem"] if row["ref"] == current), None)
    runs = [row for row in by_kind["run"] if row["problem_ref"] == current]
    candidate_map = {row["ref"]: row for row in by_kind["candidate"] if row["problem_ref"] == current}
    verified, checks_by_ref = {}, {}
    for row in by_kind["verification"]:
        if row["problem_ref"] != current:
            continue
        for ref, check in zip(row["candidate_refs"], row.get("candidates", [])):
            checks_by_ref[ref] = check
            if ref in candidate_map and check.get("verification_status", check.get("status")) == "verified_feasible":
                verified[ref] = {"candidate": candidate_map[ref], "check": check,
                                 "verification_ref": row["ref"]}
    good = list(verified.values())
    selected = None
    if model is not None and good and len(model["problem"]["objectives"]) == 1:
        sense = model["problem"]["objectives"][0]["sense"]
        eligible = [x for x in good if x["check"].get("objective_values")]
        if eligible:
            selected = (min if sense == "minimize" else max)(eligible, key=lambda x: x["check"]["objective_values"][0])
            selected["run"] = next((x for x in runs if selected["candidate"]["ref"] in x["candidate_refs"]), None)
    invocation_rows = conn.execute("SELECT id,tool,status,result FROM agent_invocations WHERE job=? ORDER BY rowid",
                                   (identity,)).fetchall()
    steps = [{"invocation_id": row["id"], "tool": row["tool"], "status": row["status"],
              "usage": db.json.loads(row["result"])["usage"] if row["result"] else None,
              "error": db.json.loads(row["result"]).get("error") if row["result"] else None}
             for row in invocation_rows]
    facts = {"problem_ref": current, "problem": model, "records": records, "selected": selected,
             "verified_candidates": good, "steps": steps,
             "comparisons": comparisons(runs, model["problem"] if model else None, checks_by_ref),
             "provider": {"model": job["profile"]["model"], "revision": job["profile"]["revision"]},
             "workspace": workspace_snapshot(conn, job, active_problem_ref=current),
             "events": event_rows(conn, identity, include_invocations=False)}
    if "python_backend" in job:
        facts["python_backend"] = job["python_backend"]
    answer = final.answer_markdown if final else (
        "اجرا پایان یافت. نتیجه‌ها و مصرف ثبت‌شده در گزارش آمده‌اند." if good else
        "اجرا پایان یافت. جواب عددی بررسی‌شده برای این نسخهٔ مسئله ثبت نشده است.")
    return AgentReportSnapshot(job_id=identity, status=job["status"], termination_reason=job["termination_reason"],
                               narrative_origin="llm" if final else "deterministic_fallback",
                               answer_markdown=answer, final=final, facts=facts, usage=usage).model_dump(mode="json")


def report_markdown(report):
    checked = AgentReportSnapshot.model_validate(report)
    return ("# گزارش SolverScout\n\n" + checked.answer_markdown + "\n\n"
            + "منشأ متن: " + checked.narrative_origin + "\n\n"
            + "علت توقف: " + checked.termination_reason + "\n\n"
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


def render_answer_markdown(text: str) -> str:
    return _REPORT_MARKDOWN.render(text)


def report_html(report, *, workspace=None, events=()):
    checked = AgentReportSnapshot.model_validate(report)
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
