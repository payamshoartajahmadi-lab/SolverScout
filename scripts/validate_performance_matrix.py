"""Audit saved SolverScout performance matrix records without evaluating the problems."""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timedelta
import csv
from hashlib import sha256
from itertools import product
import json
import math
from pathlib import Path
import re
import sys

if __package__:
    from .performance_matrix_checks import validate_rows
else:
    from performance_matrix_checks import validate_rows


ROOT = Path(__file__).resolve().parents[1]
BUDGETS = (10_000, 20_000)
SOLVERS = ("abc.original", "cma_es.mealpy", "de.original", "pso.original")
FAMILIES = ("sphere", "rosenbrock", "rastrigin", "ackley")
DIMENSIONS = (5, 10, 20)
TIME_CAP = 300
SECTION_NAMES = ("coverage", "structure", "provenance", "accounting", "regret", "ela")
ACCOUNTING_SECTIONS = ("budget", "timing")
ISSUE_FIELDS = ("section", "code", "severity", "run_key", "line", "message")
SHA256 = re.compile(r"[a-f0-9]{64}")
GIT_SHA = re.compile(r"[a-f0-9]{40}")


def _json_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError(f"duplicate member {key!r}")
        obj[key] = value
    return obj


def _invalid_constant(value):
    raise ValueError(f"nonstandard JSON number {value}")


def _finite_float(value):
    number = float(value)
    if not math.isfinite(number):
        return _invalid_constant(value)
    return number


def _strict_load(raw):
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_json_object,
                       parse_constant=_invalid_constant, parse_float=_finite_float)
    if b"\\u" in raw:
        # Escaped lone surrogates can parse as Python strings but cannot be exported as UTF-8.
        json.dumps(value, ensure_ascii=False).encode("utf-8")
    return value


def _record_file(files, role, path, digest, size):
    files[role] = {"name": path.name, "sha256": digest, "bytes": size}


def _read(files, role, path, issue, *, as_json=True):
    try:
        raw = path.read_bytes()
    except OSError as exc:
        issue("provenance", "INPUT_READ_ERROR", f"{role}: {exc.strerror or type(exc).__name__}")
        _record_file(files, role, path, None, None)
        return None
    _record_file(files, role, path, sha256(raw).hexdigest(), len(raw))
    if not as_json:
        return raw
    try:
        value = _strict_load(raw)
        if not isinstance(value, dict):
            raise ValueError("expected a JSON object")
        return value
    except (ValueError, RecursionError) as exc:
        issue("provenance", "INVALID_INPUT_JSON", f"{role}: {exc}")
        return None


def _rows(files, path, issue):
    records, size = [], 0
    digest = sha256()
    try:
        with path.open("rb") as stream:
            for number, raw in enumerate(stream, 1):
                digest.update(raw)
                size += len(raw)
                if not raw.strip():
                    continue
                try:
                    obj = _strict_load(raw)
                    if not isinstance(obj, dict):
                        raise ValueError("expected a JSON object")
                except (ValueError, RecursionError) as exc:
                    issue("structure", "INVALID_JSONL_ROW", f"{exc}. Input left unchanged.", line=number)
                    continue
                records.append((number, obj))
    except OSError as exc:
        issue("structure", "MATRIX_READ_ERROR", f"matrix: {exc.strerror or type(exc).__name__}")
        _record_file(files, "matrix", path, None, None)
    else:
        _record_file(files, "matrix", path, digest.hexdigest(), size)
    return records


def _is_digest(value, pattern):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _manifest_instances(manifest, seed_count, issue):
    instances = {}
    seeds = manifest.get("master_seeds")
    items = manifest.get("instances")
    if (manifest.get("schema_version") != "1.0" or manifest.get("provider_profile_revision") is not None
            or type(manifest.get("max_compute_seconds")) is not int or manifest["max_compute_seconds"] != TIME_CAP
            or not isinstance(manifest.get("suite_id"), str) or not isinstance(manifest.get("generator_version"), str)):
        issue("provenance", "INVALID_MANIFEST", "Expected a deterministic schema 1.0 research manifest with a 300-second cap.")
    if (not isinstance(seeds, list) or not all(type(seed) is int and seed >= 0 for seed in seeds)
            or len(set(seeds)) != len(seeds) or len(seeds) < seed_count):
        issue("coverage", "INVALID_MASTER_SEEDS", "Expected enough unique, nonnegative integer master seeds.")
        seeds = []
    if not isinstance(items, list):
        issue("coverage", "INVALID_MANIFEST_INSTANCES", "Manifest instances must be an array.")
        return instances, seeds
    for item in items:
        name = item.get("instance_id") if isinstance(item, dict) else None
        if (not isinstance(name, str) or not name or "|" in name or name in instances
                or type(item.get("dimensions")) is not int or item["dimensions"] <= 0
                or type(item.get("generator_seed")) is not int or item["generator_seed"] < 0
                or item.get("split") not in ("train", "development", "test")
                or not _is_digest(item.get("problem_math_hash"), SHA256)):
            issue("provenance", "INVALID_INSTANCE", "Manifest instance identity, dimension, split, seed or math hash is invalid.")
            continue
        instances[name] = item
    distribution = Counter((name.split("_")[0], item["dimensions"]) for name, item in instances.items())
    if distribution != {key: 3 for key in product(FAMILIES, DIMENSIONS)}:
        issue("coverage", "INVALID_MANIFEST_INSTANCES", "Expected 36 unique instances, three per family and dimension.")
    return instances, seeds


