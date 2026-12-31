"""Read-only preflight of observed P4/P6 evidence for P10.

Only saved, hash-bound records are inspected. No analyzer, saved runner, training,
selector or solver is run. Synthetic contracts use their separate replay path.
The JSON report omits private paths, attestations, source rows and exception text.
An intact bundle would pass preflight only. No rows are exported or authorized
by this command.
"""

from __future__ import annotations

import argparse
import csv
import json
from pathlib import Path
from types import SimpleNamespace

if __package__:
    from . import p4_selection_evaluation as p4, p6_selector_training as p6
else:
    import p4_selection_evaluation as p4
    import p6_selector_training as p6


EVIDENCE = p4.PRODUCT_ROOT / "docs/product/evidence"
SCHEMA = "solverscout.p10.intake/1"


def check(ok, reason):
    if not ok:
        raise p6.IntakeError(reason, reason)


def _verify_source(context, paths, before, cutoff):
    """Match all five licensed files to the recorded P4 intake and producer."""
    plan = context["plan"]
    settings = plan["settings"]
    check(before == context["intake"]["before"] and all(fp["status"] == "READ" for fp in before.values()),
          "SOURCE_INPUT_HASH_MISMATCH")
    metadata = p4._load_json(paths["metadata"])
    check(p6.timestamp(metadata["created_at_utc"]) <= cutoff, "AFTER_DATA_CUTOFF")
    fixtures = EVIDENCE / "p4_selection_evaluation/research-examples"
    known_fixtures = {
        p4._load_json(fixtures / scenario / "fixture.json")["inputs"][p6.INPUT_NAMES["matrix"]]["sha256"]
        for scenario in ("E", "E2", "F")
    }
    hardware = metadata["hardware_environment"]
    check(before["matrix"]["sha256"] not in known_fixtures and hardware["platform"].strip().upper() != "SYNTHETIC",
          "SYNTHETIC_SOURCE_NOT_OBSERVED")
    check(metadata["provenance"]["commit_hash"] == plan["producer_commit"] and
          metadata["provenance"]["runner_sha256"] == before["runner"]["sha256"] and
          metadata["manifest_sha256"] == before["manifest"]["sha256"] and
          metadata["reference_sha256"] == before["references"]["sha256"] and
          metadata["max_compute_seconds"] == settings["wall_limit_seconds"] == 300,
          "SOURCE_PROVENANCE_MISMATCH")
    return hardware


def _verify_handoff(root, context):
    """Reconcile the P4 budget decisions with the underlying frozen reports."""
    names = ("analysis/summary.json", "analysis/policy_summary.json", "analysis/statistics.json")
    context["bound"].update(p6.verified_evidence(root, names, context["hashes"]))
    plan = context["plan"]
    analysis = p4._read_analysis(root)
    for key in ("baseline", "policy", "statistical"):
        result = analysis[key]
        check(result["analyzer_commit"] == p4.ANALYZER_SHA and result["producer_commit"] == plan["producer_commit"]
              and result["data_kind"] == plan["data_kind"] and result["files"] == analysis["validation"]["files"],
              "P4_PROVENANCE_MISMATCH")
    views = {str(budget): p4._budget_view(analysis, budget, True) for budget in p4.BUDGETS}
    check(views == context["result"]["budgets"] == context["science"]["budgets"] and
          p4._eligibility(plan, views, True, []) == context["eligible"], "P4_BUDGET_NOT_ELIGIBLE")


