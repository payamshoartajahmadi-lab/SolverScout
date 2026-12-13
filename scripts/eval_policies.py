"""Evaluate SBS and VBS and optionally replay offline policies on an R1-validated matrix."""

from __future__ import annotations

import argparse
import csv
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from platform import python_version
import shlex
import subprocess
import sys

if __package__:
    from . import baseline_metrics as metrics
    from . import offline_policies
    from . import validate_performance_matrix as r1
else:
    import baseline_metrics as metrics
    import offline_policies
    import validate_performance_matrix as r1


FOLD_FIELDS = (
    "budget", "test_family", "train_ids", "test_ids", "train_count", "test_count",
    "training_means", "sbs_solver", "sbs_ties",
)
BASELINE_FIELDS = (
    "budget", "instance_id", "family", "dimension", "seeds", "solver_means",
    "sbs_solver", "sbs_nr", "sbs_ties", "vbs_solver", "vbs_nr", "vbs_ties", "gap", "zero_gap",
)
AGGREGATE_FIELDS = (
    "budget", "group_type", "group", "instances", "mean_sbs_nr", "median_sbs_nr",
    "mean_vbs_nr", "median_vbs_nr", "mean_gap", "zero_gap_count", "gate1",
)
ASSUMPTIONS = {
    "seed_aggregation": "Equal arithmetic mean of all ten recorded NR values in each cell.",
    "sbs": "Family-held-out training mean for one budget, using only its 27 training instances.",
    "vbs": "Minimum of the four ten-seed solver means for each held-out instance.",
    "ties": "Select the first exact tie in the fixed solver order and retain all tied solvers.",
    "budgets": "Evaluate and report separately.",
    "missing_nr": "Do not evaluate the affected budget, retain all run identities and analyze the other budget independently.",
    "failure_with_nr": "Retain observed NR, and count the run as a failure in attainment rates.",
    "review_status": "PENDING_PROFESSOR_REVIEW",
}


class InputChanged(ValueError):
    """The analyzer cannot bind its input bytes to R1's current validation."""


def _analyzer_commit():
    try:
        result = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=r1.ROOT, capture_output=True, text=True, check=True,
        )
    except (OSError, subprocess.CalledProcessError):
        return None
    commit = result.stdout.strip()
    return commit if r1.GIT_SHA.fullmatch(commit) else None


def _validated_rows(matrix, digest):
    try:
        raw = matrix.read_bytes()
    except OSError as exc:
        raise InputChanged(f"Matrix could not be reread: {exc.strerror or type(exc).__name__}.") from exc
    actual = sha256(raw).hexdigest()
    if actual != digest:
        raise InputChanged(f"R1 hashed {digest}. The analysis buffer hashed {actual}.")
    return [r1._strict_load(line) for line in BytesIO(raw) if line.strip()]


def _r1_passed(validation):
    return (validation["status"] == "PASS" and validation["all_sections_validated"] is True
            and validation["errors"] == 0 and validation["mode"] == "full")


def _coverage_matches(validation):
    coverage = validation["sections"]["coverage"]
    return (
        validation["parsed_rows"] == validation["expected_keys"] == validation["unique_keys"] == 2880
        and validation["missing_keys"] == validation["unexpected_keys"] == validation["duplicate_rows"] == 0
        and coverage["expected_groups"] == coverage["seen_groups"] == 720
        and coverage["expected_pilot_keys"] == coverage["seen_pilot_keys"] == 20
        and validation["sections"]["ela"]["groups_checked"] == 720
    )


def _diagnostic(summary, reason, detail):
    summary.update(status="REJECTED", reason=reason, reason_detail=detail)
    summary["budgets"] = {
        str(budget): {"status": "NOT_EVALUATED", "gate1": "NOT_EVALUATED",
                      "reason": reason, "mean_gap": None}
        for budget in r1.BUDGETS
    }
    return summary, [], [], [], None


