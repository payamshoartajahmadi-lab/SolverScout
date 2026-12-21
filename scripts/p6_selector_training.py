"""Reconstruct P6 training evidence from one authorized, immutable P4 bundle.

This offline intake only reads records and calls the frozen R1 validator.
It never invokes a solver, evaluator, model or matrix producer. Its output is
research evidence, not the separate product-model installation contract.
"""

from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from datetime import datetime, timezone
from fractions import Fraction
from hashlib import sha256
import csv
import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

if __package__:
    from . import p4_selection_evaluation as p4
else:
    import p4_selection_evaluation as p4


P4_APPROVED = {"175c30e0c89e79a99e9958c95e5335e4ae08a003", "54725635c8d010e2582a093f1796284224ad2d27"}
POLICY_VERSION = "selector_observe.v1"
DATASET_SCHEMA = "solverscout.p6.training_folds/1"
MANIFEST_SCHEMA = "solverscout.p6.training_manifest/1"
SCOPE_SCHEMA = "solverscout.p6.reviewed_scope/1"
LEDGER_SCHEMA = "solverscout.p6.predecision_ledger/1"
INPUT_NAMES = {"matrix": "performance_matrix.jsonl", "metadata": "performance_matrix.meta.json",
               "manifest": "benchmark_research.json", "references": "references.json", "runner": "run_performance_matrix.py"}
BASE_EVIDENCE = ("plan.json", "intake.json", "run_status.json", "handoff/eligibility.json", "scientific_decision.json")
ANALYSIS_EVIDENCE = ("analysis/validation.json", "analysis/policy_folds.json", "analysis/predictions.csv")
EXCLUSION_FIELDS = ("scope", "fold_id", "budget", "run_key", "reason", "detail")
COVERAGE_FIELDS = ("budget", "data_kind", "status", "source_rows", "matched_seed_groups", "folds",
                   "heldout_decisions", "exact_r3_matches", "mismatches", "mapped_product_pairs", "product_comparable")
COMPARISON_FIELDS = ("decision_key", "fold_id", "instance_id", "budget", "seed", "status", "expected_solver_id",
                     "actual_solver_id", "expected_evidence", "actual_evidence", "match")


class IntakeError(ValueError):
    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def require(condition, code, detail):
    if not condition:
        raise IntakeError(code, detail)


def canonical_hash(value):
    return sha256(p4._canonical(value)).hexdigest()


def timestamp(text):
    return datetime.fromisoformat(p4._date(text)).astimezone(timezone.utc)


def exclusion(rows, reason, detail, *, scope="bundle", fold_id="", budget="", run_key=""):
    rows.append(dict(scope=scope, fold_id=fold_id, budget=budget, run_key=run_key, reason=reason, detail=detail))


def verified_evidence(root, names, expected_hashes):
    result = {}
    for name in names:
        fingerprint = p4._fingerprint(root / name)
        require(fingerprint["status"] == "READ" and fingerprint == expected_hashes.get(name),
                "P4_EVIDENCE_HASH_MISMATCH", name)
        result[name] = fingerprint
    return result


def load_p4(root, data_kind, cutoff, exclusions):
    hashes = p4._load_json(root / "output_hashes.json")
    bound = verified_evidence(root, BASE_EVIDENCE, hashes)
    plan = p4._load_json(root / "plan.json")
    intake = p4._load_json(root / "intake.json")
    result = p4._load_json(root / "run_status.json")
    eligible = p4._load_json(root / "handoff/eligibility.json")
    science = p4._load_json(root / "scientific_decision.json")
    expected_kind = "synthetic" if data_kind == "synthetic_contract" else "observed"
    require(all(record.get("data_kind") == expected_kind for record in (plan, intake, result, eligible, science)),
            "DATA_KIND_MISMATCH", "P4 label differs from requested intake mode")
    require((plan.get("schema_version"), eligible.get("schema_version"), result.get("schema_version")) ==
            ("solverscout.p4.plan/1", "solverscout.p4.training_eligibility/1", "solverscout.p4.run_status/1") and
            plan.get("product_commit") in P4_APPROVED and plan.get("product_dirty") is False and
            plan.get("product_commit") == eligible.get("product_commit") and
            plan.get("analyzer_commit") == eligible.get("analyzer_commit") == p4.ANALYZER_SHA and
            plan.get("analyzer_dirty") is False and plan.get("producer_commit") == eligible.get("producer_commit") and
            result.get("plan_sha256") == bound["plan.json"]["sha256"],
            "P4_PROVENANCE_MISMATCH", "P4 approved version or plan binding differs")
    require(timestamp(plan["planned_at_utc"]) <= cutoff, "AFTER_DATA_CUTOFF", "P4 snapshot is newer than cutoff")
    domain = eligible.get("domain", {})
    require(domain == {"families": list(p4.FAMILIES), "dimensions": [5, 10, 20], "features": list(p4.FEATURES),
                       "budgets": list(p4.BUDGETS)}, "P4_DOMAIN_MISMATCH", "P4 study domain differs")
    if data_kind == "observed" and (eligible.get("status") != "ELIGIBLE_FOR_OFFLINE_TRAINING" or
                                    eligible.get("training_allowed") is not True):
        for budget, item in eligible["budgets"].items():
            exclusion(exclusions, "P4_TRAINING_BLOCKED", item.get("reason") or "Training not permitted", budget=budget)
        if not eligible.get("authorization_sha256"):
            exclusion(exclusions, "AUTHORIZATION_REQUIRED", "P4 handoff has no bound training authorization")
        if eligible.get("training_index") is None:
            exclusion(exclusions, "TRAINING_INDEX_REQUIRED", "P4 handoff did not issue an index")
        return {"plan": plan, "intake": intake, "result": result, "eligible": eligible, "science": science,
                "hashes": hashes, "bound": bound, "blocked": True}
    if data_kind == "synthetic_contract":
        require(eligible.get("training_allowed") is False and eligible.get("status") == "BLOCKED" and
                eligible.get("training_index") is None and plan.get("permission", {}).get("status") == "SYNTHETIC_TEST_ONLY",
                "SYNTHETIC_SCOPE_MISMATCH", "Only P4 synthetic software-test evidence is allowed in contract mode")
    else:
        require(eligible.get("training_index") == "training_index.csv", "TRAINING_INDEX_REQUIRED", "No P4 index")
        bound.update(verified_evidence(root, ("handoff/training_index.csv",), hashes))
    bound.update(verified_evidence(root, ANALYSIS_EVIDENCE, hashes))
    require(result.get("input_binding_verified") is True and result.get("data_validation") == "PASS" and
            result.get("status") in ("COMPLETE", "PARTIAL") and intake.get("unchanged") is True and
            intake.get("analyzer_hashes_match") is True and intake.get("before") == intake.get("after"),
            "P4_INPUT_NOT_VALIDATED", "P4 did not admit an intact data bundle")
    accepted = {int(key) for key, entry in result["budgets"].items()
                if entry.get("gate1") == "PASS" and entry.get("baseline_status") == "EVALUATED" and
                entry.get("policy_status") == "EVALUATED" and entry.get("statistics_status") == "EVALUATED"}
    if data_kind == "observed":
        allowed = {int(key) for key, entry in eligible["budgets"].items() if entry.get("eligible") is True}
        require(bool(allowed) and allowed <= accepted, "P4_BUDGET_NOT_ELIGIBLE", "P4 budget permissions disagree")
        accepted = allowed
    for budget in set(p4.BUDGETS) - accepted:
        exclusion(exclusions, "P4_BUDGET_NOT_ELIGIBLE", "P4 does not authorize comparison at this budget", budget=budget)
    require(bool(accepted), "NO_ELIGIBLE_BUDGET", "No budget has complete authorized P4 analysis")
    return {"plan": plan, "intake": intake, "result": result, "eligible": eligible, "science": science,
            "hashes": hashes, "bound": bound, "budgets": accepted, "blocked": False}


