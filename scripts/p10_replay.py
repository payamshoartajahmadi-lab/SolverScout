"""Replay only the published E2 and F fixtures against the frozen P4/P6 evidence.

The five saved inputs are checked by hash, including the runner as inert bytes.
No observed intake, model installation, solver or statistics fitting is supported.
"""

from __future__ import annotations

import argparse
import csv
from fractions import Fraction
from pathlib import Path
from statistics import mean
import sys

if __package__:
    from . import p6_selector_training as p6
else:
    import p6_selector_training as p6


p4 = p6.p4
require = p6.require
EVIDENCE = p4.PRODUCT_ROOT / "docs/product/evidence"
P4 = EVIDENCE / "p4_selection_evaluation"
P6 = EVIDENCE / "p6_evidence_selector"
FIXTURES = ("E2", "F")
NO_PAIR = "NO_PAIRED_P5_OUTCOME_OR_PREDECISION_COST_LEDGER"
SCOPE = {"data_kind": "synthetic_contract", "data_permission": "SYNTHETIC_TEST_ONLY",
         "training_allowed": False, "product_loadable": False, "activation": "BLOCKED",
         "scientific_result": p4.UNKNOWN, "consumption": p4.ZERO_CONSUMPTION}


def published(root, relative):
    """Start at the repository checksums, never at a caller-supplied manifest."""
    entries = (root / "SHA256SUMS").read_text(encoding="utf-8").splitlines()
    fingerprint = p4._fingerprint(root / relative)
    require(fingerprint["status"] == "READ" and f"{fingerprint['sha256']}  {relative}" in entries,
            "PUBLISHED_HASH_MISMATCH", relative)
    return fingerprint


def bind_inputs(fixtures, name):
    require(name in FIXTURES, "SYNTHETIC_SCOPE_MISMATCH", "Only E2 and F are permitted")
    root, prior = P4 / f"p4-{name}", P6 / f"synthetic-{name}"
    bindings = {"p4_output_hashes": published(P4, f"p4-{name}/output_hashes.json"),
                "p6_manifest": published(P6, f"synthetic-{name}/model_manifest.json")}
    manifest = p4._load_json(prior / "model_manifest.json")
    cutoff = p6.timestamp(manifest["cutoff_utc"])
    context = p6.load_p4(root, "synthetic_contract", cutoff, [])
    require(context["budgets"] == set(p4.BUDGETS) and manifest["data_kind"] == "synthetic_contract"
            and manifest["actual_training_authorized"] is False
            and manifest["provenance"]["p4_evidence"] == context["bound"],
            "SYNTHETIC_SCOPE_MISMATCH", name)
    paths = {role: fixtures / name / "input" / file for role, file in p6.INPUT_NAMES.items()}
    source = p4._fingerprints(paths)
    require(source == context["intake"]["before"] == manifest["provenance"]["source_inputs"],
            "SOURCE_INPUT_HASH_MISMATCH", name)
    validation = p4._load_json(root / "analysis/validation.json")
    require(p4._r1_complete(validation) and p4._validation_matches(validation, source),
            "P4_VALIDATION_BINDING_MISMATCH", name)
    metadata = p4._load_json(paths["metadata"])
    require(metadata["hardware_environment"]["platform"] == "SYNTHETIC"
            and p6.timestamp(metadata["created_at_utc"]) <= cutoff, "INVALID_FIXTURE_METADATA", name)
    references = p6.verified_evidence(root, ("analysis/policy_summary.json", "analysis/statistics.json"),
                                      context["hashes"])
    index = p6.verified_evidence(prior, ("synthetic_index.csv",), manifest["files"])
    bindings.update(source_inputs=source, cutoff_utc=manifest["cutoff_utc"],
                    ela_path=validation["ela_path"], ela_samples=context["plan"]["settings"]["profile_samples"],
                    p4_commit=context["plan"]["product_commit"], p6_commit=manifest["product"]["commit"],
                    producer_commit=context["plan"]["producer_commit"], p6_index=index,
                    p4_evidence={**context["bound"], **references})
    return paths, context, bindings