def _evaluate(args, validation, issues):
    summary = {
        "schema_version": "solverscout.baseline_evaluation/1",
        "status": None, "reason": None,
        "data_kind": args.data_kind, "research_result": "NOT_EVALUATED",
        "producer_commit": None, "analyzer_commit": _analyzer_commit(),
        "files": validation["files"], "parsed_rows": validation["parsed_rows"],
        "valid_regret_rows": validation["valid_regret_rows"],
        "r1_status": validation["status"], "r1_errors": validation["errors"],
        "r1_warning_count": validation["warnings"], "run_status_counts": validation["run_status_counts"],
        "warnings": [issue for issue in issues if issue["severity"] == "warning"],
        "settings": {
            "mode": "full", "seed_count": args.seed_count, "seeds": list(metrics.SEEDS),
            "solver_order": list(r1.SOLVERS), "family_order": list(r1.FAMILIES),
            "budgets": list(r1.BUDGETS), "ela_path": validation["ela_path"],
            "gate1_threshold": float(metrics.GATE1_THRESHOLD),
            "target_thresholds": [float(threshold) for threshold in metrics.TARGETS.values()],
            "first_fe_to_target": "N/A", "first_wall_seconds_to_target": "N/A",
        },
        "assumptions": ASSUMPTIONS,
    }
    if not _r1_passed(validation):
        return _diagnostic(summary, "R1_VALIDATION_FAILED", "See validation.json and issues.csv.")
    if not _coverage_matches(validation):
        return _diagnostic(summary, "MATRIX_COVERAGE_MISMATCH", "The full ten-seed matrix shape is required.")
    try:
        rows = _validated_rows(args.matrix, validation["files"]["matrix"]["sha256"])
    except InputChanged as exc:
        return _diagnostic(summary, "INPUT_CHANGED", str(exc))
    summary["producer_commit"] = rows[0]["commit_hash"]
    cards = {row["solver_id"]: row["solver_card"] for row in rows}
    summary["settings"]["solver_cards"] = {solver: cards[solver] for solver in r1.SOLVERS}
    try:
        budgets, folds, baselines, aggregates = metrics.analyze(rows)
    except ValueError as exc:
        return _diagnostic(summary, "MATRIX_STRUCTURE_MISMATCH", str(exc))
    except ArithmeticError as exc:
        return _diagnostic(summary, "INTERNAL_ANALYSIS_ERROR", str(exc))
    completed = sum(budget["status"] == "EVALUATED" for budget in budgets.values())
    if completed == len(r1.BUDGETS):
        summary["status"] = "COMPLETE"
    else:
        summary["status"] = "PARTIAL" if completed else "NOT_EVALUABLE"
        summary["reason"] = "MISSING_NUMERIC_OUTCOME"
    summary["budgets"] = budgets
    return summary, folds, baselines, aggregates, rows


