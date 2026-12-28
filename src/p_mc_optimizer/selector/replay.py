"""Offline, synthetic-only P10 checks. No filesystem, product model or execution path.

One query is a pre-solve (instance, seed) with already admitted P5 cards. One
fold holds out a family at a single budget. Scores are descriptive, per decision,
not the P4 instance-level SBS/VBS pairs, Gate tests or an activation decision.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from copy import deepcopy
from fractions import Fraction

from p_mc_optimizer.catalog.configuration import digest

from .product import (POLICY_SHA256, SelectorError, _regret, features_valid, option_identity,
                      positive_int, positive_number, score_product, sha256_valid, source_ref_valid,
                      valid_option, valid_scope, validate_groups)

KIND = "synthetic_contract_fixture"
P6_EXAMPLE_SHA256 = "3d2401bde9698dd477b0b97385c4946bb909cb12592de4fe4ec099009de6318d"
QUERY_FIELDS = {"decision_ref", "instance_id", "problem_math_hash", "family", "seed", "scope",
                "features", "eligible", "p5"}
METRICS = ("selector_nr", "p5_nr", "delta_vs_p5")


def _check_query(query):
    if (not isinstance(query, dict) or query.keys() != QUERY_FIELDS
            or not all(source_ref_valid(query[k]) for k in ("instance_id", "decision_ref", "family"))
            or not sha256_valid(query["problem_math_hash"]) or not valid_scope(query["scope"])
            or not features_valid(query["features"]) or type(query["seed"]) is not int
            or not 0 <= query["seed"] < 2**32 or not isinstance(query["eligible"], list)
            or not all(valid_option(option) for option in query["eligible"])):
        raise SelectorError("QUERY_EVIDENCE_INVALID")
    if len({option_identity(o) for o in query["eligible"]}) != len(query["eligible"]):
        raise SelectorError("ROUTING_OPTION_IDENTITY_CONFLICT")
    if query["p5"] is not None and (not valid_option(query["p5"])
                                     or digest(query["p5"]) not in map(digest, query["eligible"])):
        raise SelectorError("P5_OPTION_NOT_ELIGIBLE")


def predict_fold(fold):
    """Use only the training groups and pre-solve queries. Reject overlaps before fitting."""
    if (not isinstance(fold, dict) or fold.get("data_kind") != KIND
            or fold.keys() != {"data_kind", "training", "queries"}
            or not isinstance(fold["queries"], list) or not fold["queries"]
            or not isinstance(fold["training"], list)
            or not all(isinstance(g, dict) and source_ref_valid(g.get("family")) for g in fold["training"])):
        raise SelectorError("SYNTHETIC_FOLD_REQUIRED")
    groups = [{k: v for k, v in g.items() if k != "family"} for g in fold["training"]]
    if groups:
        validate_groups(groups)
    queries = fold["queries"]
    for query in queries:
        _check_query(query)
    family, budget = queries[0]["family"], queries[0]["scope"]["total_fe"]
    if (any(q["family"] != family or q["scope"]["total_fe"] != budget for q in queries)
            or any(g["scope"]["total_fe"] != budget for g in groups)):
        raise SelectorError("INVALID_LOFO_MEMBERSHIP")
    for field in ("family", "instance_id", "problem_math_hash"):
        train = [g[field] for g in fold["training"]]
        if set(train).intersection(q[field] for q in queries):
            raise SelectorError("TRAIN_TEST_LEAKAGE")
        if field != "family" and len(set(train)) != len(train):
            raise SelectorError("DUPLICATE_TRAINING_PROBLEM")
    by_instance, by_hash, seen, refs = {}, {}, set(), set()
    for query in queries:
        instance, math_hash = query["instance_id"], query["problem_math_hash"]
        key = (instance, query["seed"])
        if (key in seen or query["decision_ref"] in refs
                or by_instance.setdefault(instance, math_hash) != math_hash
                or by_hash.setdefault(math_hash, instance) != instance):
            raise SelectorError("DUPLICATE_OR_INCONSISTENT_TEST_PROBLEM")
        seen.add(key)
        refs.add(query["decision_ref"])

    training_hash = digest(sorted(fold["training"], key=lambda g: g["instance_id"]))
    decisions = []
    for query in sorted(queries, key=lambda q: q["decision_ref"]):
        cards = query["eligible"]
        if groups:
            result = score_product(groups, cards, query["scope"], query["features"], query["problem_math_hash"])
        else:
            result = {"status": "ABSTAINED", "reason_code": "INSUFFICIENT_INDEPENDENT_NEIGHBORS",
                      "recommendation": None, "ranking": [], "ties": [], "neighbors": [], "options": []}
        decision = {"query": deepcopy(query), "training_sha256": training_hash,
                    "policy_sha256": POLICY_SHA256, "applied": False, **result}
        decisions.append(decision | {"decision_sha256": digest(decision)})
    return decisions


def _outcome(row, query, expected):
    """Validate a role's exact run binding, end-to-end charged cost and supplied P4 NR."""
    if row is None:
        return None, "MISSING_OUTCOME"
    scope = query["scope"]
    if (row.get("query_sha256") != digest(query) or row.get("problem_math_hash") != query["problem_math_hash"]
            or type(row.get("seed")) is not int
            or row["seed"] != query["seed"] or not valid_scope(row.get("scope")) or row["scope"] != scope
            or not valid_option(row.get("product_option")) or digest(row["product_option"]) != digest(expected)):
        return None, "RUN_BINDING_MISMATCH"
    fe, seconds = row.get("charged_fe"), row.get("elapsed_seconds")
    if (not positive_int(fe) or not scope["profile_fe"] < fe <= scope["total_fe"]
            or not positive_number(seconds)
            or not scope["total_seconds"] - scope["remaining_seconds"] <= seconds <= scope["total_seconds"]):
        return None, "INVALID_COST"
    if row.get("run_status") == "cancelled":
        return None, "CANCELLED"
    try:
        # Keep numeric failures, negative NR and NR > 1 just as P4/P6 do.
        nr = _regret(row)
    except (SelectorError, TypeError, KeyError):
        return None, "INVALID_NORMALIZED_REGRET"
    if nr is None:
        return None, "NO_OBJECTIVE_VALUE"
    if row.get("independently_verified") is not True:
        return None, "UNVERIFIED_RESULT"
    return nr, None