def _index(root, context, paths, before, hardware, exclusions):
    from p_mc_optimizer.selector.product import features_valid, sha256_valid

    validation = p4._load_json(root / "analysis/validation.json")
    check(p4._r1_complete(validation) and p4._validation_matches(validation, before),
          "P4_VALIDATION_BINDING_MISMATCH")
    profile_path = context["plan"]["settings"]["ela_path"]
    ela = validation["sections"]["ela"]
    check(profile_path and ela["path"] == validation["ela_path"] == profile_path and
          ela["status"] == "PASS" and ela["rows_with_features"] == 2880 and
          ela["rows_invalid_features"] == ela["rows_missing_features"] == ela["groups_incomplete"] == 0,
          "ELA_PROVENANCE_MISMATCH")
    indexed, instances = p6.indexed_rows(paths["matrix"], profile_path)
    check(len(indexed) == 2880, "P4_VALIDATION_BINDING_MISMATCH")
    cards = {}
    for (instance, budget, seed, solver), entry in indexed.items():
        row = entry["row"]
        check(row["run_key"] == f"{instance}|{solver}|{budget}|{seed}" and
              row["commit_hash"] == context["plan"]["producer_commit"] and sha256_valid(row["problem_math_hash"]),
              "SOURCE_PROVENANCE_MISMATCH")
        check(features_valid(entry["features"]), "INVALID_PROFILE")
        card = row["solver_card"]
        check(card["algorithm_id"] == solver and
              p4._canonical(cards.setdefault(solver, card)) == p4._canonical(card), "RESEARCH_CARD_MISMATCH")
        env = row.get("environment") or {}
        check(all(hardware.get(k) and hardware[k] == env.get(k) for k in ("python", "platform", "numpy", "mealpy"))
              and env.get("master_seed") == seed and env["mealpy"] == card["library_version"],
              "SOURCE_ENVIRONMENT_MISMATCH")
    policy = p4._load_json(root / "analysis/policy_folds.json")
    check(policy["data_kind"] == "observed", "DATA_KIND_MISMATCH")
    budgets = context["budgets"]
    folds = [fold for fold in policy["folds"] if fold["budget"] in budgets]
    for fold in folds:
        check(fold["fold_id"] == f'{fold["budget"]}|{fold["test_family"]}', "INVALID_LOFO_MEMBERSHIP")
        p6.check_fold(fold, instances)
    for budget in budgets:
        for instance in instances:
            for seed in p4.SEEDS:
                p6.source_group(indexed, instance, budget, seed)
    expected = p6.canonical_training_index(paths["matrix"], before["matrix"], folds, budgets, profile_path)
    rows = p6.read_index(root / "handoff/training_index.csv")
    admitted = p6.validate_training_index(rows, expected, exclusions)
    return admitted, indexed, cards


def _check_scope(eligibility, cards, admitted, indexed, matrix_sha256, mapping, scope_evidence,
                 environment_fingerprint, cutoff):
    """Check P6's reviewed fold and all its mapped cells, without building a model."""
    check(mapping is not None, "PRODUCT_MAPPING_REQUIRED")
    check(scope_evidence is not None, "PREDECISION_SCOPE_EVIDENCE_REQUIRED")
    check(isinstance(environment_fingerprint, str) and p4.DIGEST_RE.fullmatch(environment_fingerprint),
          "ENVIRONMENT_FINGERPRINT_REQUIRED")
    paths = {"mapping": mapping, "scope_evidence": scope_evidence}
    bindings = p4._fingerprints(paths)
    catalog = p4._load_json(EVIDENCE / "p8_catalog/numeric-summary.json")
    reviewed = p4._load_json(mapping)
    check(catalog["p8_14"] == "PASS" and set(reviewed.get("catalogs", {})) == {catalog["catalog_hash"]},
          "CATALOG_SNAPSHOT_MISMATCH")
    try:
        mappings = p6.reviewed_mapping(reviewed, eligibility, cards)
    except p6.IntakeError:
        raise
    except ValueError as exc:
        raise p6.IntakeError("CATALOG_SNAPSHOT_INVALID", "Invalid snapshot") from exc

    fold, ledgers, _ = p6.read_scope_ledgers(scope_evidence, bindings["mapping"]["sha256"], matrix_sha256,
                                            admitted, indexed, cutoff)
    # P5 fingerprints include runtime and helper details unavailable in R1.
    # Require the caller's frozen P5 fingerprint, the mapping and ledgers to agree.
    mapped = {}
    for row in mappings.values():
        scope = row["scope"]
        check(scope["environment_fingerprint"] == environment_fingerprint, "ENVIRONMENT_NOT_COMPARABLE")
        key = (row["research_card"]["algorithm_id"], scope["total_fe"], scope["dimension"])
        scopes = mapped.setdefault(key, set())
        identity = p6.canonical_hash(scope)
        check(identity not in scopes, "AMBIGUOUS_PRODUCT_MAPPING")
        scopes.add(identity)

    required = set()
    for entry in admitted:
        if entry["fold_id"] != fold:
            continue
        instance, budget, seed, solver = (entry[key] for key in ("instance_id", "budget", "seed", "solver_id"))
        source = indexed[instance, budget, seed, solver]["row"]
        scopes = mapped.get((solver, budget, source["dimensions"]))
        if not scopes:
            continue
        ref = entry["run_key"]
        required.add(ref)
        check(ref in ledgers, "PREDECISION_SCOPE_MISSING")
        scope = ledgers[ref]
        check(scope["environment_fingerprint"] == environment_fingerprint, "ENVIRONMENT_NOT_COMPARABLE")
        check(p6.canonical_hash(scope) in scopes, "PREDECISION_SCOPE_MISMATCH")
    check(required and required == ledgers.keys(), "NO_REVIEWED_PRODUCT_MAPPING")
    check(p4._fingerprints(paths) == bindings, "INPUT_CHANGED_DURING_INTAKE")
    return {**bindings, "catalog_hash": catalog["catalog_hash"], "environment_fingerprint": environment_fingerprint,
            "checked_ledgers": len(ledgers)}


