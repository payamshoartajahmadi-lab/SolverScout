"""Orchestrate P4's read-only, frozen R1–R4 analysis and evidence handoff.

Inputs are saved records only. The runner is passed to the validator as a file
to hash. This wrapper neither imports nor executes it and never deploys a
selection policy. Keep observed-data output private.
"""

from __future__ import annotations

import argparse
import csv
from datetime import datetime, timezone
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
import json
import os
from pathlib import Path
import platform
import re
import subprocess
import sys


PRODUCT_ROOT = Path(__file__).resolve().parents[1]
P3_BASE = "a7643300ce71f30d9309308f3d7a4744cd981aaf"
PROTOCOL_SHA = "711236d1d737a0eee3869e2b549d65ff1c87cf48"
ANALYZER_SHA = "edf02e1a298cdcc9b0a9df183772c7fecd1b2b79"
BUDGETS = (10_000, 20_000)
SEEDS = tuple(range(1405, 1415))
FAMILIES = ("sphere", "rosenbrock", "rastrigin", "ackley")
SOLVERS = ("abc.original", "cma_es.mealpy", "de.original", "pso.original")
POLICIES = ("random_solver", "rule_based", "ela_knn")
EXPLORATORY = {
    "product_catalog": "NO_COMPARABLE_PRODUCT_TRACE",
    "pilot_racing": "NO_REMAINING_BUDGET_TRACE",
    "llm_without_ela": "NO_COMPARABLE_LLM_TRACE_AND_COST",
    "llm_with_ela": "NO_COMPARABLE_LLM_TRACE_ELA_BINDING_AND_COST",
    "hybrid": "NO_COMPARABLE_HYBRID_TRACE_AND_COST",
}
FEATURES = (
    "linear_model_r2", "quadratic_model_r2", "interaction_strength",
    "objective_skewness", "objective_excess_kurtosis", "objective_correlation_mean",
)
INPUT_ROLES = ("matrix", "metadata", "manifest", "references", "runner")
SHA_RE = re.compile(r"[a-f0-9]{40}")
DIGEST_RE = re.compile(r"[a-f0-9]{64}")
AUTH_SCHEMA = "solverscout.p4.authorization/1"
REVIEW_FIELDS = (
    "seed_aggregation", "primary_effect", "wilcoxon_direction",
    "zero_treatment", "multiple_comparisons", "cost_treatment",
)
COVERAGE_FIELDS = (
    "budget", "policy", "status", "reason", "evidence", "eligible_for_deployment",
    "known_mean_charged_fe", "known_mean_wall_seconds", "wall_time_count",
    "known_status_counts", "target_rates", "estimated_selection_overhead_fe",
    "estimated_selection_overhead_wall_seconds", "time_to_target", "cost_comparison",
)
TRAINING_FIELDS = (
    "fold_id", "budget", "test_family", "instance_id", "seed", "solver_id",
    "algorithm_id", "config_id", "run_key", "matrix_sha256", "source_line",
    "profile_sha256",
)
ZERO_CONSUMPTION = {"solver_runs": 0, "objective_evaluations": 0, "llm_calls": 0, "matrix_runs": 0}
UNKNOWN = "NOT_EVALUATED"


def _now():
    return datetime.now(timezone.utc).isoformat()


def _canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False).encode("utf-8")


def _hash_text(value):
    return sha256(value.encode("utf-8")).hexdigest()


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON member")
        result[key] = value
    return result


def _invalid_constant(_):
    raise ValueError("Nonstandard JSON constant")


def _decode(raw):
    value = json.loads(raw, object_pairs_hook=_json_object, parse_constant=_invalid_constant)
    # Reject non-finite floats and escaped lone surrogates, including nested fields.
    _canonical(value)
    return value


def _load_json(path):
    value = _decode(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return value


def _write_json(path, value):
    with path.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
        stream.write("\n")


def _replace_json(path, value):
    temporary = path.with_suffix(path.suffix + ".tmp")
    _write_json(temporary, value)
    temporary.replace(path)


def _write_csv(path, fields, rows):
    with path.open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fields)
        writer.writeheader()
        writer.writerows(rows)


def _git(path, *args):
    return subprocess.check_output(["git", "-C", str(path), *args], text=True,
                                   stderr=subprocess.DEVNULL).strip()