def _compare(decision, outcomes):
    query = decision["query"]
    chosen = decision["recommendation"]
    result = {"decision_ref": query["decision_ref"], "decision_sha256": decision["decision_sha256"],
              "budget": query["scope"]["total_fe"], "family": query["family"],
              "eligible": len(query["eligible"]) >= 2, "recommended": chosen is not None,
              "failed": False,
              "source_refs": {role: row["source_ref"] for role, row in outcomes.items()},
              **dict.fromkeys(METRICS)}
    selector = next((o for o in query["eligible"] if option_identity(o) == option_identity(chosen)), None)
    scores = {}
    reason = decision["reason_code"] or ("MISSING_P5_CHOICE" if query["p5"] is None else None)
    for role, card in (("selector", selector), ("p5", query["p5"])):
        if card is None:
            continue
        row = outcomes.get(role)
        scores[role], error = _outcome(row, query, card)
        if row and error != "RUN_BINDING_MISMATCH" and row.get("run_status") in ("failed", "timed_out"):
            result["failed"] = True
        if error and not reason:
            reason = f"{role.upper()}_{error}"
    if reason:
        return result | {"reason_code": reason}
    left, right = outcomes["selector"], outcomes["p5"]
    if (not sha256_valid(left.get("normalization_sha256"))
            or left["normalization_sha256"] != right.get("normalization_sha256")):
        return result | {"reason_code": "NORMALIZATION_NOT_COMPARABLE"}
    if any(left[k] != right[k] for k in ("charged_fe", "elapsed_seconds")):
        return result | {"reason_code": "UNEQUAL_CHARGED_COST"}
    return result | {"reason_code": None, "charged_fe": left["charged_fe"], "elapsed_seconds": left["elapsed_seconds"],
                     "normalization_sha256": left["normalization_sha256"],
                     "selector_nr": str(scores["selector"]), "p5_nr": str(scores["p5"]),
                     "delta_vs_p5": str(scores["selector"] - scores["p5"])}


def _coverage(comparisons):
    buckets = defaultdict(list)
    for row in comparisons:
        buckets[row["budget"], row["family"]].append(row)
    for (budget, family), rows in sorted(buckets.items()):
        paired = [r for r in rows if r["reason_code"] is None]
        counts = {field: sum(row[field] for row in rows) for field in ("eligible", "recommended", "failed")}
        means = {f"mean_{metric}": str(sum(Fraction(r[metric]) for r in paired) / len(paired)) if paired else None
                 for metric in METRICS}
        yield {"budget": budget, "family": family, "total": len(rows), **counts,
               "coverage": counts["recommended"] / counts["eligible"] if counts["eligible"] else None,
               "abstained": len(rows) - counts["recommended"], "paired": len(paired),
               "unpaired": len(rows) - len(paired), **means,
               "excluded_reasons": dict(Counter(r["reason_code"] for r in rows if r["reason_code"]))}


