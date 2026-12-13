"""Paired offline inference from the current R2 and R3 evidence."""

from __future__ import annotations

from collections import Counter
from fractions import Fraction
from hashlib import sha256
from itertools import groupby, product
from statistics import median

if __package__:
    from .baseline_metrics import BUDGETS, DIMENSIONS, FAMILIES, SEEDS, SOLVERS
    from .offline_policies import POLICIES
else:
    from baseline_metrics import BUDGETS, DIMENSIONS, FAMILIES, SEEDS, SOLVERS
    from offline_policies import POLICIES


PLANNED_COMPARISONS = len(BUDGETS) * len(POLICIES)
MIN_PAIRS = 30
MIN_GAIN = Fraction(3, 10)
SIGNIFICANCE = Fraction(1, 20)
BOOTSTRAP_REQUESTED = 10_000
BOOTSTRAP_SEED = 1405


class BootstrapEnvironmentError(ImportError):
    """NumPy is unavailable in the project environment."""


def _bootstrap_numpy():
    try:
        import numpy
    except (ImportError, OSError) as exc:
        raise BootstrapEnvironmentError("NumPy is required for paired bootstrap statistics.") from exc
    return numpy


class EvidenceError(ValueError):
    """A contradiction in the current in-memory R2 or R3 results."""

    def __init__(self, reason, detail):
        self.reason = reason
        super().__init__(detail)


def _require(condition, reason, detail):
    if not condition:
        raise EvidenceError(reason, detail)


def _mean(values):
    return sum(values, Fraction()) / len(values) if values else None


def wilcoxon(differences):
    """Exact conditional two-sided signed-rank test, omitting zeros from ranks."""
    differences = [Fraction(str(value)) for value in differences]
    ranked = sorted((abs(value), i) for i, value in enumerate(differences) if value)
    ranks2 = [None] * len(differences)
    start = 1
    for _, tied in groupby(ranked, key=lambda item: item[0]):
        indices = [index for _, index in tied]
        end = start + len(indices) - 1
        for index in indices:
            ranks2[index] = start + end
        start = end + 1

    nonzero_ranks = [rank for rank in ranks2 if rank is not None]
    total = sum(nonzero_ranks)
    observed = sum(rank for value, rank in zip(differences, ranks2, strict=True) if value > 0)
    w_plus, w_minus = Fraction(observed, 2), Fraction(total - observed, 2)
    count = len(nonzero_ranks)
    if total != count * (count + 1):
        raise ArithmeticError("The signed ranks do not conserve the total rank mass.")

    counts = [1] + [0] * total
    for rank in nonzero_ranks:
        for subtotal in range(total, rank - 1, -1):
            counts[subtotal] += counts[subtotal - rank]
    combinations = sum(counts)
    if combinations != 2**count:
        raise ArithmeticError("The signed-rank distribution does not conserve sign assignments.")
    tail = min(sum(counts[:observed + 1]), sum(counts[observed:]))
    p_raw = min(Fraction(1), Fraction(2 * tail, combinations)) if differences else None
    reason = None if count else ("ALL_DIFFERENCES_ZERO" if differences else "NO_COMPLETE_PAIRS")
    return {
        "w_plus": w_plus, "w_minus": w_minus, "t": min(w_plus, w_minus), "p_raw": p_raw,
        "n_nonzero": count, "n_zero_diff": len(differences) - count, "reason": reason, "ranks2": ranks2,
    }


def holm(p_values):
    """Adjust available p values within the fixed family of six planned tests."""
    result = dict.fromkeys(p_values)
    available = sorted(
        ((Fraction(str(value)), budget, policy) for (budget, policy), value in p_values.items() if value is not None),
        key=lambda item: (item[0], int(item[1]), POLICIES.index(item[2])),
    )
    running = Fraction()
    for index, (value, budget, policy) in enumerate(available):
        running = max(running, (PLANNED_COMPARISONS - index) * value)
        result[budget, policy] = min(Fraction(1), running)
    return result