def _checkout(path):
    """Report exact Git identity and cleanliness without changing any checkout."""
    try:
        if Path(_git(path, "rev-parse", "--show-toplevel")).resolve() != path:
            return {"commit": None, "dirty": None}
        return {"commit": _git(path, "rev-parse", "HEAD"),
                "dirty": bool(_git(path, "status", "--porcelain", "--untracked-files=all"))}
    except (OSError, subprocess.SubprocessError):
        return {"commit": None, "dirty": None}


def _fingerprint(path):
    if path is None:
        return {"status": "MISSING", "sha256": None, "bytes": None}
    try:
        if not path.is_file():
            raise OSError("Not a regular file")
        digest = sha256()
        size = 0
        with path.open("rb") as stream:
            for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                digest.update(chunk)
                size += len(chunk)
        return {"status": "READ", "sha256": digest.hexdigest(), "bytes": size}
    except OSError:
        return {"status": "UNREADABLE", "sha256": None, "bytes": None}


def _fingerprints(paths):
    return {role: _fingerprint(path) for role, path in paths.items()}


def _date(value):
    if not isinstance(value, str):
        raise ValueError("Expected timestamp with UTC offset")
    parsed = datetime.fromisoformat(value)
    if parsed.utcoffset() is None:
        raise ValueError("Expected timestamp with UTC offset")
    return parsed.isoformat()


