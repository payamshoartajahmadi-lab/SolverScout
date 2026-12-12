"""Evaluate offline SBS and VBS baselines from a complete, currently validated matrix."""

from __future__ import annotations

import argparse
import csv
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import shlex
import subprocess
import sys

if __package__:
    from . import baseline_metrics as metrics
    from . import validate_performance_matrix as r1
else:
    import baseline_metrics as metrics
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
    return summary, [], [], []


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
    return summary, folds, baselines, aggregates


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


def _analytic_csv(path, fields, rows, kind):
    _write_csv(path, ("data_kind", *fields),
               ({"data_kind": kind, **{key: _analytic_value(row[key]) for key in fields}} for row in rows))


def _command(args):
    argv = ["python", "-B", "scripts/eval_policies.py", "--matrix", str(args.matrix),
            "--manifest", str(args.manifest), "--runner", str(args.runner),
            "--seed-count", str(args.seed_count), "--data-kind", args.data_kind]
    for flag, value in (("--metadata", args.metadata), ("--references", args.references),
                        ("--ela-path", args.ela_path), ("--expected-commit", args.expected_commit)):
        if value is not None:
            argv.extend((flag, str(value)))
    return shlex.join([*argv, "--output-dir", "<new-output-dir>"])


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
    parser.add_argument("--output-dir", type=Path, required=True)
    return parser


def main(argv=None):
    parser = _parser()
    args = parser.parse_args(argv)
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
    summary, folds, baselines, aggregates = _evaluate(args, validation, issues)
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
    except OSError as exc:
        print(f"cannot create analysis evidence: {exc}", file=sys.stderr)
        return 2
    print(summary["status"])
    return 0 if summary["status"] == "COMPLETE" else 1


if __name__ == "__main__":
    raise SystemExit(main())