def gate(n_complete, ratio_of_sums, delta_nr, w_plus, w_minus, p, *, eligible=True):
    """Evaluate the proposed Gate 2 checks independently of Full matrix coverage."""
    ratio = Fraction(str(ratio_of_sums)) if ratio_of_sums is not None else None
    delta = Fraction(str(delta_nr)) if delta_nr is not None else None
    probability = Fraction(str(p)) if p is not None else None
    conditions = {
        "eligible": eligible,
        "enough_pairs": n_complete >= MIN_PAIRS,
        "meaningful_gain": ratio is not None and ratio >= MIN_GAIN,
        "right_direction": delta is not None and delta > 0 and w_plus is not None and w_minus is not None
                           and Fraction(str(w_plus)) > Fraction(str(w_minus)),
        "significant": probability is not None and probability < SIGNIFICANCE,
    }
    reason_codes = {
        "eligible": "INELIGIBLE_POLICY",
        "enough_pairs": "INSUFFICIENT_COMPLETE_PAIRS",
        "meaningful_gain": "GAP_CLOSURE_UNDEFINED" if ratio is None else "INSUFFICIENT_GAP_CLOSURE",
        "right_direction": "NO_POSITIVE_DIRECTION",
        "significant": "P_VALUE_UNAVAILABLE" if probability is None else "NOT_SIGNIFICANT",
    }
    reasons = [reason_codes[name] for name, passed in conditions.items() if not passed]
    return {"status": ("FAIL" if reasons else "PASS") if eligible else "NOT_EVALUABLE",
            "conditions": conditions, "reasons": reasons}


def _keyed(records, fields):
    indexed = {}
    for record in records:
        key = tuple(record[field] for field in fields)
        _require(key not in indexed, "DUPLICATE_EVIDENCE_KEY", f"Duplicate {fields} key {key!r}.")
        indexed[key] = record
    return indexed


def _budget_records(records, budget):
    return [row for row in records if row["budget"] == budget]


def _fold_members(folds, baselines):
    test_by_family = _keyed(folds, ("test_family",))
    _require(test_by_family.keys() == set(product(FAMILIES)), "FOLD_MISMATCH", "Missing or unknown R2 folds.")
    population = {row["instance_id"] for row in baselines.values()}
    for (family,), fold in test_by_family.items():
        members = {instance for (instance,), row in baselines.items() if row["family"] == family}
        _require(len(members) == 9 and len(fold["test_ids"]) == 9 and set(fold["test_ids"]) == members
                 and len(fold["train_ids"]) == 27 and set(fold["train_ids"]) == population - members,
                 "FOLD_MISMATCH", f"R2 fold for {family} must hold out exactly its nine instances.")
    return test_by_family


def _exact(record, field):
    value = record[f"{field}_exact"]
    _require(value is None or isinstance(value, str), "INVALID_EXACT_VALUE", f"{field} needs an exact fraction.")
    try:
        return Fraction(value) if value is not None else None
    except (ValueError, ZeroDivisionError) as exc:
        raise EvidenceError("INVALID_EXACT_VALUE", f"Invalid exact fraction for {field}: {value!r}.") from exc


def _selected_outcomes(predictions, key, record):
    budget, policy, instance = key
    expected_keys = {f"{instance}|{budget}|{seed}|{policy}" for seed in SEEDS}
    keys = record["decision_keys"]
    _require(len(keys) == len(SEEDS) and set(keys) == expected_keys,
              "DECISION_KEY_MISMATCH", f"Expected all ten distinct decision keys for {key!r}.")
    outcomes = []
    for seed in SEEDS:
        decision_key = f"{instance}|{budget}|{seed}|{policy}"
        decision = predictions[decision_key,]
        identity = (decision["budget"], decision["policy"], decision["instance_id"], decision["seed"],
                    decision["fold_id"], decision["test_family"], decision["dimension"])
        _require(identity == (*key, seed, record["fold_id"], record["family"], record["dimension"]),
                 "DECISION_KEY_MISMATCH", f"Decision identity does not match {decision_key}.")
        solver = decision["solver_id"]
        value = decision["normalized_regret"]
        if solver is not None:
            _require(solver in SOLVERS and decision["run_key"] == f"{instance}|{solver}|{budget}|{seed}"
                     and value is not None and decision["status"] == "SELECTED",
                     "RUN_KEY_MISMATCH", f"Selected run does not match {decision_key}.")
            outcomes.append(Fraction(str(value)))
        else:
            _require(decision["run_key"] is None and value is None and decision["status"] == "NOT_EVALUABLE",
                     "RUN_KEY_MISMATCH", f"Unselected decision {decision_key} contains a run outcome.")
    return outcomes