def gate_results(name, budget, science, statistics, metrics):
    """Check R4 as published, preserving all six planned Holm comparisons."""
    item = science["budgets"][str(budget)]
    reference = statistics["budgets"][str(budget)]
    comparisons = statistics["comparisons"]
    require(statistics["data_kind"] == "synthetic" and statistics["analyzer_commit"] == p4.ANALYZER_SHA
            and statistics["holm"]["planned"] == statistics["holm"]["observed"] == len(comparisons) == 6
            and {(r["budget"], r["policy"]) for r in comparisons} ==
            {(b, policy) for b in p4.BUDGETS for policy in p4.POLICIES},
            "R4_COMPARISON_SET_CHANGED", name)
    row = next(r for r in comparisons if r["budget"] == budget and r["policy"] == "ela_knn")
    expected = "FAIL" if name == "F" else "PASS"
    require(science["official_result"] == item["gate2"] == statistics["gate2"] == p4.UNKNOWN
            and item["gate1"] == reference["gate1"] == "PASS"
            and row["n_complete"] == metrics["r4_instance_pairs"]
            and row["delta_nr_exact"] == metrics["mean_improvement_exact"]
            and row["ratio_of_sums_exact"] == metrics["ratio_of_sums_exact"]
            and all(row[key] == reference[key] == item[key] == expected
                    for key in ("gate2_simulated_raw", "gate2_simulated_holm")),
            "R4_CONTROL_CHANGED", f"{name}|{budget}")
    return {"gate1": item["gate1"], "gate2": item["gate2"],
            **{key: row[key] for key in ("gate2_simulated_raw", "gate2_simulated_holm",
                                         "p_raw_exact", "p_holm_exact")}}


def decisions(name, comparisons, indexed, predictions):
    """Join saved outcomes only after every held-out prediction has been made."""
    with predictions.open(encoding="utf-8", newline="") as stream:
        expected = {r["decision_key"]: r for r in csv.DictReader(stream) if r["policy"] == "ela_knn"}
    require(len(comparisons) == len(expected) == 720, "R3_REFERENCE_COVERAGE_INVALID", name)
    for result in comparisons:
        key = result["decision_key"]
        reference = expected.pop(key)
        instance, budget, seed = result["instance_id"], result["budget"], result["seed"]
        require(result["match"] and result["fold_id"] == reference["fold_id"]
                and p4._decode(reference["evidence"])["profile_key"] == [instance, budget, seed],
                "R3_PREDICTIONS_MISMATCH", key)
        sources = p6.source_group(indexed, instance, budget, seed)
        runs = {s["row"]["solver_id"]: s["row"] for s in sources}
        # Only the stored synthetic solver costs can be checked. These do not
        # establish total cost, configuration equivalence or outcomes for P5.
        require(len({(r["objective_evaluations_charged_total"], r["elapsed_wall_seconds"])
                     for r in runs.values()}) == 1, "FIXTURE_COST_MISMATCH", key)
        chosen = runs.get(result["actual_solver_id"])
        if chosen:
            require(chosen["run_key"] == reference["run_key"] and chosen["run_status"] == reference["run_status"]
                    and Fraction(str(chosen["normalized_regret"])) == Fraction(reference["normalized_regret"]),
                    "R3_OUTCOME_MISMATCH", key)
        yield {"fixture": name, "data_kind": SCOPE["data_kind"], "family": reference["test_family"],
               **{k: result[k] for k in p6.COMPARISON_FIELDS if k not in ("expected_evidence", "actual_evidence")},
               "reason": reference["reason"], "evidence_sha256": p4._hash_text(result["actual_evidence"]),
               "run_key": reference["run_key"], "run_status": reference["run_status"],
               "normalized_regret": reference["normalized_regret"], "p5_exclusion": NO_PAIR,
               "stored_charged_fe": reference["charged_fe"], "stored_wall_seconds": reference["elapsed_wall_seconds"]}