def source_paths(args):
    return {role: (getattr(args, role) or (args.input_dir / filename if args.input_dir else None))
            for role, filename in INPUT_NAMES.items()}


def authorize_observed(args, context, input_fingerprints, cutoff):
    authorization = p4._fingerprint(args.authorization)
    require(authorization["status"] == "READ" and authorization["sha256"] == context["eligible"]["authorization_sha256"] and
            authorization == context["intake"].get("authorization_before") == context["intake"].get("authorization_after"),
            "AUTHORIZATION_REQUIRED", "Training permission is absent or not bound to P4")
    # Reuse the P4 permission contract and bind it to all actual inputs.
    args.expected_commit = context["plan"]["producer_commit"]
    args.ela_path = context["plan"]["settings"]["ela_path"]
    args.seed_count = context["plan"]["settings"]["seed_count"]
    permission, error = p4._read_authorization(args.authorization, authorization, args, input_fingerprints)
    require(not error and permission.get("allow_training") is True and permission == context["plan"].get("permission")
            and permission == context["intake"].get("permission"),
            error or "TRAINING_NOT_AUTHORIZED", "P4 permission does not allow this training snapshot")
    require(timestamp(permission["authorized_at"]) <= cutoff, "AFTER_DATA_CUTOFF", "Authorization newer than cutoff")
    return authorization


def validate_source(args, output, context, paths, before):
    plan = context["plan"]
    prior = p4._load_json(args.p4_dir / "analysis/validation.json")
    require(p4._r1_complete(prior) and p4._validation_matches(prior, before),
            "P4_VALIDATION_BINDING_MISMATCH", "R1 validation does not match these exact input bytes")
    command = [sys.executable, "-B", "-E", "-s", str(args.research_dir / "scripts/validate_performance_matrix.py")]
    for role, path in paths.items():
        command.extend((f"--{role}", str(path.resolve())))
    command.extend(("--mode", "full", "--seed-count", "10", "--expected-commit", plan["producer_commit"],
                    "--ela-path", plan["settings"]["ela_path"], "--out-dir", str(output / "r1_recheck")))
    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTHON")}
    env["OPENBLAS_NUM_THREADS"] = "1"
    result = subprocess.run(command, cwd=args.research_dir, env=env, capture_output=True, text=True, timeout=60)
    require(result.returncode == 0, "R1_RECHECK_FAILED", "Frozen R1 did not accept source inputs")
    recheck = p4._load_json(output / "r1_recheck/validation.json")
    require(p4._r1_complete(recheck) and p4._validation_matches(recheck, before),
            "R1_RECHECK_BINDING_MISMATCH", "Rechecked R1 report differs from the source binding")


def indexed_rows(path, profile_path):
    """Use source mathematical identities; names and file locations are never keys for equivalence."""
    indexed, by_instance, by_hash, seen_jobs = {}, {}, {}, set()
    for line, raw in enumerate(path.read_bytes().splitlines(), 1):
        if not raw.strip():
            continue
        row = p4._decode(raw)
        key = (row["instance_id"], row["budget"], row["seed"], row["solver_id"])
        identity = (row["problem_math_hash"], row["family"], row["dimensions"])
        require(by_instance.setdefault(row["instance_id"], identity) == identity,
                "INCONSISTENT_PROBLEM_IDENTITY", row["run_key"])
        require(by_hash.setdefault(identity[0], row["instance_id"]) == row["instance_id"],
                "EQUIVALENT_PROBLEM_COLLISION", "Equivalent problem hashes cannot define two independent samples")
        require(key not in indexed and row["job_id"] not in seen_jobs, "DUPLICATE_SOURCE_RUN", row["run_key"])
        seen_jobs.add(row["job_id"])
        profile = row
        for part in profile_path.split("."):
            profile = profile[part]
        require(profile["schema_version"] == "ela.v1" and profile["sample_count"] == 492 and
                profile["valid"] is True and profile["dimension"] == row["dimensions"],
                "INVALID_PROFILE", row["run_key"])
        indexed[key] = {"row": row, "line": line, "profile_sha256": canonical_hash(profile),
                        "features": {name: profile[name] for name in p4.FEATURES}}
    return indexed, by_instance