def _build_pair(record, base, fold, predictions):
    budget, policy, instance = (record[field] for field in ("budget", "policy", "instance_id"))
    key = (budget, policy, instance)
    _require(base["family"] == record["family"] and base["dimension"] == record["dimension"]
              and record["fold_id"] == f"{budget}|{base['family']}",
              "FOLD_MISMATCH", f"Pair {key!r} does not match its R2 held-out family and fold.")
    _require(record["sbs_solver"] == base["sbs_solver"] == fold["sbs_solver"]
              and record["vbs_solver"] == base["vbs_solver"] and base["seeds"] == list(SEEDS),
              "BASELINE_MISMATCH", f"Pair {key!r} uses different baseline solvers or seeds from R2.")
    outcomes = _selected_outcomes(predictions, key, record)
    complete = len(outcomes) == len(SEEDS)
    _require(record["valid_seeds"] == len(outcomes)
              and record["status"] == ("EVALUATED" if complete else "NOT_EVALUABLE"),
              "PAIR_COVERAGE_MISMATCH", f"Pair coverage does not match its decisions for {key!r}.")

    s, v, p = (_exact(record, field) for field in ("sbs_nr", "vbs_nr", "policy_nr"))
    _require(s is not None and v is not None, "BASELINE_MISMATCH", f"Pair {key!r} has no baseline NR.")
    g = s - v
    _require(g >= 0, "NEGATIVE_GAP", f"R2 SBS/VBS gap is negative for {key!r}.")
    _require((float(s), float(v), float(g)) == (base["sbs_nr"], base["vbs_nr"], base["gap"]),
              "BASELINE_MISMATCH", f"Exact pair {key!r} does not match the numeric R2 baseline.")
    d = s - p if p is not None else None
    ratio = d / g if d is not None and g else None
    expected = {"policy_nr": _mean(outcomes) if complete else None, "gap": g,
                "improvement": d, "gap_closed": ratio}
    wrong = [field for field, value in expected.items() if _exact(record, field) != value]
    if record["zero_gap"] != (g == 0):
        wrong.append("zero_gap")
    _require(not wrong, "PAIR_VALUE_MISMATCH",
              f"R3 fields disagree with baseline or decision evidence for {key!r}: {', '.join(wrong)}.")

    reason = record["reason"] if not complete else ("ZERO_SBS_VBS_GAP" if not g else None)
    sign = None if d is None else ("WIN" if d > 0 else "LOSS" if d < 0 else "TIE")
    return {
        **{field: record[field] for field in ("budget", "policy", "instance_id", "fold_id", "family", "dimension",
                                             "valid_seeds", "sbs_solver", "vbs_solver", "status")},
        "decision_keys": [f"{instance}|{budget}|{seed}|{policy}" for seed in SEEDS],
        "sbs_nr": s, "vbs_nr": v, "policy_nr": p, "d": d, "g": g, "gap_closed": ratio,
        "reason": reason, "sign": sign, "rank2": None,
        "rank_exclusion_reason": "MISSING_POLICY_DECISION" if d is None else "ZERO_DIFFERENCE" if not d else None,
    }


def build_pairs(policies, r2_folds, r2_baselines, budget):
    """Join and validate pairs by identity; return each policy in canonical cell order."""
    baselines = _keyed(_budget_records(r2_baselines, budget), ("instance_id",))
    pairs = _keyed(_budget_records(policies["instances"], budget), ("policy", "instance_id"))
    predictions = _keyed(_budget_records(policies["predictions"], budget), ("decision_key",))
    cells = Counter((row["family"], row["dimension"]) for row in baselines.values())
    _require(cells == dict.fromkeys(product(FAMILIES, DIMENSIONS), 3), "PAIR_COVERAGE_MISMATCH",
              f"Budget {budget} must have 36 R2 instances in 12 equal cells.")
    folds = _fold_members(_budget_records(r2_folds, budget), baselines)
    instance_ids = sorted((instance for instance, in baselines), key=lambda instance: (
        FAMILIES.index(baselines[instance,]["family"]), baselines[instance,]["dimension"], instance,
    ))
    expected_pairs = set(product(POLICIES, instance_ids))
    expected_decisions = {(f"{instance}|{budget}|{seed}|{policy}",)
                          for policy, instance in expected_pairs for seed in SEEDS}
    _require(pairs.keys() == expected_pairs and predictions.keys() == expected_decisions,
              "PAIR_COVERAGE_MISMATCH", f"Unexpected or missing R3 pair or decision keys in budget {budget}.")

    result = []
    exact_baselines = {}
    for policy, instance in product(POLICIES, instance_ids):
        base = baselines[instance,]
        pair = _build_pair(pairs[policy, instance], base, folds[base["family"],], predictions)
        values = (pair["sbs_nr"], pair["vbs_nr"])
        _require(exact_baselines.setdefault(instance, values) == values, "BASELINE_MISMATCH",
                  f"R3 policies disagree on the exact SBS or VBS for {instance}.")
        result.append(pair)
    return result