def metrics(name, rows, group):
    """P4 seed groups have exactly ten rows per instance, all weighted equally."""
    selected = [r for r in rows if r["status"] == "SELECTED"]
    count = len(rows)
    require(count == group["expected_decisions"] == group["instances"] * len(p4.SEEDS)
            and len(selected) == group["selected_decisions"] == group["complete_pairs"] * len(p4.SEEDS)
            and selected and str(mean(Fraction(r["normalized_regret"]) for r in selected))
            == group["mean_policy_nr_exact"], "P4_GROUP_MISMATCH", name)
    return {"fixture": name, "data_kind": SCOPE["data_kind"], "budget": group["budget"],
            "total": count, "eligible": count, "recommended": len(selected), "abstained": count - len(selected),
            "failed": sum(r["run_status"] != "completed" for r in selected),
            "coverage": len(selected) / count, "exact_r3_matches": sum(r["match"] for r in rows),
            "r4_instance_pairs": group["complete_pairs"],
            **{key: group[key] for key in ("mean_policy_nr_exact", "mean_sbs_nr_exact", "mean_vbs_nr_exact",
                                           "mean_improvement_exact", "ratio_of_sums_exact")},
            "p5_comparable_pairs": 0, "p5_unpaired": count, "p5_delta_nr": None, "p5_status": p4.UNKNOWN}


def probe_overlap(fold, identities):
    """Give one test instance a training math hash while keeping its name and family."""
    train, test = fold["train_ids"][0], fold["test_ids"][0]
    changed = dict(identities)
    changed[test] = (identities[train][0], *identities[test][1:])
    try:
        p6.check_fold(fold, changed)
    except p6.IntakeError as exc:
        if exc.code != "TRAIN_TEST_LEAKAGE":
            raise
        return {"fold_id": fold["fold_id"], "train_id": train, "test_id": test, "rejected": exc.code}
    raise p6.IntakeError("EQUIVALENT_TEST_PROBLEM_ACCEPTED", fold["fold_id"])


def replay(fixtures, name):
    paths, context, bindings = bind_inputs(fixtures, name)
    root = P4 / f"p4-{name}" / "analysis"
    folds = p4._load_json(root / "policy_folds.json")["folds"]
    profile_path = context["plan"]["settings"]["ela_path"]
    indexed, identities = p6.indexed_rows(paths["matrix"], profile_path)
    index = p6.canonical_training_index(paths["matrix"], bindings["source_inputs"]["matrix"], folds,
                                        context["budgets"], profile_path)
    prior = p6.read_index(P6 / f"synthetic-{name}/synthetic_index.csv")
    require(len(prior) == len(index), "SYNTHETIC_INDEX_SIZE_MISMATCH", name)
    p6.validate_training_index(prior, index, [])
    training, comparisons, leakage = p6.compare_r3(folds, indexed, identities, root / "predictions.csv",
                                                    context["budgets"], probe_leakage=True)
    leakage["equivalent_problem_probes"] = [probe_overlap(fold, identities) for fold in folds]
    records = list(decisions(name, comparisons, indexed, root / "predictions.csv"))
    groups = {(g["budget"], g["group_type"], g["group"]): g
              for g in p4._load_json(root / "policy_summary.json")["groups"] if g["policy"] == "ela_knn"}
    statistics = p4._load_json(root / "statistics.json")
    by_fold, budgets = [], []
    for fold in training:
        rows = [r for r in records if r["fold_id"] == fold["fold_id"]]
        group = groups[fold["budget"], "family", fold["test_family"]]
        by_fold.append({"fold_id": fold["fold_id"], "family": fold["test_family"],
                        "train_instances": len(fold["train_ids"]), "test_instances": len(fold["test_ids"]),
                        "training_sha256": p6.canonical_hash([fold["training_profiles"], fold["training_means_exact"]]),
                        **metrics(name, rows, group)})
    for budget in p4.BUDGETS:
        rows = [r for r in records if r["budget"] == budget]
        result = metrics(name, rows, groups[budget, "budget", "all"])
        result.update(gate_results(name, budget, context["science"], statistics, result))
        budgets.append(result)
    require(bindings == bind_inputs(fixtures, name)[2], "INPUT_CHANGED_DURING_REPLAY", name)
    bindings["synthetic_index_references"] = len(index)
    return bindings, records, by_fold, budgets, leakage