def canonical_training_index(matrix, fingerprint, folds, budgets, profile_path):
    # Reconstruction uses P4's approved handoff index, never invented labels.
    return p4._training_rows(matrix, fingerprint, profile_path, folds,
                             {"budgets": {str(budget): {"eligible": budget in budgets} for budget in p4.BUDGETS}})


def read_index(path):
    with path.open(encoding="utf-8", newline="") as handle:
        reader = csv.DictReader(handle, strict=True)
        require(tuple(reader.fieldnames or ()) == p4.TRAINING_FIELDS, "TRAINING_INDEX_SCHEMA_INVALID", "P4 index fields differ")
        rows = list(reader)
    for row in rows:
        require(set(row) == set(p4.TRAINING_FIELDS) and all(value is not None for value in row.values()),
                "TRAINING_INDEX_SCHEMA_INVALID", "Missing or unexpected index cells")
        for key in ("budget", "seed", "source_line"):
            require(row[key].isascii() and row[key].isdecimal(), "TRAINING_INDEX_SCHEMA_INVALID", key)
            row[key] = int(row[key])
    return rows


def validate_training_index(rows, expected, exclusions):
    """An exact duplicate can be ignored; an altered or missing source binding cannot."""
    wanted = {(row["fold_id"], row["run_key"]): row for row in expected}
    accepted = {}
    for row in rows:
        key = (row["fold_id"], row["run_key"])
        require(key in wanted and row == wanted[key], "TRAINING_INDEX_BINDING_MISMATCH", row["run_key"])
        if key in accepted:
            exclusion(exclusions, "DUPLICATE_SOURCE_REFERENCE", "Identical source already counted in this fold",
                      scope="index", fold_id=key[0], budget=row["budget"], run_key=key[1])
        else:
            accepted[key] = row
    require(accepted.keys() == wanted.keys(), "TRAINING_INDEX_INCOMPLETE", "One or more expected source rows are absent")
    return [accepted[key] for key in wanted]


def check_fold(fold, by_instance):
    train, test = fold["train_ids"], fold["test_ids"]
    require(set(train) | set(test) == set(by_instance) and len(train) == len(set(train)) == 27 and
            len(test) == len(set(test)) == 9 and not set(train) & set(test) and
            set(fold["seeds"]) == set(p4.SEEDS), "INVALID_LOFO_MEMBERSHIP", fold["fold_id"])
    require({by_instance[instance][1] for instance in test} == {fold["test_family"]} and
            fold["test_family"] not in {by_instance[instance][1] for instance in train} and
            not {by_instance[instance][0] for instance in train} & {by_instance[instance][0] for instance in test},
            "TRAIN_TEST_LEAKAGE", fold["fold_id"])


def source_group(indexed, instance, budget, seed, solvers=p4.SOLVERS):
    group = [indexed.get((instance, budget, seed, solver)) for solver in solvers]
    require(all(item is not None for item in group), "UNMATCHED_METHOD_GROUP", f"{instance}|{budget}|{seed}")
    profiles = {item["profile_sha256"] for item in group}
    require(len(profiles) == 1, "INCONSISTENT_GROUP_PROFILE", f"{instance}|{budget}|{seed}")
    for item in group:
        row = item["row"]
        regret = row.get("normalized_regret")
        require(type(regret) in (int, float) and row.get("budget_accounting_valid") is True and
                row.get("objective_evaluation_budget") == budget and row.get("objective_evaluations_charged_total") <= budget,
                "INCOMPLETE_COMPARABLE_OUTCOME", row["run_key"])
    return group


def fold_training(fold, indexed):
    """Training-only medians and exact means. Held-out scores are never read here."""
    budget = fold["budget"]
    profiles, means, references = {}, {}, {}
    for instance in fold["train_ids"]:
        groups = [source_group(indexed, instance, budget, seed) for seed in p4.SEEDS]
        profiles[instance] = [group[0]["features"] for group in groups]
        means[instance] = {solver: str(sum((Fraction(str(group[index]["row"]["normalized_regret"])) for group in groups),
                                            Fraction()) / len(groups)) for index, solver in enumerate(p4.SOLVERS)}
        references[instance] = [{"run_key": item["row"]["run_key"], "source_line": item["line"],
                                 "profile_sha256": item["profile_sha256"]} for group in groups for item in group]
    return profiles, means, references


def reviewed_mapping(mapping, eligibility, source_cards):
    """Reuse the product loader's exact mapping contract and independently bind actual source cards."""
    from p_mc_optimizer.selector.artifacts import _validate_mapping
    from p_mc_optimizer.selector.product import SelectorError

    for row in mapping.get("rows", []):
        card = row.get("research_card", {})
        option = row.get("product_option", {})
        source = source_cards.get(card.get("algorithm_id"))
        require(source is not None and canonical_hash(source) == row.get("research_card_sha256") and
                p4._canonical(source) == p4._canonical(card), "RESEARCH_CARD_MISMATCH", str(card.get("algorithm_id")))
        require(p4._canonical(card.get("configuration_snapshot")) == p4._canonical(option.get("parameters")),
                "EFFECTIVE_CONFIGURATION_MISMATCH", card["algorithm_id"])
    try:
        return _validate_mapping(mapping, eligibility)
    except SelectorError as exc:
        raise IntakeError(exc.code, "Reviewed exact mapping rejected by the product loader") from exc