_EFFECT_FIELDS = ("delta_nr", "median_delta_nr", "ratio_of_sums", "mean_defined_ratios")
_P_VALUE_FIELDS = ("w_plus", "w_minus", "t", "p_raw", "p_holm")
_PAIR_FIELDS = ("sbs_nr", "vbs_nr", "policy_nr", "d", "g", "gap_closed")


def _serialized(record, fields):
    exact = {field: record[field] for field in fields}
    return {**record, **{field: float(value) if value is not None else None for field, value in exact.items()},
            **{f"{field}_exact": str(value) if value is not None else None for field, value in exact.items()}}


def _effects(pairs):
    complete = [pair for pair in pairs if pair["d"] is not None]
    totals = len(pairs)
    signs = Counter(pair["sign"] for pair in complete)
    ratios = [pair["gap_closed"] for pair in complete if pair["g"] > 0]
    stats = {
        "status": "EVALUATED" if len(complete) == totals else "NOT_EVALUABLE",
        "reason": None if len(complete) == totals else "MISSING_POLICY_DECISION",
        "n_total": totals, "n_complete": len(complete), "n_nonzero": signs["WIN"] + signs["LOSS"],
        "n_zero_diff": signs["TIE"], "n_zero_gap": sum(not pair["g"] for pair in pairs),
        "n_defined_ratios": len(ratios), "wins": signs["WIN"], "losses": signs["LOSS"], "ties": signs["TIE"],
    }
    if len(complete) != totals:
        return {**stats, **dict.fromkeys(_EFFECT_FIELDS), "ratio_reason": "MISSING_POLICY_DECISION"}
    differences = [pair["d"] for pair in complete]
    total_gap = sum((pair["g"] for pair in complete), Fraction())
    return {
        **stats, "delta_nr": _mean(differences), "median_delta_nr": median(differences),
        "ratio_of_sums": sum(differences, Fraction()) / total_gap if total_gap else None,
        "mean_defined_ratios": _mean(ratios), "ratio_reason": None if total_gap else "ZERO_SBS_VBS_GAP",
    }


def _check_group(stats, upstream):
    context = f"{upstream['budget']}/{upstream['policy']}/{upstream['group']}"
    fields = {
        "n_total": "instances", "n_complete": "complete_pairs", "n_zero_gap": "zero_gap_count",
        "n_defined_ratios": "defined_ratios", "status": "status",
    }
    _require(all(stats[here] == upstream[there] for here, there in fields.items()),
              "GROUP_COVERAGE_MISMATCH", f"R3 coverage does not match joined pairs for {context}.")
    fields = {
        "delta_nr": "mean_improvement", "ratio_of_sums": "ratio_of_sums",
        "mean_defined_ratios": "mean_defined_ratios",
    }
    _require(all(stats[here] == _exact(upstream, there) for here, there in fields.items()),
              "GROUP_VALUE_MISMATCH", f"R3 exact group effects do not match joined pairs for {context}.")
    return stats