def _verify_metadata(metadata, manifest, files, expected_commit, issue):
    if metadata is None:
        return
    provenance = metadata.get("provenance")
    if not isinstance(provenance, dict):
        issue("provenance", "INVALID_PROVENANCE", "Metadata provenance must be an object.")
        provenance = {}
    required_match = {
        "suite_id": manifest.get("suite_id"),
        "generator_version": manifest.get("generator_version"),
        "manifest_sha256": files.get("manifest", {}).get("sha256"),
        "reference_sha256": files.get("references", {}).get("sha256"),
        "budgets": list(BUDGETS),
        "solver_ids": list(SOLVERS),
        "master_seeds": manifest.get("master_seeds"),
        "max_compute_seconds": manifest.get("max_compute_seconds"),
    }
    for field, expected in required_match.items():
        if expected is None or type(metadata.get(field)) is not type(expected) or metadata[field] != expected:
            issue("provenance", "METADATA_MISMATCH", f"{field} differs from the research contract or supplied input.")
    for field in ("master_seeds", "budgets"):
        entries = metadata.get(field)
        if isinstance(entries, list) and any(type(item) is not int for item in entries):
            issue("provenance", "INVALID_METADATA", f"{field} must contain only integers.")
    if type(metadata.get("worker_count")) is not int or metadata["worker_count"] < 1:
        issue("provenance", "INVALID_METADATA", "worker_count must be a positive integer.")
    hardware = metadata.get("hardware_environment")
    if (not isinstance(hardware, dict)
            or any(not isinstance(hardware.get(field), str) or not hardware[field]
                   for field in ("python", "platform", "numpy", "mealpy"))
            or not isinstance(hardware.get("processor"), str)
            or "cpu_count" not in hardware
            or (hardware["cpu_count"] is not None and
                (type(hardware["cpu_count"]) is not int or hardware["cpu_count"] < 1))):
        issue("provenance", "INVALID_METADATA", "hardware_environment is missing runner hardware or version fields.")
    try:
        if datetime.fromisoformat(metadata.get("created_at_utc")).utcoffset() != timedelta(0):
            raise ValueError("expected UTC")
    except (TypeError, ValueError):
        issue("provenance", "INVALID_METADATA", "created_at_utc must be an ISO 8601 UTC timestamp.")
    if not _is_digest(provenance.get("commit_hash"), GIT_SHA):
        issue("provenance", "INVALID_COMMIT_HASH", "Metadata must record a full 40-digit Git SHA.")
    elif expected_commit is not None and provenance["commit_hash"] != expected_commit:
        issue("provenance", "COMMIT_HASH_MISMATCH", "Metadata commit differs from --expected-commit.")
    for diff in ("working_tree_diff_sha256", "staged_diff_sha256"):
        if not _is_digest(provenance.get(diff), SHA256):
            issue("provenance", "INVALID_PROVENANCE_HASH", f"Missing or invalid {diff}.")
    if not isinstance(provenance.get("working_tree_status"), str):
        issue("provenance", "INVALID_METADATA", "working_tree_status must be a string.")
    elif provenance["working_tree_status"]:
        issue("provenance", "DIRTY_RECORDED_WORKTREE", "Metadata records a dirty worktree.",
              severity="warning")
    runner_digest = files["runner"]["sha256"]
    if runner_digest is None or provenance.get("runner_sha256") != runner_digest:
        issue("provenance", "RUNNER_HASH_MISMATCH", "Recorded runner SHA-256 differs from the supplied runner bytes.")


def _run_key(instance, solver, budget, seed):
    return f"{instance}|{solver}|{budget}|{seed}"