def _nonempty(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("Expected nonempty attestation reference")
    return value


def _professor_record(value):
    if value is None:
        return {"status": "PENDING_PROFESSOR_REVIEW",
                "reviewed_settings": dict.fromkeys(REVIEW_FIELDS, "NOT_REVIEWED")}
    if not isinstance(value, dict) or set(value) != {"decision_ref", "decided_at", "reviewed_settings"}:
        raise ValueError("Invalid professor_decision fields")
    settings = value["reviewed_settings"]
    if not isinstance(settings, dict) or set(settings) != set(REVIEW_FIELDS) or any(
        item not in ("APPROVED", "CHANGES_REQUESTED", "NOT_REVIEWED") for item in settings.values()
    ):
        raise ValueError("Invalid professor_decision.reviewed_settings")
    return {
        "status": "RECORDED_ATTESTATION",
        "decision_ref_sha256": _hash_text(_nonempty(value["decision_ref"])),
        "decided_at": _date(value["decided_at"]),
        "reviewed_settings": settings,
    }


def _read_authorization(path, fingerprint, args, before):
    """Return a bounded attestation record and refusal reason, never raw private text."""
    pending = {"status": "PENDING_PROFESSOR_REVIEW",
               "reviewed_settings": dict.fromkeys(REVIEW_FIELDS, "NOT_REVIEWED")}
    empty = {"status": "NOT_PROVIDED", "allow_analysis": False, "allow_training": False,
             "professor_review": pending}
    if args.data_kind == "synthetic":
        return {**empty, "status": "SYNTHETIC_TEST_ONLY"}, None
    if path is None:
        return empty, "AUTHORIZATION_REQUIRED"
    if fingerprint["status"] != "READ":
        return {**empty, "status": "UNREADABLE"}, "AUTHORIZATION_UNREADABLE"
    try:
        raw = path.read_bytes()
        if sha256(raw).hexdigest() != fingerprint["sha256"]:
            return {**empty, "status": "CHANGED"}, "AUTHORIZATION_CHANGED"
        grant = _decode(raw)
        fields = {"schema_version", "source", "permission_ref", "authorized_at",
                  "prior_observation_at", "producer_commit", "ela_path", "seed_count",
                  "allow_analysis", "allow_training", "files", "professor_decision"}
        if not isinstance(grant, dict) or set(grant) != fields or grant["schema_version"] != AUTH_SCHEMA:
            raise ValueError("Invalid authorization fields or version")
        if type(grant["allow_analysis"]) is not bool or type(grant["allow_training"]) is not bool:
            raise ValueError("Authorization permissions must be booleans")
        if type(grant["seed_count"]) is not int:
            raise ValueError("Authorization seed_count must be an integer")
        record = {
            "status": "ATTESTED",
            "source_sha256": _hash_text(_nonempty(grant["source"])),
            "permission_ref_sha256": _hash_text(_nonempty(grant["permission_ref"])),
            "authorized_at": _date(grant["authorized_at"]),
            "prior_observation_at": _date(grant["prior_observation_at"]) if grant["prior_observation_at"] is not None else None,
            "allow_analysis": grant["allow_analysis"],
            "allow_training": grant["allow_training"],
            "professor_review": _professor_record(grant["professor_decision"]),
            "authorization_sha256": fingerprint["sha256"],
            "authenticity": "CALLER_ATTESTED_NOT_INDEPENDENTLY_AUTHENTICATED",
        }
        files = grant["files"]
        if not isinstance(files, dict) or set(files) != set(INPUT_ROLES) or not all(
            isinstance(value, str) and DIGEST_RE.fullmatch(value) for value in files.values()
        ):
            raise ValueError("Authorization must bind all five input SHA-256 digests")
        if (grant["producer_commit"] != args.expected_commit or grant["ela_path"] != args.ela_path
                or grant["seed_count"] != args.seed_count or
                files != {role: before[role]["sha256"] for role in INPUT_ROLES}):
            return {**record, "status": "SCOPE_MISMATCH"}, "AUTHORIZATION_SCOPE_MISMATCH"
        if not grant["allow_analysis"]:
            return record, "ANALYSIS_NOT_AUTHORIZED"
        return record, None
    except (OSError, ValueError, TypeError, RecursionError, UnicodeError):
        return {**empty, "status": "INVALID"}, "AUTHORIZATION_INVALID"


def _numpy_version():
    try:
        return version("numpy")
    except PackageNotFoundError:
        return None


def _plan(args, product, research, permission):
    return {
        "schema_version": "solverscout.p4.plan/1",
        "planned_at_utc": _now(), "data_kind": args.data_kind,
        "product_base_commit": P3_BASE, "protocol_commit": PROTOCOL_SHA,
        "product_commit": product["commit"], "product_dirty": product["dirty"],
        "analyzer_expected_commit": ANALYZER_SHA, "analyzer_commit": research["commit"],
        "analyzer_dirty": research["dirty"], "producer_commit": args.expected_commit,
        "settings": {
            "budgets": list(BUDGETS), "seed_count": args.seed_count, "fixed_seeds": list(SEEDS),
            "solver_order": list(SOLVERS), "families": list(FAMILIES), "dimensions": [5, 10, 20],
            "ela_path": args.ela_path, "profile_samples": 492, "wall_limit_seconds": 300,
            "policies": list(POLICIES), "reference_only": ["sbs", "vbs"],
            "exploratory_policies": list(EXPLORATORY), "features": list(FEATURES), "knn_k": 3,
            "seed_aggregation": "Equal arithmetic mean of ten recorded NR values.",
            "tie_break": "Exact ties in fixed solver order; retain tied methods.",
            "missing_numeric": "Affected budget not evaluable; healthy budget independent.",
            "failure_with_nr": "Keep NR; count as failure of attainment.",
            "gate1_minimum_exact": "1/10", "targets_exact": ["1/10", "1/100"],
            "gate2_min_pairs": 30, "gate2_ratio_minimum_exact": "3/10", "gate2_p_below_exact": "1/20",
            "wilcoxon": "Two-sided exact conditional signed-rank; drop zeros only from ranks.",
            "primary_effect": "ratio_of_sums", "secondary_effect": "mean_defined_ratios",
            "holm_planned_comparisons": 6, "bootstrap": {"seed": 1405, "replicates": 10000,
                                                        "strata": "family x dimension"},
            "historical_product_example": {"pilot_fe": 4500, "total_fe": 5502,
                                           "use": "cost illustration only; excluded from matrix comparison"},
        },
        "permission": permission,
        "environment": {"python": platform.python_version(), "platform": platform.platform(),
                        "numpy": _numpy_version(), "openblas_threads": 1},
        "command_template": (
            "python -B -E -s <frozen-R4>/scripts/eval_policies.py --with-policies "
            "--with-statistics --matrix <matrix> --metadata <metadata> --manifest <manifest> "
            "--references <references> --runner <saved-runner-source> --expected-commit <producer> "
            "--ela-path <path> --seed-count 10 --data-kind <kind> --output-dir <new>/analysis"
        ),
        "consumption": dict(ZERO_CONSUMPTION),
    }


def _validation_matches(validation, before):
    files = validation.get("files")
    return isinstance(files, dict) and set(files) == set(INPUT_ROLES) and all(
        isinstance(files[role], dict) and
        files[role].get("sha256") == before[role]["sha256"] and
        files[role].get("bytes") == before[role]["bytes"]
        for role in INPUT_ROLES
    )


def _r1_complete(validation):
    cov = (validation.get("sections") or {}).get("coverage", {})
    ela = (validation.get("sections") or {}).get("ela", {})
    return (
        validation.get("status") == "PASS" and validation.get("all_sections_validated") is True
        and validation.get("errors") == 0 and validation.get("mode") == "full"
        and validation.get("seed_count") == 10
        and validation.get("parsed_rows") == validation.get("expected_keys") == validation.get("unique_keys") == 2880
        and validation.get("missing_keys") == validation.get("unexpected_keys") == validation.get("duplicate_rows") == 0
        and cov.get("expected_groups") == cov.get("seen_groups") == 720
        and cov.get("expected_pilot_keys") == cov.get("seen_pilot_keys") == 20
        and ela.get("groups_checked") == 720
    )


def _run_analyzer(args, research_dir, paths, output):
    command = [
        sys.executable, "-B", "-E", "-s", "-X", f"pycache_prefix={output / 'pycache'}",
        str(research_dir / "scripts/eval_policies.py"),
        "--with-policies", "--with-statistics",
    ]
    for role, path in paths.items():
        command.extend((f"--{role}", str(path)))
    command.extend(("--expected-commit", args.expected_commit, "--ela-path", args.ela_path,
                    "--seed-count", str(args.seed_count), "--data-kind", args.data_kind,
                    "--output-dir", str(output / "analysis")))
    # Suppress inherited Python path/site overrides; keep numerical library threading reproducible.
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    env["OPENBLAS_NUM_THREADS"] = "1"
    result = subprocess.run(command, cwd=research_dir, env=env, capture_output=True, text=True)
    # The R4 output files hold the analysis diagnostics; don't duplicate free-form private input
    # or machine paths from arbitrary process output.
    _write_json(output / "analyzer-process.json", {
        "returncode": result.returncode,
        "stdout_sha256": _hash_text(result.stdout),
        "stderr_sha256": _hash_text(result.stderr),
        "stderr_present": bool(result.stderr),
        "diagnostic": ("NUMPY_UNAVAILABLE" if "NumPy is required" in result.stderr else
                       "ANALYZER_ERROR_SEE_ANALYSIS_EVIDENCE" if result.returncode == 2 else None),
    })
    return result.returncode


def _read_analysis(output):
    files = {"validation": "validation.json", "baseline": "summary.json",
             "policy": "policy_summary.json", "statistical": "statistics.json"}
    values = {}
    for key, filename in files.items():
        path = output / "analysis" / filename
        if path.is_file():
            values[key] = _load_json(path)
        else:
            values[key] = {}
    return values


def _coverage(baseline, policy, trust, reasons):
    for budget in BUDGETS:
        key = str(budget)
        base = baseline.get("budgets", {}).get(key, {}) if trust else {}
        replay = policy.get("budgets", {}).get(key, {}) if trust else {}
        groups = {item["policy"]: item for item in policy.get("groups", [])
                  if item["budget"] == budget and item["group_type"] == "budget"} if trust else {}
        for name in ("sbs", "vbs", *POLICIES, *EXPLORATORY):
            row = dict.fromkeys(COVERAGE_FIELDS)
            row.update(budget=budget, policy=name, eligible_for_deployment=False, time_to_target="N/A")
            if name in EXPLORATORY:
                row.update(status="NOT_RUN", reason=EXPLORATORY[name], cost_comparison="UNAVAILABLE")
                yield row
                continue
            if name in {"sbs", "vbs"}:
                row.update(status=base.get("status", "NOT_RUN"), reason=base.get("reason"),
                           evidence="analysis/summary.json" if base else None,
                           cost_comparison="ORACLE_REFERENCE_ONLY" if name == "vbs" else "STORED_RUNS_ONLY")
                saved = (base.get("selected_runs") or {}).get(name.upper()) or {}
            else:
                saved = groups.get(name) or {}
                row.update(status=saved.get("status", replay.get("status", "NOT_RUN")),
                           reason=saved.get("reason", replay.get("reason")),
                           evidence="analysis/policy_summary.json" if replay else None,
                           cost_comparison="ONLINE_POLICY_OVERHEAD_UNVERIFIED")
            if not row["reason"] and row["status"] == "NOT_RUN":
                row["reason"] = ";".join(reasons) or "NO_ADMITTED_INPUT"
            row.update(known_mean_charged_fe=saved.get("mean_charged_fe"),
                       known_mean_wall_seconds=saved.get("mean_wall_seconds"),
                       wall_time_count=saved.get("wall_time_count"),
                       known_status_counts=json.dumps(saved["status_counts"], separators=(",", ":"))
                       if saved.get("status_counts") is not None else None,
                       target_rates=json.dumps(saved["target_rates"], separators=(",", ":"))
                       if saved.get("target_rates") is not None else None)
            yield row


def _budget_view(analysis, budget, trust):
    key = str(budget)
    base = analysis["baseline"].get("budgets", {}).get(key, {}) if trust else {}
    policy = analysis["policy"].get("budgets", {}).get(key, {}) if trust else {}
    stats = analysis["statistical"].get("budgets", {}).get(key, {}) if trust else {}
    return {
        "gate1": base.get("gate1", UNKNOWN),
        "mean_gap_exact": base.get("mean_gap_exact"),
        "baseline_status": base.get("status", "NOT_RUN"),
        "baseline_reason": base.get("reason"),
        "policy_status": policy.get("status", "NOT_RUN"),
        "policy_reason": policy.get("reason"),
        "statistics_status": stats.get("status", "NOT_RUN"),
        "statistics_reason": stats.get("reason"),
        "gate2": UNKNOWN,
        "gate2_simulated_raw": stats.get("gate2_simulated_raw", UNKNOWN),
        "gate2_simulated_holm": stats.get("gate2_simulated_holm", UNKNOWN),
    }


def _scientific(plan, budget_views, reasons, analysis, trust):
    return {
        "schema_version": "solverscout.p4.scientific_decision/1",
        "data_kind": plan["data_kind"], "official_result": UNKNOWN, "research_result": UNKNOWN,
        "review_status": plan["permission"]["professor_review"]["status"],
        "professor_review": plan["permission"]["professor_review"],
        "budgets": budget_views,
        "reasons": list(reasons) + ["OFFICIAL_POLICY_DEPLOYABILITY_AND_TOTAL_COST_NOT_ESTABLISHED"],
        "analysis_evidence": {
            "statistics": "analysis/statistics.json" if trust and analysis["statistical"] else None,
            "pairs": "analysis/statistical_pairs.csv" if trust and analysis["statistical"].get("comparisons") else None,
        },
        "recommendation": "NO_AUTOMATIC_PRODUCT_ACTIVATION",
        "limitations": [
            "The synthetic label denotes software-test evidence, never measured algorithm performance.",
            "Observed provenance and permissions are caller-attested and require independent review.",
            "A negative Gate 1 remains a negative result for that budget; missing outcomes are not zero.",
            "Saved outcomes and FE/wall time do not prove equal total online policy cost. No official Gate 2 issued.",
            "Four families and overlapping LOFO training limit independent scientific generalization.",
        ],
    }


def _eligibility(plan, budget_views, trust, reasons):
    budgets = {}
    for key, view in budget_views.items():
        if not trust:
            reason = ";".join(reasons) or "INPUT_NOT_ADMITTED"
        elif plan["data_kind"] != "observed":
            reason = "SYNTHETIC_TEST_ONLY"
        elif not plan["permission"]["allow_training"]:
            reason = "TRAINING_NOT_AUTHORIZED"
        elif view["baseline_status"] != "EVALUATED" or view["gate1"] != "PASS":
            reason = "BUDGET_GATE1_NOT_PASSED"
        elif view["policy_status"] != "EVALUATED" or view["statistics_status"] != "EVALUATED":
            reason = "BUDGET_ANALYSIS_INCOMPLETE"
        else:
            reason = None
        budgets[key] = {"eligible": reason is None, "reason": reason, "deployment_eligible": False}
    allowed = any(value["eligible"] for value in budgets.values())
    return {
        "schema_version": "solverscout.p4.training_eligibility/1",
        "status": "ELIGIBLE_FOR_OFFLINE_TRAINING" if allowed else "BLOCKED",
        "training_allowed": allowed, "data_kind": plan["data_kind"],
        "producer_commit": plan["producer_commit"], "analyzer_commit": plan["analyzer_commit"],
        "product_commit": plan["product_commit"], "authorization_sha256": plan["permission"].get("authorization_sha256"),
        "domain": {"families": list(FAMILIES), "dimensions": [5, 10, 20],
                   "features": list(FEATURES), "budgets": list(BUDGETS)},
        "budgets": budgets, "official_gate2": UNKNOWN, "deployment_eligible": False,
        "training_index": "training_index.csv" if allowed else None,
        "limitations": [
            "Only authorized offline research training; no activation in product.",
            "Use records in each fold independently; never train with that fold's held-out family.",
            "Solver cards are research identities; require a separately verified product implementation/config mapping.",
        ],
    }


def _training_rows(matrix, fingerprint, profile_path, folds, eligible):
    raw = matrix.read_bytes()
    if sha256(raw).hexdigest() != fingerprint["sha256"] or len(raw) != fingerprint["bytes"]:
        raise ValueError("INPUT_CHANGED_BEFORE_HANDOFF")
    indexed = {}
    for line, data in enumerate(raw.splitlines(), 1):
        if not data.strip():
            continue
        row = _decode(data)
        key = (row["budget"], row["instance_id"], row["solver_id"], row["seed"])
        if key in indexed:
            raise ValueError("DUPLICATE_HANDOFF_RUN")
        indexed[key] = (line, row)
    eligible_budgets = {int(key) for key, item in eligible["budgets"].items() if item["eligible"]}
    selected_folds = [fold for fold in folds if fold["budget"] in eligible_budgets]
    if {(f["budget"], f["test_family"]) for f in selected_folds} != {
        (budget, family) for budget in eligible_budgets for family in FAMILIES
    } or len(selected_folds) != 4 * len(eligible_budgets):
        raise ValueError("INVALID_HANDOFF_FOLDS")
    rows = []
    for fold in selected_folds:
        train, test = fold["train_ids"], fold["test_ids"]
        if len(set(train)) != len(train) or len(set(test)) != len(test) or set(train) & set(test):
            raise ValueError("INVALID_HANDOFF_MEMBERSHIP")
        if len(train) != 27 or len(test) != 9 or set(fold["seeds"]) != set(SEEDS):
            raise ValueError("INVALID_HANDOFF_MEMBERSHIP")
        budget, family = fold["budget"], fold["test_family"]
        for instance in train:
            for solver in SOLVERS:
                for seed in SEEDS:
                    line, record = indexed[budget, instance, solver, seed]
                    if record["family"] == family:
                        raise ValueError("HELD_OUT_FAMILY_IN_TRAINING")
                    profile = record
                    for part in profile_path.split("."):
                        profile = profile[part]
                    card = record["solver_card"]
                    if card["algorithm_id"] != solver:
                        raise ValueError("INVALID_HANDOFF_CARD")
                    rows.append({
                        "fold_id": fold["fold_id"], "budget": budget, "test_family": family,
                        "instance_id": instance, "seed": seed, "solver_id": solver,
                        "algorithm_id": card["algorithm_id"], "config_id": card["config_id"],
                        "run_key": record["run_key"], "matrix_sha256": fingerprint["sha256"],
                        "source_line": line, "profile_sha256": sha256(_canonical(profile)).hexdigest(),
                    })
    return rows


def _hash_outputs(output):
    files = sorted(path for path in output.rglob("*") if path.is_file())
    _write_json(output / "output_hashes.json", {
        path.relative_to(output).as_posix(): _fingerprint(path) for path in files
    })


def _new_output(args, research, paths):
    destination = args.output_dir
    output = destination.resolve()
    # Protect the analyzer checkout, input paths, and previously generated evidence.
    if destination.exists() or destination.is_symlink() or output == research or research in output.parents:
        raise ValueError("Use a new output directory outside the research checkout.")
    if any(path is not None and (path == output or output in path.parents) for path in paths.values()):
        raise ValueError("Output directory overlaps an input.")
    output.mkdir(parents=True, exist_ok=False)
    return output


def _parser():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--research-dir", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--data-kind", choices=("synthetic", "observed"), required=True)
    for role in INPUT_ROLES:
        parser.add_argument(f"--{role}", type=Path)
    parser.add_argument("--expected-commit")
    parser.add_argument("--ela-path")
    parser.add_argument("--seed-count", type=int, default=10)
    parser.add_argument("--authorization", type=Path)
    return parser