def _summarize_budget(policies, r2_folds, r2_baselines, budget, expected_gap, upstream_status):
    pairs = build_pairs(policies, r2_folds, r2_baselines, budget)
    groups = _keyed(_budget_records(policies["groups"], budget), ("policy", "group_type", "group"))
    _require(_mean([pair["g"] for pair in pairs if pair["policy"] == POLICIES[0]]) == expected_gap,
              "BASELINE_MISMATCH", f"R3 exact gaps do not match R2's overall gap for budget {budget}.")

    comparisons, families = [], []
    for policy in POLICIES:
        own = [pair for pair in pairs if pair["policy"] == policy]
        stats = _check_group(_effects(own), groups[policy, "budget", "all"])
        comparisons.append({"budget": budget, "policy": policy, **stats, **dict.fromkeys(_P_VALUE_FIELDS),
                            "detail": None, "wilcoxon_reason": stats["reason"], "bootstrap": None})
        for family in FAMILIES:
            members = [pair for pair in own if pair["family"] == family]
            family_stats = _check_group(_effects(members), groups[policy, "family", family])
            families.append({"budget": budget, "policy": policy, "family": family, **family_stats})
    expected_status = "PARTIAL" if any(row["status"] != "EVALUATED" for row in comparisons) else "EVALUATED"
    _require(upstream_status == expected_status, "GROUP_COVERAGE_MISMATCH",
              f"R3 budget status does not match policy coverage for {budget}.")
    return pairs, comparisons, families


def _authorization(budget, r2_budgets, r3_budgets):
    r2 = r2_budgets.get(str(budget)) or {}
    r3 = r3_budgets.get(str(budget)) or {}
    result = {
        "gate1": r2.get("gate1"), "r2_status": r2.get("status"), "r2_reason": r2.get("reason"),
        "r3_status": r3.get("status"), "r3_reason": r3.get("reason"), "detail": r3.get("detail"),
        "qualified_raw": [], "qualified_holm": [],
    }
    if r2.get("status") == "EVALUATED" and r2.get("gate1") == "PASS":
        if r3.get("status") in {"EVALUATED", "PARTIAL"}:
            return {**result, "status": "AUTHORIZED", "reason": None}
        if r3.get("status") == "NOT_EVALUABLE":
            return {**result, "status": "NOT_EVALUABLE", "reason": r3["reason"]}
    if r2.get("status") == "EVALUATED" and r2.get("gate1") == "FAIL" and r3.get("status") == "SKIPPED_GATE1":
        return {**result, "status": "SKIPPED_GATE1", "reason": r3["reason"]}
    if r2.get("status") in {"NOT_EVALUABLE", "NOT_EVALUATED"} and r3.get("status") == r2["status"]:
        return {**result, "status": r3["status"], "reason": r3["reason"]}

    return {**result, "status": "NOT_EVALUATED", "reason": "UPSTREAM_STATUS_MISMATCH",
            "detail": f"Unexpected R2/R3 authorization states for budget {budget}."}


def shared_indices():
    """Draw one canonical stratified sample plan for all eligible comparisons."""
    np = _bootstrap_numpy()
    cells = [(family, dimension) for family in FAMILIES for dimension in DIMENSIONS]
    rng = np.random.Generator(np.random.PCG64(BOOTSTRAP_SEED))
    draws = rng.integers(0, 3, size=(BOOTSTRAP_REQUESTED, len(cells), 3), dtype=np.int64)
    offsets = 3 * np.arange(len(cells), dtype=np.int64)[None, :, None]
    indices = (draws + offsets).reshape(BOOTSTRAP_REQUESTED, len(cells) * 3)
    digest = sha256(indices.astype("<i8").tobytes(order="C")).hexdigest()
    indices.setflags(write=False)
    return indices, {
        "requested": BOOTSTRAP_REQUESTED,
        "seed": BOOTSTRAP_SEED,
        "generator": "PCG64",
        "numpy_version": np.__version__,
        "indices_sha256": digest,
        "hash_encoding": "little-endian int64 in C order",
        "cell_order": [list(cell) for cell in cells],
        "instances_per_cell": 3,
        "instance_order_within_cell": "instance_id ascending",
        "quantiles": [0.025, 0.975],
        "quantile_method": "linear",
    }


def _interval(np, values, requested):
    valid = len(values)
    invalid = requested - valid
    base = {
        "requested": requested, "valid": valid, "invalid": invalid,
        "invalid_reasons": {"ZERO_SBS_VBS_GAP": invalid} if invalid else {},
    }
    if not valid:
        return {**base, "lower": None, "upper": None, "status": "NOT_EVALUABLE",
                "reason": "NO_DEFINED_RESAMPLES", "flags": []}
    lower, upper = (float(limit) for limit in np.quantile(values, [0.025, 0.975], method="linear"))
    flags = []
    if invalid:
        flags.append("CONDITIONAL_ON_DEFINED")
    if lower == upper:
        flags.append("DEGENERATE")
    return {**base, "lower": lower, "upper": upper, "status": flags[0] if flags else "EVALUATED",
            "reason": "ZERO_SBS_VBS_GAP" if invalid else None, "flags": flags}