def _expectations(instances, seeds, mode, seed_count):
    if len(instances) != 36 or not seeds:
        return None, set()
    cases = list(product(instances, BUDGETS))
    pilot_cases = [cases[round(step * (len(cases) - 1) / 4)] for step in range(5)]
    pilot = {_run_key(instance, solver, budget, seeds[0])
             for instance, budget in pilot_cases for solver in SOLVERS}
    if mode == "pilot":
        return pilot, pilot
    expected = {_run_key(instance, solver, budget, seed)
                for instance, solver, budget, seed in product(instances, SOLVERS, BUDGETS, seeds[:seed_count])}
    return expected, pilot


def _group(key):
    instance, _, budget, seed = key.split("|")
    return instance, budget, seed


def _cover(records, expected, pilot, issue):
    seen = {}
    checked, duplicates = [], set()
    duplicate_rows = 0
    for line, row in records:
        key = row.get("run_key")
        if not isinstance(key, str) or not key:
            issue("structure", "INVALID_RUN_KEY", "Expected a nonempty string run_key.", line=line)
            continue
        if key in seen:
            duplicates.add(key)
            duplicate_rows += 1
            issue("coverage", "DUPLICATE_KEY", f"First occurrence at line {seen[key]}.", key, line)
        else:
            seen[key] = line
        if expected is None:
            continue
        if key not in expected:
            issue("coverage", "EXTRA_KEY", "Unexpected run key for the selected mode and seeds.", key, line)
            continue
        instance, solver, budget, seed = key.split("|")
        parts = {"instance_id": instance, "solver_id": solver, "budget": int(budget), "seed": int(seed)}
        mode = "pilot" if key in pilot else "full"
        parts["batch_mode"] = mode
        mismatches = [name for name, value in parts.items()
                      if type(row.get(name)) is not type(value) or row[name] != value]
        for name in mismatches:
            issue("structure", "KEY_FIELD_MISMATCH", f"{name} must match {parts[name]!r}.", key, line)
        if not mismatches:
            checked.append((line, row))
    counts = {"unique_input_keys": len(seen), "duplicate_keys": len(duplicates), "duplicate_rows": duplicate_rows}
    if expected is None:
        return {
            **counts, "status": "NOT_RUN", "expected_keys": None, "seen_keys": len(seen),
            "expected_groups": None, "seen_groups": None, "missing_keys": None, "extra_keys": None,
        }, checked
    matched = expected.intersection(seen)
    missing, extra = expected.difference(seen), set(seen).difference(expected)
    for key in sorted(missing):
        issue("coverage", "MISSING_KEY", "Expected run is absent.", key)
    return {
        "expected_keys": len(expected), "expected_groups": len({_group(key) for key in expected}),
        "seen_keys": len(matched), "seen_groups": len({_group(key) for key in matched}),
        **counts, "missing_keys": len(missing), "extra_keys": len(extra), "expected_pilot_keys": len(pilot),
        "seen_pilot_keys": len(pilot.intersection(seen)),
    }, checked


def _references_path(manifest, args, issue):
    if args.references is not None:
        return args.references
    reference = manifest.get("reference_file")
    if isinstance(reference, str) and reference:
        root = args.manifest.resolve().parent
        path = (root / reference).resolve()
        if path.is_relative_to(root):
            return path
    issue("provenance", "INVALID_REFERENCE_PATH", "Manifest reference_file must resolve within its directory.")
    return None


def _summarize_sections(details, issues):
    counts = defaultdict(Counter)
    for finding in issues:
        counts[finding["section"]][finding["severity"]] += 1

    def summarize(name):
        stats = details.get(name, {})
        errors, warnings = counts[name]["error"], counts[name]["warning"]
        return {
            **stats, "status": "FAIL" if errors else stats.get("status", "PASS"),
            "errors": errors, "warnings": warnings,
        }

    checks = {name: summarize(name) for name in ACCOUNTING_SECTIONS}
    states = {check["status"] for check in checks.values()}
    sections = {name: summarize(name) for name in SECTION_NAMES}
    sections["accounting"].update(
        status="FAIL" if "FAIL" in states else "PASS" if states == {"PASS"} else "NOT_RUN",
        errors=sum(check["errors"] for check in checks.values()),
        warnings=sum(check["warnings"] for check in checks.values()),
    )
    split_status = {name: check["status"] for name, check in checks.items()}
    return sections, split_status