def read_scope_ledgers(path, mapping_hash, matrix_hash, admitted, indexed, cutoff):
    """Require separately authorized, reviewed, complete predecision cost ledgers.

    R1 rows contain total charged FE and final wall time, not the timestamp and
    remaining budget at selection. A reviewed mapping alone cannot fill that gap.
    A scope intake manifest binds each actual ledger file by SHA-256 and explicitly
    attests permission and review. It is not inferred from filenames or outcomes.
    """
    from p_mc_optimizer.selector.product import valid_scope

    evidence = p4._load_json(path)
    require(evidence.get("schema_version") == SCOPE_SCHEMA and evidence.get("data_kind") == "observed" and
            evidence.get("matrix_sha256") == matrix_hash and evidence.get("mapping_sha256") == mapping_hash and
            all(isinstance(evidence.get(key), str) and evidence[key].strip() for key in ("permission_ref", "review_ref")),
            "SCOPE_EVIDENCE_NOT_AUTHORIZED", "Explicit matching permission and review required")
    require(all(timestamp(evidence[key]) <= cutoff for key in ("authorized_at", "reviewed_at")),
            "AFTER_DATA_CUTOFF", "Scope permission/review newer than cutoff")
    fold_id = evidence["training_fold_id"]
    by_ref = {row["run_key"]: row for row in admitted if row["fold_id"] == fold_id}
    require(bool(by_ref), "SCOPE_FOLD_NOT_AUTHORIZED", "One explicit P4 training fold is required")
    ledgers, hashes = {}, {}
    for item in evidence["ledgers"]:
        ref = item["run_key"]
        require(ref in by_ref and ref not in ledgers, "SCOPE_SOURCE_NOT_ADMITTED", str(ref))
        reference = Path(item["file"])
        ledger_path = path.parent / reference
        require(not reference.is_absolute() and ".." not in reference.parts and not ledger_path.is_symlink() and
                path.parent.resolve() in ledger_path.resolve().parents,
                "SCOPE_LEDGER_PATH_INVALID", str(ref))
        fingerprint = p4._fingerprint(ledger_path)
        require(fingerprint["status"] == "READ" and fingerprint["sha256"] == item["sha256"], "SCOPE_LEDGER_HASH_MISMATCH", ref)
        ledger = p4._load_json(ledger_path)
        source_index = by_ref[ref]
        source = indexed[(source_index["instance_id"], source_index["budget"], source_index["seed"], source_index["solver_id"])]["row"]
        scope = ledger.get("scope")
        require(ledger.get("schema_version") == LEDGER_SCHEMA and ledger.get("run_key") == ref and
                ledger.get("job_id") == source["job_id"] and ledger.get("problem_math_hash") == source["problem_math_hash"] and
                ledger.get("profile_sha256") == source_index["profile_sha256"] and
                timestamp(ledger["observed_at_utc"]) <= cutoff and valid_scope(scope), "SCOPE_LEDGER_BINDING_MISMATCH", ref)
        require(scope["dimension"] == source["dimensions"] and scope["total_fe"] == source["budget"] and
                ledger.get("complete_accounting") is True and ledger.get("preflight_fe") == 8 and
                ledger.get("profile_sample_fe") == 492 and ledger.get("charged_fe_at_decision") == scope["profile_fe"] == 500,
                "SCOPE_COST_UNVERIFIED", ref)
        elapsed, reserved = ledger.get("elapsed_seconds_at_decision"), ledger.get("reserved_verification_seconds")
        require(type(elapsed) in (float, int) and elapsed >= 0 and type(reserved) in (float, int) and reserved >= 0 and
                sum(Fraction(str(value)) for value in (elapsed, reserved, scope["remaining_seconds"])) == Fraction(str(scope["total_seconds"])),
                "SCOPE_TIME_UNVERIFIED", ref)
        require(fingerprint == p4._fingerprint(ledger_path), "SCOPE_LEDGER_CHANGED", ref)
        ledgers[ref], hashes[ref] = scope, fingerprint
    return fold_id, ledgers, hashes