def bootstrap_intervals(d, g, indices):
    """Bootstrap the effects of intact instance pairs, using canonical indices supplied by the caller."""
    np = _bootstrap_numpy()
    d, g = tuple(d), tuple(g)
    indices = np.asarray(indices)
    if (len(d) != len(g) or indices.ndim != 2 or not indices.size or indices.dtype.kind not in "iu"
            or indices.min() < 0 or indices.max() >= len(d)):
        raise ValueError("Bootstrap requires aligned differences and gaps and valid resampling indices.")
    if any(gap < 0 for gap in g):
        raise ArithmeticError("Bootstrap received a negative SBS–VBS gap.")

    positive = np.asarray([gap > 0 for gap in g])
    try:
        differences = np.asarray([float(delta) for delta in d], dtype=np.float64)
        gaps = np.asarray([float(gap) for gap in g], dtype=np.float64)
        ratios = np.asarray([float(delta / gap) if gap > 0 else 0.0 for delta, gap in zip(d, g, strict=True)],
                            dtype=np.float64)
        if not all(np.isfinite(values).all() for values in (differences, gaps, ratios)):
            raise ArithmeticError("Bootstrap effects are not representable as finite float64 values.")
        if np.any(positive & (gaps == 0)):
            raise ArithmeticError("A positive bootstrap gap underflowed in float64.")

        sampled_d = differences[indices]
        positive_counts = np.count_nonzero(positive[indices], axis=1)
        defined = positive_counts > 0
        with np.errstate(over="raise", divide="raise", invalid="raise"):
            averaged_d = sampled_d.mean(axis=1)
            defined_indices = indices[defined]
            sums_ratio = sampled_d[defined].sum(axis=1) / gaps[defined_indices].sum(axis=1)
            averaged_ratio = ratios[defined_indices].sum(axis=1) / positive_counts[defined]
            requested = len(indices)
            return {
                "delta_nr": _interval(np, averaged_d, requested),
                "ratio_of_sums": _interval(np, sums_ratio, requested),
                "mean_defined_ratios": _interval(np, averaged_ratio, requested),
            }
    except (FloatingPointError, OverflowError) as exc:
        raise ArithmeticError("Bootstrap calculation exceeded the finite float64 range.") from exc


def _inference(comparison, pairs, indices):
    if comparison["status"] != "EVALUATED":
        for pair in pairs:
            if pair["rank_exclusion_reason"] is None:
                pair["rank_exclusion_reason"] = "INCOMPLETE_POLICY_COVERAGE"
        return
    differences = [pair["d"] for pair in pairs]
    try:
        signed = wilcoxon(differences)
        intervals = bootstrap_intervals(differences, [pair["g"] for pair in pairs], indices)
    except ArithmeticError as exc:
        comparison.update(status="NOT_EVALUABLE", reason="STATISTICAL_ARITHMETIC_ERROR", detail=str(exc),
                          wilcoxon_reason="STATISTICAL_ARITHMETIC_ERROR")
        for pair in pairs:
            if pair["rank_exclusion_reason"] is None:
                pair["rank_exclusion_reason"] = "STATISTICAL_ARITHMETIC_ERROR"
        return
    for pair, rank in zip(pairs, signed["ranks2"], strict=True):
        pair["rank2"] = rank
    comparison.update({key: signed[key] for key in _P_VALUE_FIELDS if key != "p_holm"},
                      wilcoxon_reason=signed["reason"], bootstrap=intervals)


def _gate_outputs(comparison, data_kind):
    for mode, p in (("raw", comparison["p_raw"]), ("holm", comparison["p_holm"])):
        if data_kind == "synthetic":
            checked = gate(comparison["n_complete"], comparison["ratio_of_sums"], comparison["delta_nr"],
                           comparison["w_plus"], comparison["w_minus"], p,
                           eligible=comparison["status"] == "EVALUATED")
        else:
            checked = {"status": "NOT_EVALUATED", "conditions": None, "reasons": ["SIMULATION_REQUIRES_SYNTHETIC"]}
        comparison[f"gate2_simulated_{mode}"] = checked["status"]
        comparison[f"gate_{mode}_conditions"] = checked["conditions"]
        comparison[f"gate_{mode}_reasons"] = checked["reasons"]