def main(argv=None):
    args = _parser().parse_args(argv)
    research_dir = args.research_dir.resolve()
    paths = {role: getattr(args, role).resolve() if getattr(args, role) is not None else None
             for role in INPUT_ROLES}
    authorization_path = args.authorization.resolve() if args.authorization is not None else None
    all_paths = {**paths, "authorization": authorization_path}
    try:
        output = _new_output(args, research_dir, all_paths)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Cannot create fresh output directory: {exc}", file=sys.stderr)
        return 2

    product = _checkout(PRODUCT_ROOT)
    research = _checkout(research_dir)
    before = _fingerprints(paths)
    authorization_before = _fingerprint(authorization_path)
    permission, permission_error = _read_authorization(authorization_path, authorization_before, args, before)
    plan = _plan(args, product, research, permission)
    _write_json(output / "plan.json", plan)
    intake = {"schema_version": "solverscout.p4.intake/1", "data_kind": args.data_kind,
              "permission": permission, "before": before, "after": None,
              "authorization_before": authorization_before, "authorization_after": None,
              "unchanged": None, "analyzer_hashes_match": None}
    _write_json(output / "intake.json", intake)

    reasons = []
    if research != {"commit": ANALYZER_SHA, "dirty": False}:
        reasons.append("FROZEN_RESEARCH_CHECKOUT_REQUIRED")
    if product["commit"] is None:
        reasons.append("PRODUCT_COMMIT_UNAVAILABLE")
    missing = [role for role in INPUT_ROLES if before[role]["status"] != "READ"]
    if missing:
        reasons.append("MISSING_OR_UNREADABLE_INPUTS:" + ",".join(missing))
    if args.seed_count != 10:
        reasons.append("INCOMPATIBLE_SEED_COUNT")
    if not isinstance(args.expected_commit, str) or not SHA_RE.fullmatch(args.expected_commit):
        reasons.append("EXPECTED_PRODUCER_COMMIT_REQUIRED")
    if not args.ela_path or any(not part.strip() for part in args.ela_path.split(".")):
        reasons.append("EXPLICIT_ELA_PATH_REQUIRED")
    if permission_error:
        reasons.append(permission_error)
    rc = None
    status, data_validation, trust = "BLOCKED", "NOT_RUN", False
    analysis = {key: {} for key in ("validation", "baseline", "policy", "statistical")}
    if not reasons:
        try:
            rc = _run_analyzer(args, research_dir, paths, output)
            analysis = _read_analysis(output)
        except (OSError, ValueError, RecursionError, subprocess.SubprocessError):
            reasons.append("ANALYZER_EXECUTION_OR_EVIDENCE_ERROR")
    after = _fingerprints(paths)
    authorization_after = _fingerprint(authorization_path)
    research_after = _checkout(research_dir)
    intact = before == after and authorization_before == authorization_after
    intake.update(after=after, authorization_after=authorization_after, unchanged=intact,
                  analyzer_checkout_before=research, analyzer_checkout_after=research_after,
                  analyzer_hashes_match=_validation_matches(analysis["validation"], before)
                  if analysis["validation"] else None)
    if not intact:
        reasons.append("INPUT_CHANGED")
    if research_after != research:
        reasons.append("ANALYZER_CHECKOUT_CHANGED")
    if rc is not None and analysis["validation"]:
        validation = analysis["validation"]
        data_validation = validation.get("status", "FAIL")
        if intake["analyzer_hashes_match"] is not True:
            reasons.append("VALIDATION_INPUT_HASH_MISMATCH")
        elif data_validation != "PASS":
            reasons.append("R1_VALIDATION_FAILED")
        elif not _r1_complete(validation):
            reasons.append("R1_FULL_COVERAGE_REQUIRED")
        else:
            for key in ("baseline", "policy", "statistical"):
                result = analysis[key]
                if result and (
                    result.get("analyzer_commit") != ANALYZER_SHA
                    or result.get("producer_commit") != args.expected_commit
                    or result.get("data_kind") != args.data_kind
                    or result.get("files") != validation["files"]
                ):
                    reasons.append("ANALYSIS_PROVENANCE_MISMATCH:" + key)
        if not reasons:
            trust = True
            if rc == 0 and analysis["statistical"].get("status") in {"COMPLETE", "SKIPPED_GATE1"}:
                status = "COMPLETE"
            elif rc == 1:
                status = "PARTIAL"
                reasons.append("INCOMPLETE_NUMERIC_ANALYSIS")
            else:
                status = "BLOCKED"
                reasons.append("ANALYZER_ENVIRONMENT_OR_OUTPUT_ERROR")
        else:
            status = "REJECTED"
    elif rc is not None and not analysis["validation"]:
        reasons.append("ANALYZER_VALIDATION_OUTPUT_MISSING")
    if not intact or research_after != research:
        trust = False
        status = "REJECTED" if rc is not None else "BLOCKED"
    views = {str(budget): _budget_view(analysis, budget, trust) for budget in BUDGETS}
    eligibility = _eligibility(plan, views, trust, reasons)
    handoff = output / "handoff"
    handoff.mkdir()
    if eligibility["training_allowed"]:
        training_path = handoff / "training_index.csv"
        try:
            folds = _load_json(output / "analysis/policy_folds.json")["folds"]
            rows = _training_rows(paths["matrix"], before["matrix"], args.ela_path, folds, eligibility)
            _write_csv(training_path, TRAINING_FIELDS, rows)
        except (OSError, KeyError, TypeError, ValueError, RecursionError):
            status, trust = "REJECTED", False
            reasons.append("TRAINING_HANDOFF_EVIDENCE_INVALID")
        # A second fingerprint check covers the additional reads for the index.
        after = _fingerprints(paths)
        authorization_after = _fingerprint(authorization_path)
        research_after = _checkout(research_dir)
        intact = before == after and authorization_before == authorization_after
        intake.update(after=after, authorization_after=authorization_after, unchanged=intact,
                      analyzer_checkout_after=research_after)
        if not intact or research_after != research:
            status, trust = "REJECTED", False
            if not intact:
                reasons.append("INPUT_CHANGED_BEFORE_HANDOFF")
            if research_after != research:
                reasons.append("ANALYZER_CHECKOUT_CHANGED_BEFORE_HANDOFF")
        if not trust:
            training_path.unlink(missing_ok=True)
            views = {str(budget): _budget_view(analysis, budget, trust) for budget in BUDGETS}
            eligibility = _eligibility(plan, views, trust, reasons)
    _replace_json(output / "intake.json", intake)
    _write_json(handoff / "eligibility.json", eligibility)
    _write_csv(output / "coverage.csv", COVERAGE_FIELDS, _coverage(analysis["baseline"], analysis["policy"], trust, reasons))
    _write_json(output / "scientific_decision.json", _scientific(plan, views, reasons, analysis, trust))

    if args.data_kind == "synthetic":
        real_acceptance, real_computations = "NOT_RUN", "NOT_RUN"
    elif status == "COMPLETE":
        real_acceptance, real_computations = "PASS", "COMPLETE"
    elif status == "REJECTED":
        real_acceptance = "FAIL"
        real_computations = UNKNOWN if any(analysis[key] for key in ("baseline", "policy", "statistical")) else "NOT_RUN"
    elif status == "PARTIAL":
        real_acceptance, real_computations = "BLOCKED", "PARTIAL"
    else:
        real_acceptance = "BLOCKED"
        real_computations = "NOT_RUN" if rc is None else UNKNOWN
    run_status = {
        "schema_version": "solverscout.p4.run_status/1",
        "status": status, "data_kind": args.data_kind, "data_validation": data_validation,
        "real_acceptance": real_acceptance, "real_computations": real_computations,
        "research_result": UNKNOWN, "analysis_status": analysis["statistical"].get("status", "NOT_RUN"),
        "analyzer_invoked": rc is not None, "analyzer_returncode": rc,
        "input_binding_verified": trust, "analysis_outputs": "analysis/" if rc is not None else None,
        "reasons": reasons, "budgets": views, "consumption": dict(ZERO_CONSUMPTION),
        "plan_sha256": _fingerprint(output / "plan.json")["sha256"],
    }
    _write_json(output / "run_status.json", run_status)
    _hash_outputs(output)
    print(status)
    return 0 if status == "COMPLETE" else 1 if status in {"PARTIAL", "REJECTED"} else 2


if __name__ == "__main__":
    raise SystemExit(main())