def prepare_observation_candidate(output, args, context, indexed, admitted, mapping, mapping_index, scope_ledgers, exclusions):
    """Build a private, observe-only candidate in the product loader's closed schema.

    Only one P4 training fold is admitted, and each option must share the exact
    reviewed scope across all ten seeds. This function never installs a pointer.
    """
    from p_mc_optimizer.selector.artifacts import MODEL_FILES, _authorized, _training_index, _validate_training, load_model
    from p_mc_optimizer.selector.product import POLICY_SHA256, POLICY_VERSION as PRODUCT_POLICY

    fold_id, ledgers, _ = scope_ledgers
    keys = [row for row in admitted if row["fold_id"] == fold_id]
    by_cell = defaultdict(list)
    for entry in keys:
        scope = ledgers.get(entry["run_key"])
        if scope is None:
            exclusion(exclusions, "PREDECISION_SCOPE_MISSING", "Actual selection-time cost/timestamp ledger absent",
                      scope="product", fold_id=fold_id, budget=entry["budget"], run_key=entry["run_key"])
            continue
        by_cell[entry["instance_id"], canonical_hash(scope), entry["solver_id"]].append(entry)
    groups = {}
    for (instance, scope_hash, solver), entries in by_cell.items():
        scope = ledgers[entries[0]["run_key"]]
        if {entry["seed"] for entry in entries} != set(p4.SEEDS):
            exclusion(exclusions, "UNMATCHED_PREDECISION_SCOPE", "Ten equally scoped seed runs required", scope="product",
                      fold_id=fold_id, budget=scope["total_fe"], run_key=f"{instance}|{solver}")
            continue
        bindings = [row for (identity_scope, _), row in mapping_index.items()
                    if identity_scope == scope_hash and row["research_card"]["algorithm_id"] == solver]
        require(len(bindings) <= 1, "AMBIGUOUS_PRODUCT_MAPPING", solver)
        if not bindings:
            exclusion(exclusions, "NO_REVIEWED_PRODUCT_MAPPING", "No exact mapped scope for this method", scope="product",
                      fold_id=fold_id, budget=scope["total_fe"], run_key=f"{instance}|{solver}")
            continue
        sources = [indexed[(instance, entry["budget"], entry["seed"], solver)] for entry in sorted(entries, key=lambda row: row["seed"])]
        profiles = [{"seed": source["row"]["seed"], "features": source["features"], "profile_sha256": source["profile_sha256"]} for source in sources]
        group = groups.setdefault((instance, scope_hash), {"instance_id": instance, "problem_math_hash": sources[0]["row"]["problem_math_hash"],
                                                           "scope": scope, "profiles": profiles, "options": []})
        require(group["profiles"] == profiles, "INCONSISTENT_GROUP_PROFILE", instance)
        group["options"].append({"product_option": bindings[0]["product_option"], "research_solver_id": solver,
                                 "research_config_id": bindings[0]["research_card"]["config_id"],
                                 "outcomes": [{"seed": source["row"]["seed"], "normalized_regret": (str(Fraction(str(source["row"]["normalized_regret"])))
                                                                                                      if source["row"]["normalized_regret"] is not None else None),
                                               "run_status": source["row"]["run_status"], "normalization_error": source["row"]["normalization_error"],
                                               "source_ref": source["row"]["run_key"]} for source in sources]})
    usable = [group for group in groups.values() if len(group["options"]) >= 2]
    # At least one exact scope has three independent groups and two common mapped options.
    pair_support = Counter()
    for group in usable:
        scope_hash = canonical_hash(group["scope"])
        options = sorted(canonical_hash(item["product_option"]) for item in group["options"])
        for index, left in enumerate(options):
            for right in options[index+1:]:
                pair_support[(scope_hash, left, right)] += 1
    require(any(value >= 3 for value in pair_support.values()), "INSUFFICIENT_COMPARABLE_PRODUCT_GROUPS", "Need 3 independent groups with two common exact options")
    training = {"schema_version": "selector_training.v1", "data_kind": "observed", "rows": usable}
    authorization_bytes = args.authorization.read_bytes()
    eligibility_bytes = (args.p4_dir / "handoff/eligibility.json").read_bytes()
    from io import StringIO

    stream = StringIO(newline="")
    writer = csv.DictWriter(stream, p4.TRAINING_FIELDS)
    writer.writeheader()
    writer.writerows(keys)
    index_bytes = stream.getvalue().encode()
    matrix_hash = _authorized(context["eligible"], p4._decode(authorization_bytes), sha256(authorization_bytes).hexdigest())
    index = _training_index(index_bytes, matrix_hash, context["eligible"])
    _validate_training(training, mapping_index, index, context["eligible"])
    version_id = "p6-" + canonical_hash([training, mapping])[:24]
    contents = {"training.json": p4._canonical(training), "mapping.json": p4._canonical(mapping),
                "eligibility.json": eligibility_bytes, "authorization.json": authorization_bytes, "training_index.csv": index_bytes}
    for name, content in contents.items():
        require(len(content) <= MODEL_FILES[name], "PRODUCT_ARTIFACT_TOO_LARGE", name)
    manifest = {"schema_version": "selector_model_manifest.v1", "model_version": version_id, "policy_version": PRODUCT_POLICY,
                "policy_sha256": POLICY_SHA256, "data_kind": "observed", "product_loadable": True, "activation": "observe_only",
                "files": {name: sha256(value).hexdigest() for name, value in contents.items()}}
    candidate_root = output / "product_candidate"
    with TemporaryDirectory(prefix="p6-candidate-", dir=output) as temporary:
        staged_root = Path(temporary)/"candidate"
        candidate = staged_root / "selector/models" / version_id
        candidate.mkdir(parents=True, exist_ok=False)
        for name, content in contents.items():
            (candidate/name).write_bytes(content)
        p4._write_json(candidate / "model_manifest.json", manifest)
        manifest_hash = p4._fingerprint(candidate / "model_manifest.json")["sha256"]
        loaded = load_model(staged_root, {"mode": "observe", "model_version": version_id, "model_manifest_sha256": manifest_hash})
        require(len(loaded.groups) == len(usable), "PRODUCT_ARTIFACT_RECHECK_FAILED", "Product loader disagreed")
        staged_root.rename(candidate_root)
    return {"status": "PREPARED_OBSERVE_ONLY", "model_version": version_id, "manifest_sha256": manifest_hash,
            "training_fold_id": fold_id, "groups": len(usable), "settings_changed": False,
            "artifact_directory": str((candidate_root / "selector/models" / version_id).relative_to(output))}


def compare_r3(folds, indexed, by_instance, predictions_path, budgets, *, probe_leakage=True):
    from p_mc_optimizer.selector.knn import fit_r3, predict_r3

    with predictions_path.open(encoding="utf-8", newline="") as handle:
        reference_rows = [row for row in csv.DictReader(handle) if row["policy"] == "ela_knn" and int(row["budget"]) in budgets]
    expected = {row["decision_key"]: row for row in reference_rows}
    require(len(expected) == len(reference_rows) == len(folds)*9*10,
            "R3_REFERENCE_COVERAGE_INVALID", "Expected one held-out decision per instance and seed")
    comparisons, dataset, leakage = [], [], None
    for fold in folds:
        check_fold(fold, by_instance)
        profiles, means, references = fold_training(fold, indexed)
        fitted = fit_r3(profiles, means)
        expected_training = fold["training"]
        require(list(fitted.active_features) == fold["active_features"] and fitted.feature_statistics == fold["feature_statistics"] and
                all(fitted.training[instance] == expected_training[instance]["features"] and
                    {solver: str(score) for solver, score in fitted.means[instance].items()} == expected_training[instance]["normalized_regret_means_exact"]
                    for instance in fold["train_ids"]), "R3_FIT_MISMATCH", fold["fold_id"])
        dataset.append({"fold_id": fold["fold_id"], "budget": fold["budget"], "test_family": fold["test_family"],
                        "train_ids": fold["train_ids"], "test_ids": fold["test_ids"], "seeds": list(p4.SEEDS),
                        "training_profiles": profiles, "training_means_exact": means, "source_references": references,
                        "feature_statistics": fitted.feature_statistics, "active_features": list(fitted.active_features),
                        "training_problem_hashes": {instance: by_instance[instance][0] for instance in fold["train_ids"]}})
        for instance in fold["test_ids"]:
            for seed in p4.SEEDS:
                budget = fold["budget"]
                features = indexed[(instance, budget, seed, p4.SOLVERS[0])]["features"]
                key = f"{instance}|{budget}|{seed}|ela_knn"
                actual = predict_r3(fitted, features)
                prior = expected.pop(key, None)
                require(prior is not None, "R3_REFERENCE_MISSING", key)
                prior_evidence = json.loads(prior["evidence"])
                prior_evidence.pop("profile_key")
                matched = (prior["solver_id"] or None) == actual["solver_id"] and prior["status"] == actual["status"] and \
                    (prior["reason"] or None) == actual["reason"] and prior_evidence == actual["evidence"]
                comparisons.append({"decision_key": key, "fold_id": fold["fold_id"], "instance_id": instance,
                                    "budget": budget, "seed": seed, "status": actual["status"],
                                    "expected_solver_id": prior["solver_id"], "actual_solver_id": actual["solver_id"],
                                    "expected_evidence": p4._canonical(prior_evidence).decode(),
                                    "actual_evidence": p4._canonical(actual["evidence"]).decode(), "match": matched})
                if probe_leakage and leakage is None:
                    # Perturb one hidden test outcome in an in-memory copy, leaving every training row untouched.
                    source_key = (instance, budget, seed, p4.SOLVERS[0])
                    row = indexed[source_key]
                    changed = dict(indexed)
                    changed[source_key] = {**row, "row": {**row["row"], "normalized_regret": row["row"]["normalized_regret"] + 100}}
                    other_profiles, other_means, _ = fold_training(fold, changed)
                    other = predict_r3(fit_r3(other_profiles, other_means), features)
                    leakage = {"data_kind": "synthetic_contract_probe_on_immutable_records", "decision_key": key,
                               "mutation": "Only one held-out NR changed in a disposable in-memory row", "before": actual,
                               "after": other, "features_sha256": canonical_hash(features),
                               "training_sha256_before": canonical_hash([profiles, means]),
                               "training_sha256_after": canonical_hash([other_profiles, other_means]), "unchanged": actual == other and
                               profiles == other_profiles and means == other_means}
    require(not expected, "R3_REFERENCE_UNCONSUMED", "Published held-out reference contains extra decisions")
    require(not probe_leakage or leakage is not None and leakage["unchanged"], "TEST_OUTCOME_LEAKAGE", "Held-out label changed selection")
    return dataset, comparisons, leakage