def _observed(root, context, input_dir, authorization, mapping, scope_evidence,
              environment_fingerprint, cutoff, exclusions):
    plan = context["plan"]
    check(authorization is not None, "AUTHORIZATION_REQUIRED")
    # Verify the attested license against P4's fingerprints before touching source
    # inputs. The actual input bytes must independently match those fingerprints.
    args = SimpleNamespace(authorization=authorization, data_kind="observed")
    license_binding = p6.authorize_observed(args, context, context["intake"]["before"], cutoff)
    check(p4.SHA_RE.fullmatch(plan["producer_commit"]) and plan["settings"]["seed_count"] == 10 and
          plan["settings"]["profile_samples"] == 492, "P4_PROVENANCE_MISMATCH")
    permission = plan["permission"]
    for timestamp in (permission["prior_observation_at"], permission["professor_review"].get("decided_at")):
        check(timestamp is None or p6.timestamp(timestamp) <= cutoff, "AFTER_DATA_CUTOFF")
    _verify_handoff(root, context)
    check(input_dir is not None, "SOURCE_INPUTS_REQUIRED")
    paths = {key: input_dir / name for key, name in p6.INPUT_NAMES.items()}
    before = p4._fingerprints(paths)
    hardware = _verify_source(context, paths, before, cutoff)
    admitted, indexed, cards = _index(root, context, paths, before, hardware, exclusions)
    scope = _check_scope(context["eligible"], cards, admitted, indexed, before["matrix"]["sha256"],
                         mapping, scope_evidence, environment_fingerprint, cutoff)
    check(before == p4._fingerprints(paths) and license_binding == p4._fingerprint(authorization) and
          context["bound"] == p6.verified_evidence(root, context["bound"], context["hashes"]),
          "INPUT_CHANGED_DURING_INTAKE")
    return {"source_inputs": before, "authorization": license_binding, **scope}


def preflight(p4_dir, cutoff, *, input_dir=None, authorization=None, mapping=None,
              scope_evidence=None, environment_fingerprint=None):
    """Return a bounded public report. Never forward P6 detail strings or row keys."""
    report = {"schema_version": SCHEMA, "data_kind": "observed", "status": "BLOCKED", "reason": None,
              "purpose": "OFFLINE_PREFLIGHT_ONLY", "cutoff_utc": None, "bindings": {},
              "data_permission": "BLOCKED", "training_allowed": False, "product_loadable": False,
              "training_status": "NOT_RUN", "training_rows": 0, "activation": "BLOCKED",
              "scientific_result": "NOT_EVALUATED", "consumption": dict(p4.ZERO_CONSUMPTION)}
    exclusions = []
    try:
        cutoff = p6.timestamp(cutoff)
        report["cutoff_utc"] = cutoff.isoformat()
        root = Path(p4_dir)
        context = p6.load_p4(root, "observed", cutoff, exclusions)
        report["bindings"]["p4_evidence"] = context["bound"]
        check(not context["blocked"], "P4_TRAINING_BLOCKED")
        bindings = _observed(root, context, input_dir, authorization, mapping, scope_evidence,
                             environment_fingerprint, cutoff, exclusions)
        report["bindings"].update(bindings)
        report.update(status="PREFLIGHT_PASSED", data_permission="CALLER_ATTESTED_OFFLINE_ONLY")
    except p6.IntakeError as exc:
        report["reason"] = exc.code
    except (ValueError, KeyError, TypeError, OSError, ArithmeticError, csv.Error, AttributeError, RuntimeError):
        report["reason"] = "INVALID_CUTOFF" if report["cutoff_utc"] is None else "INVALID_OR_MISSING_EVIDENCE"

    reasons = set()
    for row in exclusions:
        budget = row.get("budget")
        budget = next((value for value in p4.BUDGETS if str(value) == str(budget)), None)
        reasons.add((row["reason"], budget))
    if report["reason"] and not any(code == report["reason"] for code, _ in reasons):
        reasons.add((report["reason"], None))
    report["exclusions"] = [{"reason": code, "budget": budget}
                            for code, budget in sorted(reasons, key=lambda pair: (pair[0], pair[1] or 0))]
    return report


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--p4-dir", type=Path, required=True)
    parser.add_argument("--cutoff", required=True, help="Predeclared timestamp with UTC offset")
    parser.add_argument("--input-dir", type=Path)
    parser.add_argument("--authorization", type=Path)
    parser.add_argument("--mapping", type=Path)
    parser.add_argument("--scope-evidence", type=Path)
    parser.add_argument("--environment-fingerprint", help="Frozen P5 route environment SHA-256")
    report = preflight(**vars(parser.parse_args(argv)))
    print(json.dumps(report, indent=2, sort_keys=True, allow_nan=False))
    return 0 if report["status"] == "PREFLIGHT_PASSED" else 2


if __name__ == "__main__":
    raise SystemExit(main())