def _audit(args):
    files, issues = {}, []

    def issue(section, code, message, run_key=None, line=None, severity="error"):
        issues.append(dict(section=section, code=code, severity=severity,
                           run_key=run_key, line=line, message=message))

    records = _rows(files, args.matrix, issue)
    metadata = _read(files, "metadata", args.metadata or args.matrix.with_suffix(".meta.json"), issue)
    manifest = _read(files, "manifest", args.manifest, issue) or {}
    references_path = _references_path(manifest, args, issue)
    references = _read(files, "references", references_path, issue) if references_path is not None else None
    _read(files, "runner", args.runner, issue, as_json=False)
    instances, seeds = _manifest_instances(manifest, args.seed_count, issue)
    _verify_metadata(metadata, manifest, files, args.expected_commit, issue)
    expected, pilot = _expectations(instances, seeds, args.mode, args.seed_count)
    coverage, checked = _cover(records, expected, pilot, issue)
    counts = Counter(row.get("run_status") if isinstance(row.get("run_status"), str) else "<invalid>"
                     for _, row in records)
    details = validate_rows(checked, instances, references or {}, metadata or {}, TIME_CAP, args.ela_path, issue)
    details["coverage"] = coverage
    sections, split_status = _summarize_sections(details, issues)
    section_status = {name: result["status"] for name, result in sections.items()} | split_status
    failed = any(value == "FAIL" for value in section_status.values())
    # Keep the established CSV section name for both checks; expose their separate status in JSON.
    for finding in issues:
        if finding["section"] in ACCOUNTING_SECTIONS:
            finding["section"] = "accounting"
    issue_counts = Counter(finding["code"] for finding in issues)
    severities = Counter(finding["severity"] for finding in issues)
    return {
        "schema_version": "solverscout.performance_matrix_validation/1",
        "status": "FAIL" if failed else "PASS",
        "all_sections_validated": all(value == "PASS" for value in section_status.values()),
        "mode": args.mode, "seed_count": 1 if args.mode == "pilot" else args.seed_count,
        "research_result": "NOT_EVALUATED", "sections": sections,
        "parsed_rows": len(records), "run_status_counts": dict(sorted(counts.items())),
        "files": files,
        "expected_keys": coverage["expected_keys"], "unique_keys": coverage["unique_input_keys"],
        "missing_keys": coverage["missing_keys"], "unexpected_keys": coverage["extra_keys"],
        "duplicate_rows": coverage["duplicate_rows"], "valid_regret_rows": sections["regret"]["valid_values"],
        "ela_status": sections["ela"]["status"], "ela_path": sections["ela"]["path"],
        "section_status": section_status, "issue_counts": dict(sorted(issue_counts.items())),
        "errors": severities["error"], "warnings": severities["warning"],
    }, issues


def _csv_value(value):
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", "--runs", type=Path, required=True, help="Saved performance matrix JSONL.")
    parser.add_argument("--metadata", "--meta", type=Path, help="Defaults to MATRIX with .meta.json suffix.")
    parser.add_argument("--manifest", type=Path, default=ROOT / "examples" / "benchmark_research.json")
    parser.add_argument("--references", type=Path, help="Defaults to reference_file in the manifest.")
    parser.add_argument("--runner", type=Path, default=ROOT / "scripts" / "run_performance_matrix.py",
                        help="Runner source file to hash. It will never be executed.")
    parser.add_argument("--expected-commit", help="Optional expected full Git SHA for input provenance.")
    parser.add_argument("--mode", choices=("pilot", "full"), default="pilot")
    parser.add_argument("--seed-count", type=int, default=10, help="Number of leading manifest seeds for Full.")
    parser.add_argument("--ela-path", "--ela-field", help="Dotted row path for the ela.v1 object.")
    parser.add_argument("--out-dir", "--output-dir", type=Path, required=True, help="New output directory.")
    args = parser.parse_args(argv)
    if args.seed_count < 10:
        parser.error("--seed-count must be at least 10")
    if args.expected_commit is not None and not _is_digest(args.expected_commit, GIT_SHA):
        parser.error("--expected-commit must be a lowercase 40-digit Git SHA")
    if args.ela_path is not None and any(not part.strip() for part in args.ela_path.split(".")):
        parser.error("--ela-path must contain nonempty field names")

    if args.out_dir.exists() or args.out_dir.is_symlink():
        print("output directory already exists; use a new directory", file=sys.stderr)
        return 2
    summary, issues = _audit(args)
    try:
        args.out_dir.mkdir(parents=True, exist_ok=False)
        with (args.out_dir / "issues.csv").open("x", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, ISSUE_FIELDS)
            writer.writeheader()
            writer.writerows({field: _csv_value(value) for field, value in row.items()} for row in issues)
        with (args.out_dir / "validation.json").open("x", encoding="utf-8", newline="\n") as stream:
            json.dump(summary, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
    except OSError as exc:
        print(f"cannot create validation evidence: {exc}", file=sys.stderr)
        return 2
    print(summary["status"])
    return 1 if summary["status"] == "FAIL" else 0


if __name__ == "__main__":
    raise SystemExit(main())