def _write_json(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def _write_csv(path, fields, rows):
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        writer.writerows(rows)


def _analytic_value(value):
    if isinstance(value, (list, dict, bool)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return r1._csv_value(value)


def _analytic_csv(path, fields, rows, kind, *, exact_fractions=False):
    # Exact fraction fields are generated from Fraction, so even negative values contain no external text.
    numeric_text = {key for key in fields if key.endswith("_exact")} if exact_fractions else set()
    _write_csv(path, ("data_kind", *fields),
               ({"data_kind": kind, **{key: row[key] if key in numeric_text else _analytic_value(row[key])
                                       for key in fields}} for row in rows))


def _command(args, *, with_policies=False, with_statistics=False):
    argv = ["python", "-B", "scripts/eval_policies.py", "--matrix", str(args.matrix),
            "--manifest", str(args.manifest), "--runner", str(args.runner),
            "--seed-count", str(args.seed_count), "--data-kind", args.data_kind]
    for flag, value in (("--metadata", args.metadata), ("--references", args.references),
                        ("--ela-path", args.ela_path), ("--expected-commit", args.expected_commit)):
        if value is not None:
            argv.extend((flag, str(value)))
    output = "<new-output-dir>"
    if with_policies:
        argv.append("--with-policies")
        output = str(args.output_dir.with_name(f"{args.output_dir.name}-replay"))
    if with_statistics:
        argv.append("--with-statistics")
    return shlex.join([*argv, "--output-dir", output])


def _run_statistics(budgets):
    lines = [
        "| بودجه | ردیف‌ها | شمار | وضعیت اجراها | میانگین FE شارژشده | میانگین زمان دیواری موجود | شمار زمان‌های موجود | هدف ۰٫۱۰ | هدف ۰٫۰۱ |",
        "|---:|---|---:|---|---:|---:|---:|---:|---:|",
    ]
    for budget, report in budgets.items():
        inputs = report.get("input_runs")
        if not inputs:
            continue
        selections = report.get("selected_runs") or {}
        sets = [("همهٔ ورودی‌ها", inputs)]
        for name, label in (("SBS", "SBS"), ("VBS", "VBS فرضی")):
            if name in selections:
                sets.append((label, selections[name]))
        for label, stats in sets:
            counts = "، ".join(f"`{name}`={count}" for name, count in stats["status_counts"].items()) or "—"
            wall = stats["mean_wall_seconds"] if stats["mean_wall_seconds"] is not None else "N/A"
            rates = stats.get("target_rates")
            targets = [f'{rates[key]["successes"]}/{rates[key]["total"]}' for key in ("0.10", "0.01")] if rates else ["—", "—"]
            lines.append(f'| {budget} | {label} | {stats["count"]} | {counts} | {stats["mean_charged_fe"]} | '
                         f'{wall} | {stats["wall_time_count"]} | {" | ".join(targets)} |')
    return lines if len(lines) > 2 else []


def _markdown(args, summary, has_analysis):
    label = "دادهٔ مصنوعی" if args.data_kind == "synthetic" else "دادهٔ اعلام‌شده به‌عنوان مشاهده‌شده"
    lines = [
        f"# تحلیل آفلاین SBS و VBS — {label}", "",
        f'وضعیت تحلیل `{summary["status"]}` و نتیجهٔ پژوهش `NOT_EVALUATED` است. '
        "نوع داده از برچسب فراخواننده خوانده می‌شود.", "",
        f'شناسهٔ تولیدکننده `{summary["producer_commit"] or "N/A"}` و شناسهٔ تحلیل‌گر '
        f'`{summary["analyzer_commit"] or "N/A"}` است.', "",
        "| بودجه | وضعیت تحلیل | میانگین NR برای SBS | میانگین NR برای VBS فرضی | میانگین فاصله | Gate 1 | علت |",
        "|---:|---|---:|---:|---:|---|---|",
    ]
    for budget, report in summary["budgets"].items():
        values = [report.get(field) for field in ("mean_sbs_nr", "mean_vbs_nr", "mean_gap")]
        numbers = " | ".join(str(value) if value is not None else "—" for value in values)
        lines.append(f'| {budget} | `{report["status"]}` | {numbers} | `{report["gate1"]}` | '
                     f'{report["reason"] or "—"} |')
    for budget, report in summary["budgets"].items():
        if report["gate1"] == "PASS":
            lines.extend(("", f"در بودجهٔ {budget} میانگین فاصله به آستانهٔ ۰٫۱۰ رسید. "
                          "این نتیجه فقط ظرفیت بهبود نسبت به SBS را نشان می‌دهد."))
        elif report["gate1"] == "FAIL":
            lines.extend(("", f"در بودجهٔ {budget} فاصلهٔ کافی برای ادامهٔ ارزیابی موردنظر در این داده مشاهده نشد."))
        if report["status"] == "NOT_EVALUABLE":
            lines.extend(("", f'بودجهٔ {budget} با {report["missing_outcome_count"]} مقدار NR مفقود '
                          "قابل تحلیل نیست. کلیدها و وضعیت این اجراها در summary.json ثبت شده‌اند."))
    if summary.get("reason_detail"):
        lines.extend(("", f'تشخیص `{summary["reason"]}` ثبت شد. {summary["reason_detail"]}'))
    lines.extend(("", *_run_statistics(summary["budgets"]), ""))
    lines.extend((
        "در تحلیل کامل هر بودجه ۳۶ مسئله از چهار خانواده داریم. مسئله‌های یک خانواده ممکن است هم‌بسته باشند "
        "و ۲۸۸۰ ردیف ورودی مشاهده‌های آماری مستقل نیستند. میانگین‌ها از NR ثبت‌شده می‌آیند. "
        "زمان و FE نخستین رسیدن به هدف `N/A` است.", "",
        "فرض‌های تجمیع ده بذر، تعریف VBS، ترتیب تساوی، تفکیک بودجه‌ها و برخورد با شکست یا NR مفقود "
        "برای تفسیر رسمی دادهٔ واقعی در انتظار بررسی استادند.", "",
        "شواهد R1 در [validation.json](validation.json) و [issues.csv](issues.csv) آمده‌اند. "
        "محاسبات، هش‌ها و محدودیت‌ها در [summary.json](summary.json) ثبت شده‌اند.",
    ))
    if has_analysis:
        lines.append("جدول‌های [تقسیم‌ها](folds.csv)، [مبناهای مسئله‌ای](baselines.csv) و "
                     "[خلاصه‌ها](summary.csv) برای بودجه‌های محاسبه‌شده موجودند.")
    lines.extend(("", "فرمان بازتولید با یک پوشهٔ خروجی تازه", "", "````sh", _command(args), "````", ""))
    return "\n".join(lines)


def _policy_markdown(args, summary):
    kind = "دادهٔ مصنوعی" if args.data_kind == "synthetic" else "دادهٔ اعلام‌شده به‌عنوان مشاهده‌شده"
    lines = [
        f"# مقایسهٔ سیاست‌های آفلاین — {kind}", "",
        f'وضعیت تحلیل `{summary["status"]}` است. Gate 2 و نتیجهٔ پژوهش `NOT_EVALUATED` هستند.', "",
        "| بودجه | میانگین فاصلهٔ R2 | Gate 1 | وضعیت R3 | علت |",
        "|---:|---:|---|---|---|",
    ]
    for budget, report in summary["budgets"].items():
        prior = summary["r2_budgets"].get(budget, {})
        reason = report.get("reason") or prior.get("reason") or "—"
        missing_nr = prior.get("missing_outcome_count", 0)
        if missing_nr:
            reason += f" ({missing_nr} مقدار NR مفقود)"
        gap = prior.get("mean_gap")
        lines.append(f'| {budget} | {gap if gap is not None else "—"} | `{prior.get("gate1", "NOT_EVALUATED")}` | '
                     f'`{report["status"]}` | {reason} |')
    for budget, report in summary["budgets"].items():
        if report.get("detail"):
            lines.extend(("", f'بودجهٔ {budget} — {report["detail"]}'))
    if summary.get("reason_detail"):
        lines.extend(("", summary["reason_detail"]))
    overall = [group for group in summary["groups"] if group["group_type"] == "budget"]
    if overall:
        lines.extend((
            "", "| بودجه | سیاست | وضعیت | زوج کامل | تصمیم مفقود | شکست | پایان مهلت | میانگین NR سیاست | نسبت مجموع‌ها | میانگین نسبت‌ها |",
            "|---:|---|---|---:|---:|---:|---:|---:|---:|---:|",
        ))
        for group in overall:
            fields = (
                group["budget"], group["policy"], group["status"], group["complete_pairs"],
                group["missing_decisions"], group["status_counts"].get("failed", 0),
                group["status_counts"].get("timed_out", 0), group["mean_policy_nr"],
                group["ratio_of_sums"], group["mean_defined_ratios"],
            )
            lines.append("| " + " | ".join("—" if field is None else str(field) for field in fields) + " |")
    lines.extend((
        "", "نسبت مجموع‌ها (`ratio_of_sums`)، مجموع بهبود نسبت به SBS را بر مجموع فاصلهٔ SBS تا VBS تقسیم می‌کند. "
        "صورت کسر شامل سهم مسئله‌های کامل با فاصلهٔ صفر هم می‌شود. میانگین نسبت‌ها (`mean_defined_ratios`) "
        "فقط مسئله‌های با فاصلهٔ مثبت را در نظر می‌گیرد. "
        "مخرج صفر یا گروه ناقص در دادهٔ ماشین‌خوان با مقدار null و علت ثبت می‌شود.", "",
        "در هر بودجه ۳۶ مسئله از چهار خانواده داریم و مسئله‌های هم‌خانواده ممکن است هم‌بسته باشند. "
        "هزینه و زمان از ردیف انتخاب‌شده خوانده می‌شوند. بازپخش آفلاین زمان استنتاج آنلاین یا اولین رسیدن به هدف را اندازه نمی‌گیرد.", "",
        "تجمیع ده بذر، تفکیک بودجه‌ها، ترتیب تساوی، برخورد با فقدان نتیجه، شش ویژگی، k=3، "
        "مقیاس‌بندی و دو تعریف کاهش فاصله برای تحلیل واقعی در انتظار تأیید استادند.", "",
        "جزئیات بودجه‌ها در [policy_summary.json](policy_summary.json) و شواهد R2 در [summary.json](summary.json) آمده‌اند.",
    ))
    if overall:
        lines.append("برای بازسازی تصمیم‌ها از [تقسیم‌ها](policy_folds.json)، [پیش‌بینی‌ها](predictions.csv)، "
                     "[امتیازهای مسئله‌ای](policy_instances.csv) و [خلاصهٔ گروه‌ها](policy_summary.csv) استفاده کنید.")
    lines.extend(("", "فرمان بازتولید با پوشهٔ خروجی تازه", "", "````sh", _command(args, with_policies=True), "````", ""))
    return "\n".join(lines)


def _write_policy_evidence(out, args, baseline, policies):
    summary = {
        "schema_version": "solverscout.offline_policy_evaluation/1",
        "status": policies["status"], "reason": policies["reason"],
        "reason_detail": policies.get("reason_detail") or baseline.get("reason_detail"),
        "data_kind": baseline["data_kind"], "research_result": "NOT_EVALUATED", "gate2": "NOT_EVALUATED",
        "producer_commit": baseline["producer_commit"], "analyzer_commit": baseline["analyzer_commit"],
        "files": baseline["files"], "ela_path": baseline["settings"]["ela_path"],
        "python_version": python_version(), "numpy_version": policies["numpy_version"],
        "r1_status": baseline["r1_status"], "r2_status": baseline["status"],
        "r2_reason": baseline["reason"], "r2_budgets": baseline["budgets"],
        "settings": {
            **baseline["settings"], "policy_order": list(offline_policies.POLICIES),
            "features": list(offline_policies.FEATURES), "k": offline_policies.K,
            "random": "SHA-256 loa-seed-v1 seed derivation and NumPy PCG64",
            "rule": "de.original for dimensions <= 10; otherwise cma_es.mealpy",
            "knn_scaling": "Training-only medians, imputation and population standard deviation (ddof=0)",
        },
        "review_status": "PENDING_PROFESSOR_REVIEW",
        "limitations": [
            "36 instances across four potentially dependent families per budget.",
            "Saved charged FE and wall times do not establish online end-to-end timing.",
            "Descriptive replay; no new solver work, objective evaluations, Gate 2 or statistical inference.",
        ],
        "budgets": policies["budgets"], "groups": policies["groups"],
    }
    _write_json(out / "policy_summary.json", summary)
    with (out / "policy_summary.md").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(_policy_markdown(args, summary))
    if policies["folds"]:
        _write_json(out / "policy_folds.json", {
            "data_kind": args.data_kind, "r2_folds": "folds.csv", "folds": policies["folds"],
        })
    for key, filename in (("predictions", "predictions.csv"), ("instances", "policy_instances.csv"),
                          ("groups", "policy_summary.csv")):
        records = policies[key]
        if records:
            _analytic_csv(out / filename, tuple(records[0]), records, args.data_kind, exact_fractions=True)


def _stats_rows(fields):
    return "| " + " | ".join("—" if field is None else str(field) for field in fields) + " |"


def _statistics_markdown(args, summary):
    label = ("**آزمون نرم‌افزار با دادهٔ مصنوعی**" if args.data_kind == "synthetic"
             else "**ورودی با برچسب مشاهده‌شده (`observed`)**. شبیه‌سازی Gate 2 برای این ورودی غیرفعال است.")
    lines = [
        "# مقایسهٔ آماری زوجی سیاست‌ها با SBS", "", label, "",
        f'سلامت اجرا `{summary["status"]}` است. Gate 2 رسمی و نتیجهٔ پژوهش `NOT_EVALUATED` هستند.', "",
        "| بودجه | Gate 1 | وضعیت تحلیل | Gate 2 شبیه‌سازی خام | شبیه‌سازی Holm | علت |",
        "|---:|---|---|---|---|---|",
    ]
    for budget, report in summary["budgets"].items():
        lines.append(_stats_rows((budget, report["gate1"], report["status"],
                                  report["gate2_simulated_raw"], report["gate2_simulated_holm"],
                                  report["reason"])))
    for budget, report in summary["budgets"].items():
        if report.get("detail"):
            lines.extend(("", f'بودجهٔ {budget} — {report["detail"]}'))
    if summary.get("reason_detail"):
        lines.extend(("", summary["reason_detail"]))
    holm = summary["holm"]
    lines.extend((
        "", f'Holm روی خانوادهٔ ثابت {holm["planned"]} مقایسه گزارش می‌شود. '
        f'مقدار p برای {holm["available"]} مقایسه در دسترس بود و {holm["missing"]} مقایسه مقدار p ندارد.',
    ))
    for budget, report in summary["budgets"].items():
        comparisons = [row for row in summary["comparisons"] if str(row["budget"]) == budget]
        if not comparisons:
            continue
        lines.extend((
            "", f"## بودجهٔ {budget}", "",
            "| سیاست | وضعیت | زوج کامل | برد / باخت / تساوی | میانگین d | نسبت مجموع‌ها | W مثبت | W منفی | p خام | p Holm |",
            "|---|---|---:|---|---:|---:|---:|---:|---:|---:|",
        ))
        for row in comparisons:
            lines.append(_stats_rows((row["policy"], row["status"], f'{row["n_complete"]}/{row["n_total"]}',
                                     f'{row["wins"]}/{row["losses"]}/{row["ties"]}', row["delta_nr_exact"],
                                     row["ratio_of_sums_exact"], row["w_plus"], row["w_minus"],
                                     row["p_raw_exact"], row["p_holm_exact"])))
        for row in comparisons:
            raw_reasons = "، ".join(row["gate_raw_reasons"]) or "—"
            holm_reasons = "، ".join(row["gate_holm_reasons"]) or "—"
            lines.extend(("", f'- `{row["policy"]}` · خام `{row["gate2_simulated_raw"]}` ({raw_reasons}) · '
                          f'Holm `{row["gate2_simulated_holm"]}` ({holm_reasons})'))
            if row.get("detail"):
                lines[-1] += f' · {row["detail"]}'
        if report["qualified_raw"] or report["qualified_holm"]:
            raw = "، ".join(report["qualified_raw"]) or "—"
            adjusted = "، ".join(report["qualified_holm"]) or "—"
            lines.extend(("", f"سیاست‌های عبوری در شبیه‌سازی خام {raw} و در تحلیل حساسیت Holm {adjusted} هستند."))
        intervals = [(row["policy"], metric, interval) for row in comparisons
                     for metric, interval in (row["bootstrap"] or {}).items()]
        if intervals:
            lines.extend((
                "", "| سیاست | شاخص | بازهٔ صدکی ۹۵٪ | تکرار معتبر | وضعیت |",
                "|---|---|---|---:|---|",
            ))
            for policy, metric, interval in intervals:
                limits = ("—" if interval["lower"] is None else
                          f'{interval["lower"]:.12g} تا {interval["upper"]:.12g}')
                status = "، ".join(interval["flags"]) or interval["status"]
                if interval.get("reason"):
                    status += f' ({interval["reason"]})'
                lines.append(_stats_rows((policy, metric, limits, f'{interval["valid"]}/{interval["requested"]}', status)))
        families = [row for row in summary["families"] if str(row["budget"]) == budget]
        if families:
            lines.extend((
                "", "| خانواده | سیاست | زوج کامل | برد / باخت / تساوی | میانگین d | میانهٔ d | نسبت مجموع‌ها | میانگین نسبت‌ها |",
                "|---|---|---:|---|---:|---:|---:|---:|",
            ))
            for row in families:
                lines.append(_stats_rows((row["family"], row["policy"], f'{row["n_complete"]}/{row["n_total"]}',
                                         f'{row["wins"]}/{row["losses"]}/{row["ties"]}', row["delta_nr_exact"],
                                         row["median_delta_nr_exact"], row["ratio_of_sums_exact"],
                                         row["mean_defined_ratios_exact"])))
    lines.extend((
        "", "اختلاف هر زوج `d = S − P` و فاصلهٔ `g = S − V` است. "
        "`ratio_of_sums` برابر `sum(d)/sum(g)` و `mean_defined_ratios` میانگین `d/g` در زوج‌های دارای g مثبت است. "
        "صفرهای d در پوشش می‌مانند و فقط از رتبه‌بندی Wilcoxon حذف می‌شوند. "
        "اگر همهٔ اختلاف‌ها صفر باشند p برابر یک گزارش می‌شود.", "",
        "شبیه‌سازی Gate 2 به حداقل ۳۰ زوج کامل، نسبت مجموع‌های دست‌کم ۰٫۳۰، میانگین اختلاف و "
        "تفاضل رتبهٔ مثبت و منفی هر دو مثبت و `p < 0.05` نیاز دارد.", "",
        "۳۶ مسئله در چهار خانواده قرار دارند. هم‌بستگی درون خانواده و هم‌پوشانی دادهٔ آموزش LOFO "
        "تفسیر آزمون شرطی علامت‌ها را محدود می‌کنند. bootstrap درون سلول خانواده و بُعد و با پیش‌بینی‌های ثابت انجام می‌شود. "
        "این بازه‌ها عدم‌قطعیت آموزش دوباره یا تعمیم به خانواده‌های تازه را اندازه نمی‌گیرند.", "",
        "تعریف اثر اصلی، آزمون دوطرفه و برخورد با تساوی و صفر، جهت بهبود، شمار زوج‌ها، "
        "خانوادهٔ شش‌تایی Holm و نقش توقف Gate 1، و طراحی bootstrap برای تحلیل واقعی در انتظار تأیید استادند.", "",
        "شواهد بالادست در [validation.json](validation.json)، [summary.json](summary.json) و "
        "[policy_summary.json](policy_summary.json) آمده‌اند. جزئیات دقیق در [statistics.json](statistics.json) ثبت شده‌اند.",
    ))
    if summary["comparisons"]:
        lines.append("جدول‌های [سیاست‌ها](statistics.csv)، [زوج‌ها](statistical_pairs.csv) و "
                     "[خانواده‌ها](family_statistics.csv) برای بازبینی در دسترس‌اند.")
    lines.extend(("", "فرمان بازتولید با مسیر خروجی تازه", "", "````sh",
                  _command(args, with_policies=True, with_statistics=True), "````", ""))
    return "\n".join(lines)


def _write_statistics(out, args, baseline, policies, analysis):
    holm = analysis["holm"]
    evidence = {
        "r1": "validation.json", "r2": "summary.json", "r3": "policy_summary.json",
        **({"r3_predictions": "predictions.csv", "r3_instances": "policy_instances.csv",
            "r3_folds": "policy_folds.json", "r3_groups": "policy_summary.csv"} if policies["folds"] else {}),
    }
    summary = {
        **{key: value for key, value in analysis.items() if key != "pairs"},
        "schema_version": "solverscout.paired_statistics/1",
        "data_kind": baseline["data_kind"], "gate2": "NOT_EVALUATED", "research_result": "NOT_EVALUATED",
        "r1_status": baseline["r1_status"], "r2_status": baseline["status"], "r3_status": policies["status"],
        "reason_detail": analysis.get("reason_detail") or baseline.get("reason_detail"),
        "producer_commit": baseline["producer_commit"], "analyzer_commit": baseline["analyzer_commit"],
        "files": baseline["files"], "evidence": evidence, "python_version": python_version(),
        "r3_numpy_version": policies["numpy_version"],
        "holm": {**holm, "available": holm["observed"], "missing": holm["planned"] - holm["observed"]},
        "settings": {
            "budgets": list(r1.BUDGETS), "policy_order": list(offline_policies.POLICIES),
            "family_order": list(r1.FAMILIES), "dimensions": list(r1.DIMENSIONS), "seeds": list(metrics.SEEDS),
            "wilcoxon": "Two-sided exact conditional signed-rank; average ties; drop exact zeros from ranks only.",
            "primary_effect": "ratio_of_sums", "secondary_effect": "mean_defined_ratios",
            "gate2_thresholds": {"minimum_complete_pairs": 30, "ratio_at_least_exact": "3/10", "p_below_exact": "1/20"},
            "bootstrap": {"seed": 1405, "replicates": 10000, "generator": "PCG64",
                          "strata": "family x dimension", "confidence": 0.95, "quantile_method": "linear"},
            "review_status": "PENDING_PROFESSOR_REVIEW",
        },
        "limitations": [
            "36 held-out instances in four families with possible within-family and shared-training dependence.",
            "Bootstrap is conditional on fixed strata and fixed predictions; it does not refit or measure generalization.",
            "Holm is a sensitivity analysis using six planned comparisons, including unobserved tests in the family size.",
            "Gate 2 simulations are restricted to synthetic inputs. Real policy deployability and online costs are unevaluated.",
        ],
    }
    _write_json(out / "statistics.json", summary)
    with (out / "statistics.md").open("x", encoding="utf-8", newline="\n") as stream:
        stream.write(_statistics_markdown(args, summary))
    for key, filename in (("comparisons", "statistics.csv"), ("pairs", "statistical_pairs.csv"),
                          ("families", "family_statistics.csv")):
        records = analysis[key]
        if records:
            _analytic_csv(out / filename, tuple(records[0]), records, args.data_kind, exact_fractions=True)


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--metadata", type=Path, help="Defaults to MATRIX with .meta.json suffix.")
    parser.add_argument("--manifest", type=Path, default=r1.ROOT / "examples" / "benchmark_research.json")
    parser.add_argument("--references", type=Path, help="Defaults to reference_file in the manifest.")
    parser.add_argument("--runner", type=Path, default=r1.ROOT / "scripts" / "run_performance_matrix.py")
    parser.add_argument("--seed-count", type=int, choices=(10,), default=10)
    parser.add_argument("--ela-path", help="Dotted row path for the R1 ELA field.")
    parser.add_argument("--expected-commit", help="Expected full Git SHA of the input data producer.")
    parser.add_argument("--data-kind", choices=("synthetic", "observed"), required=True)
    parser.add_argument("--with-policies", action="store_true", help="Replay the offline policies after R2 Gate 1.")
    parser.add_argument("--with-statistics", action="store_true",
                        help="Analyze paired policy outcomes. Requires --with-policies.")
    parser.add_argument("--output-dir", type=Path, required=True)
    return parser


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
    if args.with_statistics and not args.with_policies:
        parser.error("--with-statistics requires --with-policies")
    if args.expected_commit is not None and not r1.GIT_SHA.fullmatch(args.expected_commit):
        parser.error("--expected-commit must be a lowercase 40-digit Git SHA")
    if args.ela_path is not None and any(not part.strip() for part in args.ela_path.split(".")):
        parser.error("--ela-path must contain nonempty field names")
    out = args.output_dir
    if out.exists() or out.is_symlink():
        print("output directory already exists; use a new directory", file=sys.stderr)
        return 2

    args.mode = "full"
    validation, issues = r1._audit(args)
    summary, folds, baselines, aggregates, rows = _evaluate(args, validation, issues)
    policies = None
    statistical_analysis = None
    environment_error = None
    if args.with_policies:
        try:
            policies = offline_policies.analyze(rows, summary["budgets"], folds, baselines, validation["ela_path"])
        except offline_policies.NumpyUnavailable as exc:
            environment_error = str(exc)
    if args.with_statistics and policies is not None:
        if __package__:
            from . import paired_statistics
        else:
            import paired_statistics
        try:
            statistical_analysis = paired_statistics.analyze(
                policies, summary["budgets"], folds, baselines, args.data_kind,
            )
        except paired_statistics.BootstrapEnvironmentError as exc:
            environment_error = str(exc)
    try:
        out.mkdir(parents=True, exist_ok=False)
        _write_csv(out / "issues.csv", r1.ISSUE_FIELDS,
                   ({key: r1._csv_value(value) for key, value in issue.items()} for issue in issues))
        _write_json(out / "validation.json", validation)
        _write_json(out / "summary.json", summary)
        with (out / "summary.md").open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(_markdown(args, summary, bool(folds)))
        if folds:
            _analytic_csv(out / "folds.csv", FOLD_FIELDS, folds, args.data_kind)
            _analytic_csv(out / "baselines.csv", BASELINE_FIELDS, baselines, args.data_kind)
            _analytic_csv(out / "summary.csv", AGGREGATE_FIELDS, aggregates, args.data_kind)
        if policies is not None:
            _write_policy_evidence(out, args, summary, policies)
        if statistical_analysis is not None:
            _write_statistics(out, args, summary, policies, statistical_analysis)
    except OSError as exc:
        print(f"cannot create analysis evidence: {exc}", file=sys.stderr)
        return 2
    if environment_error is not None:
        print(environment_error, file=sys.stderr)
        return 2
    upstream = policies if policies is not None else summary
    reports = ((summary, upstream, statistical_analysis) if statistical_analysis is not None else (upstream,))
    print(reports[-1]["status"])
    return 0 if all(report["status"] in ("COMPLETE", "SKIPPED_GATE1") for report in reports) else 1


if __name__ == "__main__":
    raise SystemExit(main())