def _budget_gate(entry, comparisons, data_kind):
    for mode in ("raw", "holm"):
        field = f"gate2_simulated_{mode}"
        qualified = [row["policy"] for row in comparisons if row[field] == "PASS"]
        entry[f"qualified_{mode}"] = qualified
        if data_kind != "synthetic":
            entry[field] = "NOT_EVALUATED"
        elif not comparisons:
            entry[field] = entry["status"]
        elif qualified:
            entry[field] = "PASS"
        elif any(row["status"] != "EVALUATED" for row in comparisons):
            entry[field] = "NOT_EVALUABLE"
        else:
            entry[field] = "FAIL"


def analyze(policies, r2_budgets, r2_folds, r2_baselines, data_kind):
    """Analyze only R3 decisions admitted by the exact R2 Gate 1 outcome."""
    budgets = {str(budget): _authorization(budget, r2_budgets, policies["budgets"]) for budget in BUDGETS}
    pairs, comparisons, families = [], [], []
    for budget in BUDGETS:
        entry = budgets[str(budget)]
        if entry["status"] != "AUTHORIZED":
            continue
        try:
            budget_pairs, budget_comparisons, budget_families = _summarize_budget(
                policies, r2_folds, r2_baselines, budget, Fraction(r2_budgets[str(budget)]["mean_gap_exact"]),
                entry["r3_status"],
            )
        except EvidenceError as exc:
            entry.update(status="NOT_EVALUABLE", reason=exc.reason, detail=str(exc))
            continue
        except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
            entry.update(status="NOT_EVALUABLE", reason="INVALID_STATISTICAL_EVIDENCE", detail=str(exc))
            continue
        pairs.extend(budget_pairs)
        comparisons.extend(budget_comparisons)
        families.extend(budget_families)

    indices, bootstrap = shared_indices() if any(c["status"] == "EVALUATED" for c in comparisons) else (None, None)
    pair_groups = {(budget, policy): list(rows) for (budget, policy), rows
                   in groupby(pairs, key=lambda row: (row["budget"], row["policy"]))}
    for comparison in comparisons:
        _inference(comparison, pair_groups[comparison["budget"], comparison["policy"]], indices)
    planned = dict.fromkeys(product(BUDGETS, POLICIES))
    planned.update({(row["budget"], row["policy"]): row["p_raw"] for row in comparisons})
    adjusted = holm(planned)
    for comparison in comparisons:
        comparison["p_holm"] = adjusted[comparison["budget"], comparison["policy"]]
        _gate_outputs(comparison, data_kind)

    for budget in BUDGETS:
        entry = budgets[str(budget)]
        own = [c for c in comparisons if c["budget"] == budget]
        if entry["status"] == "AUTHORIZED":
            clipped = [row for row in own if row["status"] != "EVALUATED"]
            entry.update(status="PARTIAL" if clipped else "EVALUATED",
                         reason=clipped[0]["reason"] if clipped else None)
        _budget_gate(entry, own, data_kind)

    failures = [entry for entry in budgets.values() if entry["status"] not in {"EVALUATED", "SKIPPED_GATE1"}]
    if failures:
        status = "PARTIAL" if comparisons else failures[0]["status"]
        reason = failures[0]["reason"]
    else:
        status, reason = ("COMPLETE" if comparisons else "SKIPPED_GATE1"), None
    return {
        "status": status, "reason": reason, "budgets": budgets, "bootstrap": bootstrap,
        "numpy_version": bootstrap["numpy_version"] if bootstrap else None,
        "comparisons": [_serialized(row, _EFFECT_FIELDS + _P_VALUE_FIELDS) for row in comparisons],
        "pairs": [_serialized(row, _PAIR_FIELDS) for row in pairs],
        "families": [_serialized(row, _EFFECT_FIELDS) for row in families],
        "holm": {
            "planned": PLANNED_COMPARISONS, "observed": sum(value is not None for value in adjusted.values()),
            "comparisons": [_serialized({"budget": budget, "policy": policy,
                                         "p_raw": p, "p_holm": adjusted[budget, policy]}, ("p_raw", "p_holm"))
                            for (budget, policy), p in planned.items()],
        },
    }