def run(fixtures, output):
    sources, probes = {}, {}
    decisions_out, folds, budgets = [], [], []
    for name in FIXTURES:
        sources[name], rows, groups, totals, probes[name] = replay(fixtures, name)
        decisions_out.extend(rows)
        folds.extend(groups)
        budgets.extend(totals)
    exclusions = [{"fixture": r["fixture"], "fold_id": r["fold_id"], "budget": r["budget"],
                   "scope": "p5_comparison", "excluded_decisions": r["p5_unpaired"], "reason": NO_PAIR}
                  for r in folds]
    manifest = {"schema_version": "solverscout.p10.synthetic_inputs/1", **SCOPE,
                "purpose": "P10-04/05 fixed software controls only", "analyzer_commit": p4.ANALYZER_SHA,
                "source_roles": p6.INPUT_NAMES, "fixtures": sources,
                "code": p4._fingerprints({path: p4.PRODUCT_ROOT / path for path in
                    ("scripts/p10_replay.py", "scripts/p6_selector_training.py",
                     "scripts/p4_selection_evaluation.py", "src/p_mc_optimizer/selector/knn.py")})}
    output.mkdir(parents=True, exist_ok=False)
    p4._write_json(output / "input_manifest.json", manifest)
    p4._write_json(output / "leakage_control.json", probes)
    for file, rows in (("decisions", decisions_out), ("folds", folds), ("budgets", budgets), ("exclusions", exclusions)):
        with (output / f"{file}.csv").open("x", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=tuple(rows[0]), lineterminator="\n")
            writer.writeheader()
            writer.writerows(rows)
    summary = {"schema_version": "solverscout.p10.synthetic_replay/1", **SCOPE, "software": "PASS",
               "fixtures": {name: {"decisions": sum(r["total"] for r in budgets if r["fixture"] == name),
                                   "exact_r3_matches": sum(r["exact_r3_matches"] for r in budgets if r["fixture"] == name)}
                            for name in FIXTURES},
               "budgets": budgets, "p5_exclusion": NO_PAIR,
               "definitions": {
                   "eligible": "Held-out synthetic R3 decisions in Gate 1 passing budgets with validated source groups.",
                   "coverage": "Recommended / eligible. Failed counts non-completed selected runs, retaining numeric NR.",
                   "r4_instance_pairs": "P4 synthetic instances after ten seeds. SBS is training-only. VBS is hindsight only.",
                   "mean_improvement_exact": "P4 mean SBS NR minus mean ela_knn NR across synthetic instances.",
                   "gate2_simulated": "Verified from frozen P4/R4 outputs, with six planned Holm comparisons.",
                   "p5_comparable_pairs": "No product pair can be inferred from equal recorded synthetic FE and wall time."},
               "files": {p.name: p4._fingerprint(p) for p in sorted(output.iterdir())}}
    p4._write_json(output / "summary.json", summary)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixtures-dir", type=Path, required=True, help="Parent of E2/input and F/input")
    parser.add_argument("--output-dir", type=Path, required=True, help="Fresh directory outside inputs and checkout")
    args = parser.parse_args(argv)
    try:
        output = args.output_dir.resolve()
        fixtures = args.fixtures_dir.resolve()
        require(not args.output_dir.is_symlink() and not output.exists()
                and fixtures not in output.parents and p4.PRODUCT_ROOT not in output.parents,
                "OUTPUT_NOT_FRESH", "Use a fresh external directory")
        run(fixtures, output)
    except (ValueError, KeyError, TypeError, OSError, ArithmeticError, csv.Error) as exc:
        print(getattr(exc, "code", "SYNTHETIC_REPLAY_INVALID"), file=sys.stderr)
        return 2
    print("SYNTHETIC_REPLAY_COMPLETE")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