def parser():
    value = argparse.ArgumentParser(description=__doc__)
    value.add_argument("--data-kind", choices=("observed", "synthetic-contract"), required=True)
    value.add_argument("--p4-dir", type=Path, required=True)
    value.add_argument("--research-dir", type=Path, required=True)
    value.add_argument("--output-dir", type=Path, required=True)
    value.add_argument("--input-dir", type=Path)
    for role in INPUT_NAMES:
        value.add_argument(f"--{role}", type=Path)
    value.add_argument("--authorization", type=Path)
    value.add_argument("--mapping", type=Path, help="Reviewed selector_mapping.v1 with embedded exact Catalog snapshots")
    value.add_argument("--scope-evidence", type=Path, help="Authorized reviewed selection-time cost/timestamp ledger manifest for one P4 training fold")
    value.add_argument("--cutoff", required=True, help="UTC-offset timestamp frozen before intake")
    return value


def main(argv=None):
    args = parser().parse_args(argv)
    args.p4_dir, args.research_dir = args.p4_dir.resolve(), args.research_dir.resolve()
    output = args.output_dir.resolve()
    paths = source_paths(args)
    all_inputs = [args.p4_dir, args.research_dir, *[path.resolve() for path in paths.values() if path],
                  *[path.resolve() for path in (args.authorization, args.mapping, args.scope_evidence) if path]]
    try:
        cutoff = timestamp(args.cutoff)
        require(not args.output_dir.exists() and not args.output_dir.is_symlink() and
                all(path != output and path not in output.parents and output not in path.parents for path in all_inputs),
                "OUTPUT_NOT_FRESH", "Use a fresh output directory outside every input and research checkout")
        require(args.data_kind != "observed" or p4.PRODUCT_ROOT not in output.parents,
                "PRIVATE_OUTPUT_REQUIRED", "Observed output must remain outside the product checkout")
        output.mkdir(parents=True, exist_ok=False)
    except (ValueError, OSError) as exc:
        print(str(exc), file=sys.stderr)
        return 2
    data_kind = args.data_kind.replace("-", "_")
    plan = {"schema_version": "solverscout.p6.intake_plan/1", "cutoff_utc": cutoff.isoformat(), "data_kind": data_kind,
            "research_analyzer_commit": p4.ANALYZER_SHA, "product": p4._checkout(p4.PRODUCT_ROOT),
            "policy_version": POLICY_VERSION, "features": list(p4.FEATURES), "k": 3, "seeds": list(p4.SEEDS),
            "budgets": list(p4.BUDGETS), "deduplication": "source hash + fold + run key; reject conflicting aliases and equivalent problem IDs",
            "cutoff_scope": "Immutable P4 snapshot/authorization and matrix metadata; per-run timestamps absent from frozen R1 contract",
            "history_scope": "No product private history read; future temporal holdout requires an independent authorized timestamped source",
            "product_activation": "BLOCKED", "consumption": p4.ZERO_CONSUMPTION}
    p4._write_json(output / "training_plan.json", plan)
    exclusions, coverage, bindings, mappings = [], [], {}, {}
    product_candidate = {"status": "BLOCKED", "reason": "NO_AUTHORIZED_COMPARABLE_PRODUCT_DATA"}
    status, scientific, dataset_hash = "BLOCKED", "NOT_EVALUATED", None
    dataset, comparisons, leakage, context = [], [], None, None
    before = {}
    try:
        require(p4._checkout(args.research_dir) == {"commit": p4.ANALYZER_SHA, "dirty": False},
                "FROZEN_RESEARCH_REQUIRED", "Exact clean R4 analyzer is required")
        context = load_p4(args.p4_dir, data_kind, cutoff, exclusions)
        bindings.update(p4_evidence=context["bound"])
        scientific = context["eligible"].get("official_gate2", "NOT_EVALUATED")
        if context["blocked"]:
            raise IntakeError("P4_TRAINING_BLOCKED", "Actual P4 handoff is not eligible")
        before = p4._fingerprints(paths)
        require(all(value["status"] == "READ" for value in before.values()) and before == context["intake"]["before"],
                "SOURCE_INPUT_HASH_MISMATCH", "Input hashes or byte lengths differ from P4")
        bindings["source_inputs"] = before
        metadata = p4._load_json(paths["metadata"])
        require(timestamp(metadata["created_at_utc"]) <= cutoff, "AFTER_DATA_CUTOFF", "Matrix metadata newer than cutoff")
        if data_kind == "observed":
            bindings["authorization"] = authorize_observed(args, context, before, cutoff)
            known_fixture_hashes = {p4._load_json(p4.PRODUCT_ROOT / "docs/product/evidence/p4_selection_evaluation/research-examples" /
                                                scenario / "fixture.json")["inputs"][INPUT_NAMES["matrix"]]["sha256"] for scenario in ("E", "E2", "F")}
            require(before["matrix"]["sha256"] not in known_fixture_hashes and
                    metadata["hardware_environment"].get("platform") != "SYNTHETIC", "SYNTHETIC_SOURCE_NOT_OBSERVED",
                    "Known synthetic fixture cannot become product training evidence")
        validate_source(args, output, context, paths, before)
        profile_path = context["plan"]["settings"]["ela_path"]
        indexed, by_instance = indexed_rows(paths["matrix"], profile_path)
        folds = [fold for fold in p4._load_json(args.p4_dir / "analysis/policy_folds.json")["folds"] if fold["budget"] in context["budgets"]]
        expected_index = canonical_training_index(paths["matrix"], before["matrix"], folds, context["budgets"], profile_path)
        index_rows = expected_index if data_kind == "synthetic_contract" else read_index(args.p4_dir / "handoff/training_index.csv")
        admitted = validate_training_index(index_rows, expected_index, exclusions)
        if data_kind == "synthetic_contract":
            for budget in context["budgets"]:
                exclusion(exclusions, "SYNTHETIC_CONTRACT_ONLY", "Fixture cannot supply product training labels", scope="mapping", budget=budget)
        dataset, comparisons, leakage = compare_r3(folds, indexed, by_instance, args.p4_dir / "analysis/predictions.csv",
                                                   context["budgets"], probe_leakage=data_kind == "synthetic_contract")
        require(all(row["match"] for row in comparisons), "R3_PREDICTIONS_MISMATCH", "Some exact held-out decisions differ")
        require(before == p4._fingerprints(paths) and context["bound"] == verified_evidence(args.p4_dir, context["bound"], context["hashes"]) and
                p4._checkout(args.research_dir) == {"commit": p4.ANALYZER_SHA, "dirty": False},
                "INPUT_CHANGED_DURING_INTAKE", "Input or frozen analyzer changed")
        if data_kind == "observed":
            require(bindings["authorization"] == p4._fingerprint(args.authorization), "INPUT_CHANGED_DURING_INTAKE", "Permission changed")
            if not args.mapping:
                exclusion(exclusions, "PRODUCT_MAPPING_REQUIRED", "No reviewed exact research-to-product mapping", scope="product")
            if not args.scope_evidence:
                exclusion(exclusions, "PREDECISION_SCOPE_EVIDENCE_REQUIRED", "P4 rows have no per-run timestamp or complete selection-time FE/time ledger", scope="product")
            if args.mapping and args.scope_evidence:
                try:
                    bindings["mapping"] = p4._fingerprint(args.mapping)
                    bindings["scope_evidence"] = p4._fingerprint(args.scope_evidence)
                    mapping = p4._load_json(args.mapping)
                    cards = {item["row"]["solver_id"]: item["row"]["solver_card"] for item in indexed.values()}
                    mapping_index = reviewed_mapping(mapping, context["eligible"], cards)
                    scope_ledgers = read_scope_ledgers(args.scope_evidence, bindings["mapping"]["sha256"], before["matrix"]["sha256"], admitted, indexed, cutoff)
                    bindings["scope_ledgers"] = scope_ledgers[2]
                    require(bindings["mapping"] == p4._fingerprint(args.mapping) and bindings["scope_evidence"] == p4._fingerprint(args.scope_evidence),
                            "INPUT_CHANGED_DURING_INTAKE", "Mapping or scope manifest changed")
                    product_candidate = prepare_observation_candidate(output, args, context, indexed, admitted, mapping, mapping_index, scope_ledgers, exclusions)
                    for row in mapping_index.values():
                        budget = str(row["scope"]["total_fe"])
                        mappings.setdefault(budget, []).append(row["product_option"])
                except (ValueError, KeyError, TypeError, OSError) as exc:
                    reason = getattr(exc, "code", "PRODUCT_MAPPING_OR_SCOPE_INVALID")
                    product_candidate = {"status": "BLOCKED", "reason": reason}
                    exclusion(exclusions, reason, getattr(exc, "detail", type(exc).__name__), scope="product")
            elif args.mapping:
                # Check supplied mapping independently even if actual online costs are unavailable.
                try:
                    bindings["mapping"] = p4._fingerprint(args.mapping)
                    cards = {item["row"]["solver_id"]: item["row"]["solver_card"] for item in indexed.values()}
                    reviewed_mapping(p4._load_json(args.mapping), context["eligible"], cards)
                except (ValueError, KeyError, TypeError, OSError) as exc:
                    exclusion(exclusions, getattr(exc, "code", "MODEL_MAPPING_INVALID"), getattr(exc, "detail", type(exc).__name__), scope="product")
        data = {"schema_version": DATASET_SCHEMA, "data_kind": data_kind, "product_loadable": False,
                "purpose": "R3 research reconstruction; product model installation is a separate approved action",
                "source_matrix_sha256": before["matrix"]["sha256"], "feature_names": list(p4.FEATURES),
                "folds": dataset, "mapped_product_pairs": mappings}
        dataset_hash = canonical_hash(data)
        p4._write_json(output / "training_folds.json", data)
        p4._write_csv(output / ("synthetic_index.csv" if data_kind == "synthetic_contract" else "admitted_training_index.csv"), p4.TRAINING_FIELDS, admitted)
        p4._write_csv(output / "r3_row_comparison.csv", COMPARISON_FIELDS, comparisons)
        if leakage is not None:
            p4._write_json(output / "leakage_control.json", leakage)
        status = "SYNTHETIC_CONTRACT_COMPLETE" if data_kind == "synthetic_contract" else "OFFLINE_RECONSTRUCTION_COMPLETE"
    except IntakeError as exc:
        exclusion(exclusions, exc.code, exc.detail)
    except (ValueError, KeyError, TypeError, OSError, subprocess.SubprocessError) as exc:
        exclusion(exclusions, "INTAKE_CONTRACT_INVALID", type(exc).__name__)
    completed = status.endswith("COMPLETE")
    for budget in p4.BUDGETS:
        known = [row for row in comparisons if row["budget"] == budget] if completed else []
        count = sum(row["match"] for row in known)
        folds = [fold for fold in dataset if fold["budget"] == budget] if completed else []
        coverage.append({"budget": budget, "data_kind": data_kind,
                         "status": status if folds else "BLOCKED", "source_rows": 1440 if folds else 0,
                         "matched_seed_groups": 360 if folds else 0, "folds": len(folds), "heldout_decisions": len(known),
                         "exact_r3_matches": count, "mismatches": len(known)-count,
                         "mapped_product_pairs": len({(row["implementation_id"], row["config_id"], row["catalog_hash"]) for row in mappings.get(str(budget), [])}),
                         "product_comparable": product_candidate["status"] == "PREPARED_OBSERVE_ONLY" and
                                               product_candidate.get("training_fold_id", "").startswith(str(budget)+"|")})
    negative = None
    negative_root = p4.PRODUCT_ROOT / "docs/product/evidence/p4_selection_evaluation/p4-F"
    try:
        negative_hashes = p4._load_json(negative_root / "output_hashes.json")
        bound_negative = verified_evidence(negative_root, ("scientific_decision.json",), negative_hashes)
        negative_record = p4._load_json(negative_root / "scientific_decision.json")
        negative = {"data_kind": negative_record["data_kind"], "official_result": negative_record["official_result"],
                    "source_sha256": bound_negative["scientific_decision.json"]["sha256"],
                    "budgets": {budget: {key: value[key] for key in ("gate1", "gate2", "gate2_simulated_raw", "gate2_simulated_holm")}
                                for budget, value in negative_record["budgets"].items()}}
    except (ValueError, KeyError, OSError):
        exclusion(exclusions, "NEGATIVE_CONTROL_EVIDENCE_UNAVAILABLE", "Published synthetic F decision cannot be verified")
    p4._write_csv(output / "exclusions.csv", EXCLUSION_FIELDS, exclusions)
    p4._write_csv(output / "coverage.csv", COVERAGE_FIELDS, coverage)
    activation = {"schema_version": "solverscout.p6.activation/1", "status": "BLOCKED", "mode": "observe_only",
                  "scientific_gate2": scientific, "data_kind": data_kind, "product_loadable": False,
                  "reasons": ["SCIENTIFIC_AND_COMPARABLE_PRODUCT_COST_APPROVAL_REQUIRED", "SEPARATE_OWNER_ACTIVATION_REQUIRED"] +
                  (["SYNTHETIC_CONTRACT_ONLY"] if data_kind == "synthetic_contract" else []) +
                  sorted({row["reason"] for row in exclusions if row["scope"] in {"bundle", "product", "mapping"}}),
                  "automatic_activation": False, "p4_synthetic_negative_control_F": negative,
                  "consumption": p4.ZERO_CONSUMPTION}
    p4._write_json(output / "activation.json", activation)
    p4._write_json(output / "version_mapping.json", {"schema_version":"solverscout.p6.version_mapping_report/1",
                   "status": product_candidate["status"], "rows": mappings, "data_kind": data_kind,
                   "source_matrix_sha256": before.get("matrix", {}).get("sha256"),
                   "mapping_contract": "selector_mapping.v1 with reviewed exact CatalogSnapshot, research card and effective parameters; no name-only matching",
                   "scope_evidence_contract": {"manifest": SCOPE_SCHEMA, "ledger": LEDGER_SCHEMA,
                                               "requires": ["separate reviewed authorization", "matrix and mapping hashes", "one P4 training fold",
                                                            "run key and owning job", "problem/profile hash", "predecision UTC timestamp", "complete FE and time scope", "ledger SHA-256"]},
                   "product_candidate": product_candidate,
                   "reason": (None if product_candidate["status"] == "PREPARED_OBSERVE_ONLY" else
                              "P4 source lacks per-run timestamp and selection-time ledger; cannot infer comparable product scope from total final costs")})
    manifest = {"schema_version": MANIFEST_SCHEMA, "policy_version": POLICY_VERSION,
                "data_kind": data_kind, "status": status, "product_loadable": False, "activation": "BLOCKED",
                "training_status": ("SYNTHETIC_CONTRACT_ONLY" if completed and data_kind == "synthetic_contract" else
                                    "AUTHORIZED_RESEARCH_REPLAY_ONLY" if completed else "NOT_RUN"),
                "dataset_sha256": dataset_hash, "model_version": dataset_hash, "provenance": bindings,
                "p4_eligibility": context["eligible"] if context else None, "mapped_product_pairs": mappings if completed else {},
                "actual_training_authorized": product_candidate["status"] == "PREPARED_OBSERVE_ONLY",
                "research_replay_authorized": completed and data_kind == "observed", "scientific_gate2": scientific,
                "product_candidate": product_candidate,
                "cutoff_utc": cutoff.isoformat(), "product": plan["product"], "research_analyzer_commit": p4.ANALYZER_SHA,
                "environment": context["plan"].get("environment") if context else None,
                "consumption": p4.ZERO_CONSUMPTION,
                "files": {path.relative_to(output).as_posix(): p4._fingerprint(path) for path in sorted(output.rglob("*")) if path.is_file()}}
    p4._write_json(output / "model_manifest.json", manifest)
    print(status)
    return 0 if completed else 2


if __name__ == "__main__":
    raise SystemExit(main())