def replay(folds, outcomes):
    """Freeze all decisions first. Never choose between duplicate results or infer an unrun option."""
    decisions, by_ref, training_refs = [], {}, {}
    instances, hashes, held_out = {}, {}, set()
    for fold in folds:
        predictions = predict_fold(fold)
        query = predictions[0]["query"]
        key = (query["scope"]["total_fe"], query["family"])
        if key in held_out:
            raise SelectorError("DUPLICATE_FOLD")
        held_out.add(key)
        for item in fold["training"] + fold["queries"]:
            name, identifier = item["instance_id"], item["problem_math_hash"]
            identity = (identifier, item["family"], item["scope"]["dimension"])
            if instances.setdefault(name, identity) != identity or hashes.setdefault(identifier, name) != name:
                raise SelectorError("INCONSISTENT_PROBLEM_IDENTITY")
        refs = [r["source_ref"] for g in fold["training"] for o in g["options"] for r in o["outcomes"]]
        if len(set(refs)) != len(refs):
            raise SelectorError("DUPLICATE_TRAINING_SOURCE")
        training_sources = set(refs)
        for prediction in predictions:
            ref = prediction["query"]["decision_ref"]
            if ref in by_ref:
                raise SelectorError("DUPLICATE_DECISION")
            by_ref[ref], training_refs[ref] = {}, training_sources
        decisions.extend(predictions)
    sources = set()
    for row in outcomes:
        if (not isinstance(row, dict) or row.get("data_kind") != KIND
                or not source_ref_valid(row.get("decision_ref")) or row["decision_ref"] not in by_ref
                or row.get("role") not in ("selector", "p5") or not source_ref_valid(row.get("source_ref"))):
            raise SelectorError("UNKNOWN_HELD_OUT_RESULT")
        pair = by_ref[row["decision_ref"]]
        if row["source_ref"] in training_refs[row["decision_ref"]]:
            raise SelectorError("TRAIN_TEST_LEAKAGE")
        if row["role"] in pair or row["source_ref"] in sources:
            raise SelectorError("DUPLICATE_HELD_OUT_RESULT")
        pair[row["role"]] = row
        sources.add(row["source_ref"])
    comparisons = [_compare(d, by_ref[d["query"]["decision_ref"]]) for d in decisions]
    return {"schema_version": "selector_replay.v1", "data_kind": KIND, "policy_sha256": POLICY_SHA256,
            "data_permission": "SYNTHETIC_TEST_ONLY", "training_allowed": False, "product_loadable": False,
            "scientific_result": "NOT_EVALUATED", "activation": "BLOCKED",
            "decisions": decisions, "comparisons": comparisons, "coverage": list(_coverage(comparisons))}


def synthetic_fixture(example):
    """Pin the published P6 toy example. All test rows and costs below are invented controls."""
    if digest(example) != P6_EXAMPLE_SHA256:
        raise SelectorError("P6_EXAMPLE_CHANGED")
    groups = [deepcopy(g) | {"family": "toy-train"} for g in example["input_groups"]]
    cards = [o["product_option"] for o in groups[0]["options"]]
    de, pso, _ = cards
    queries, outcomes = [], []
    for seed in range(1405, 1411):
        ref = f"toy-{seed}"
        common = {"decision_ref": ref, "problem_math_hash": "9" * 64, "scope": groups[0]["scope"], "seed": seed}
        queries.append(deepcopy(common | {"instance_id": "instance-9", "family": "toy-test",
                                          "features": example["feature_query"], "p5": pso,
                                          "eligible": [pso] if seed == 1410 else cards}))
        for role, option, nr in (("selector", de, "1/10" if seed == 1405 else "2/5"), ("p5", pso, "1/4")):
            if role == "selector" and seed in (1407, 1410):
                continue
            failed = role == "selector" and seed == 1409
            outcomes.append(deepcopy(common | {
                "data_kind": KIND, "query_sha256": digest(queries[-1]), "source_ref": f"{ref}|{role}",
                "role": role, "product_option": option,
                "run_status": "failed" if failed else "completed", "independently_verified": not failed,
                "normalization_sha256": digest("toy-normalization"), "normalized_regret": None if failed else nr,
                "normalization_error": "no_objective_value" if failed else None, "elapsed_seconds": 200,
                "charged_fe": 9999 if role == "selector" and seed == 1408 else 10000,
            }))
    return {"data_kind": KIND, "training": groups, "queries": queries}, outcomes


def synthetic_report(example):
    """Produce the reproducible P10-04/P10-06 controls without any real observations."""
    fold, outcomes = synthetic_fixture(example)
    report = replay([fold], outcomes)
    changed = deepcopy(outcomes)
    changed[0]["normalized_regret"] = "999"
    after = replay([fold], changed)
    before, again = report["decisions"][0], after["decisions"][0]
    overlap = deepcopy(fold)
    overlap["training"][0]["problem_math_hash"] = fold["queries"][0]["problem_math_hash"]
    try:
        predict_fold(overlap)
    except SelectorError as exc:
        if exc.code != "TRAIN_TEST_LEAKAGE":
            raise
    else:
        raise SelectorError("EQUIVALENT_PROBLEM_ACCEPTED")
    report["p6_example_sha256"] = P6_EXAMPLE_SHA256
    report["fixture_sha256"] = digest([fold, outcomes])
    report["leakage_control"] = {
        "training_sha256_before": before["training_sha256"], "training_sha256_after": again["training_sha256"],
        "decision_sha256_before": before["decision_sha256"], "decision_sha256_after": again["decision_sha256"],
        "unchanged": report["decisions"] == after["decisions"], "equivalent_problem_rejected": True,
        "changed_held_out_score": report["comparisons"][0]["selector_nr"] != after["comparisons"][0]["selector_nr"],
    }
    two = predict_fold(fold | {"training": fold["training"][:2], "queries": fold["queries"][:1]})[0]
    report["controls"] = {"two_neighbors": two["reason_code"], "one_option": report["decisions"][-1]["reason_code"],
                          "ranking": [{"solver_id": o["solver_id"], "score_exact": o["score_exact"]} for o in before["ranking"]]}
    return report
