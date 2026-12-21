"""Conservative, read-only scoring of comparable, independent product observations."""

from __future__ import annotations

from fractions import Fraction
import math
import re

from p_mc_optimizer.catalog.configuration import digest
from p_mc_optimizer.catalog.selection_binding import exact_catalog_pair

from .knn import FEATURES, K, fit_features, nearest


POLICY_VERSION = "selector_observe.v1"
POLICY = {
    "version": POLICY_VERSION, "features": list(FEATURES), "k": K,
    "transform": "training-instance seed medians, train median imputation, remove all-missing/constant, population standard deviation",
    "distance": "squared_euclidean_then_stable_instance_id", "label": "mean normalized regret over identical recorded seeds",
    "scope": "exact dimension, remaining/total FE, remaining/total time, environment, evaluator and sense",
    "neighbors": "distinct mathematical problems excluding the current problem, only groups with two complete eligible options",
    "score": "mean of three nearest complete comparable group scores; at least two common options",
    "tie": "canonical exact Catalog identity", "activation": "observation_only",
}
POLICY_SHA256 = digest(POLICY)
HASH_RE = re.compile(r"[a-f0-9]{64}")
SOURCE_RE = re.compile(r"[A-Za-z0-9_.:|+-]{1,240}")
FRACTION_RE = re.compile(r"-?[0-9]{1,80}(?:/[0-9]{1,80}|\.[0-9]{1,80})?")
SCOPE_FIELDS = {"dimension", "total_fe", "profile_fe", "remaining_fe", "total_seconds", "remaining_seconds",
                "environment_fingerprint", "evaluator_version", "objective_sense"}
OPTION_FIELDS = {"solver_id", "implementation_id", "config_id", "catalog_hash", "version", "parameters"}


class SelectorError(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def sha256_valid(value):
    return isinstance(value, str) and HASH_RE.fullmatch(value) is not None


def source_ref_valid(value):
    return isinstance(value, str) and SOURCE_RE.fullmatch(value) is not None


def positive_int(value):
    return type(value) is int and value > 0


def positive_number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value) and value > 0
    except OverflowError:
        return False


def valid_scope(scope):
    return (isinstance(scope, dict) and scope.keys() == SCOPE_FIELDS
            and positive_int(scope["dimension"]) and 2 <= scope["dimension"] <= 30
            and positive_int(scope["total_fe"]) and positive_int(scope["profile_fe"])
            and positive_int(scope["remaining_fe"])
            and scope["profile_fe"] + scope["remaining_fe"] == scope["total_fe"]
            and positive_number(scope["total_seconds"]) and positive_number(scope["remaining_seconds"])
            and scope["remaining_seconds"] <= scope["total_seconds"]
            and sha256_valid(scope["environment_fingerprint"])
            and isinstance(scope["evaluator_version"], str) and bool(scope["evaluator_version"])
            and scope["objective_sense"] in ("minimize", "maximize"))


def features_valid(features):
    if not isinstance(features, dict) or set(features) != set(FEATURES):
        return False
    try:
        return all(value is None or type(value) in (int, float) and math.isfinite(value)
                   for value in features.values())
    except OverflowError:
        return False


def option_identity(option):
    return exact_catalog_pair(option) if isinstance(option, dict) else None


def _parameters_valid(parameters):
    if not isinstance(parameters, dict) or not parameters:
        return False
    try:
        return all(isinstance(name, str) and bool(name) and (value is None or type(value) in (bool, str, int)
                   or type(value) is float and math.isfinite(value)) for name, value in parameters.items())
    except OverflowError:
        return False


def valid_option(option):
    return (isinstance(option, dict) and set(option) == OPTION_FIELDS and option_identity(option) is not None
            and isinstance(option["version"], str) and bool(option["version"])
            and _parameters_valid(option["parameters"]))


def _same_option(before, actual):
    return valid_option(before) and valid_option(actual) and digest(before) == digest(actual)


def eligible_options(routing_decision):
    """Use only already-admitted exact Catalog cards; never repair or select a default."""
    options = {}
    for row in routing_decision.get("eligible", []):
        if not isinstance(row, dict) or row.get("evaluation_accounting") != "metered":
            continue
        if row.get("configuration_status") != "qualified" or row.get("available") is False:
            continue
        option = {key: row.get(key) for key in OPTION_FIELDS}
        if not valid_option(option):
            continue
        identity = option_identity(option)
        if identity in options and not _same_option(options[identity], option):
            raise SelectorError("ROUTING_OPTION_IDENTITY_CONFLICT")
        options[identity] = option
    return [options[identity] for identity in sorted(options)]


def _regret(row):
    regret = row["normalized_regret"]
    status = row["run_status"]
    if status not in {"completed", "failed", "timed_out"}:
        raise SelectorError("TRAINING_OUTCOME_INVALID")
    if regret is None:
        if status not in {"failed", "timed_out"} or row["normalization_error"] != "no_objective_value":
            raise SelectorError("TRAINING_OUTCOME_INVALID")
        return None
    if (row["normalization_error"] is not None or not isinstance(regret, str)
            or FRACTION_RE.fullmatch(regret) is None):
        raise SelectorError("TRAINING_OUTCOME_INVALID")
    try:
        number = Fraction(regret)
        if not math.isfinite(float(number)):
            raise ValueError
    except (ValueError, ArithmeticError, OverflowError):
        raise SelectorError("TRAINING_OUTCOME_INVALID") from None
    return number


def validate_groups(groups):
    """Check shape, uniqueness, observed-seed coverage and missing-outcome semantics."""
    if not isinstance(groups, list) or not groups or len(groups) > 10_000:
        raise SelectorError("TRAINING_GROUPS_INVALID")
    identities, math_scopes = set(), set()
    for group in groups:
        if (not isinstance(group, dict) or set(group) != {"instance_id", "problem_math_hash", "scope", "profiles", "options"}
                or not source_ref_valid(group["instance_id"]) or not sha256_valid(group["problem_math_hash"])
                or not valid_scope(group["scope"])):
            raise SelectorError("TRAINING_GROUP_INVALID")
        scope_key = tuple(group["scope"][field] for field in sorted(SCOPE_FIELDS))
        identifier, independent = (scope_key, group["instance_id"]), (scope_key, group["problem_math_hash"])
        if identifier in identities or independent in math_scopes:
            raise SelectorError("DUPLICATE_TRAINING_PROBLEM")
        identities.add(identifier)
        math_scopes.add(independent)
        profiles, options = group["profiles"], group["options"]
        if not isinstance(profiles, list) or not profiles or not isinstance(options, list) or not options:
            raise SelectorError("TRAINING_GROUP_INVALID")
        seeds = set()
        for profile in profiles:
            if (not isinstance(profile, dict) or set(profile) != {"seed", "features", "profile_sha256"}
                    or type(profile["seed"]) is not int or not 0 <= profile["seed"] < 2**32
                    or profile["seed"] in seeds or not features_valid(profile["features"])
                    or not sha256_valid(profile["profile_sha256"])):
                raise SelectorError("TRAINING_PROFILE_INVALID")
            seeds.add(profile["seed"])
        option_keys, sources = set(), set()
        for option in options:
            if (not isinstance(option, dict) or set(option) != {"product_option", "research_solver_id", "research_config_id", "outcomes"}
                    or not valid_option(option["product_option"]) or not source_ref_valid(option["research_solver_id"])
                    or not source_ref_valid(option["research_config_id"]) or not isinstance(option["outcomes"], list)):
                raise SelectorError("TRAINING_OPTION_INVALID")
            identity = option_identity(option["product_option"])
            if identity in option_keys:
                raise SelectorError("DUPLICATE_TRAINING_OPTION")
            option_keys.add(identity)
            outcome_seeds = set()
            for outcome in option["outcomes"]:
                if (not isinstance(outcome, dict) or set(outcome) != {"seed", "normalized_regret", "run_status", "normalization_error", "source_ref"}
                        or type(outcome["seed"]) is not int or outcome["seed"] not in seeds or outcome["seed"] in outcome_seeds
                        or not source_ref_valid(outcome["source_ref"]) or outcome["source_ref"] in sources):
                    raise SelectorError("TRAINING_OUTCOME_INVALID")
                outcome_seeds.add(outcome["seed"])
                sources.add(outcome["source_ref"])
                _regret(outcome)
            # Missing records are never silently invented. A partial seed group is not comparable.
            if outcome_seeds != seeds:
                raise SelectorError("TRAINING_SEED_COVERAGE_INVALID")
    return groups


def _option_view(option, score=None, support=0, status="NO_HISTORY"):
    return {key: option[key] for key in ("solver_id", "implementation_id", "config_id", "catalog_hash", "version")} | {
        "status": status, "score": float(score) if score is not None else None,
        "score_exact": str(score) if score is not None else None, "support_count": support,
        "evaluation_accounting": "metered",
    }


def score_product(groups, eligible, scope, features, query_math_hash):
    """Score only common, exact eligible options across three nearest independent groups.

    This pure function accepts explicit prepared fixture rows as well as validated
    observed inputs. The application loader alone controls access to the latter.
    """
    validate_groups(groups)
    if not valid_scope(scope) or not features_valid(features) or not sha256_valid(query_math_hash):
        raise SelectorError("QUERY_EVIDENCE_INVALID")
    if any(not valid_option(option) for option in eligible):
        raise SelectorError("ROUTING_OPTION_IDENTITY_CONFLICT")
    cards = {option_identity(option): option for option in eligible}
    if len(cards) != len(eligible):
        raise SelectorError("ROUTING_OPTION_IDENTITY_CONFLICT")
    views = {identity: _option_view(card) for identity, card in sorted(cards.items())}

    def abstain(reason, neighbors=()):
        return {"status": "ABSTAINED", "reason_code": reason, "options": list(views.values()),
                "neighbors": list(neighbors), "ranking": [], "ties": [], "recommendation": None}

    if len(cards) < 2:
        return abstain("INSUFFICIENT_ELIGIBLE_OPTIONS")
    by_dimension = [group for group in groups if group["scope"]["dimension"] == scope["dimension"]]
    if not by_dimension:
        return abstain("DIMENSION_NOT_OBSERVED")
    by_environment = [group for group in by_dimension if group["scope"]["environment_fingerprint"] == scope["environment_fingerprint"]]
    if not by_environment:
        return abstain("ENVIRONMENT_NOT_COMPARABLE")
    comparable = [group for group in by_environment if group["scope"] == scope]
    if not comparable:
        return abstain("BUDGET_OR_SCOPE_NOT_COMPARABLE")
    profiles, means, records, hashes, supports = {}, {}, {}, {}, {}
    for group in comparable:
        if group["problem_math_hash"] == query_math_hash:
            continue
        local_means, local_refs = {}, {}
        for option in group["options"]:
            actual = option["product_option"]
            identity = option_identity(actual)
            if identity not in cards or not _same_option(actual, cards[identity]):
                continue
            scores = [_regret(row) for row in option["outcomes"]]
            if not scores or any(score is None for score in scores):
                continue
            local_means[identity] = sum(scores, Fraction()) / len(scores)
            local_refs[identity] = [row["source_ref"] for row in option["outcomes"]]
            supports[identity] = supports.get(identity, 0) + 1
        # A one-method history does not form a comparable group.
        if len(local_means) < 2:
            continue
        instance = group["instance_id"]
        profiles[instance] = [row["features"] for row in group["profiles"]]
        means[instance] = local_means
        records[instance] = local_refs
        hashes[instance] = group["problem_math_hash"]
    for key, count in supports.items():
        views[key] = _option_view(cards[key], support=count, status="NOT_COMPARABLE")
    if len(profiles) < K:
        return abstain("INSUFFICIENT_INDEPENDENT_NEIGHBORS")
    try:
        result = nearest(fit_features(profiles, means), features)
    except ArithmeticError:
        return abstain("INVALID_TRAIN_FEATURE_SCALE")
    if result["status"] != "NEIGHBORS":
        return abstain(result["reason"])
    nearest_rows = result["evidence"]["neighbors"]
    instances = [row["instance_id"] for row in nearest_rows]
    common = set.intersection(*(set(means[instance]) for instance in instances))
    neighbors = [row | {"problem_math_hash": hashes[row["instance_id"]],
                        "source_refs": sorted({ref for refs in records[row["instance_id"]].values() for ref in refs})}
                 for row in nearest_rows]
    if len(common) < 2:
        return abstain("INSUFFICIENT_COMMON_OPTIONS", neighbors)
    scores = {key: sum((means[instance][key] for instance in instances), Fraction()) / K for key in common}
    order = sorted(scores, key=lambda key: (scores[key], key))
    for key in order:
        views[key] = _option_view(cards[key], scores[key], K, "SCORED")
    ranking = [views[key] for key in order]
    ties = [views[key] for key in order if scores[key] == scores[order[0]]]
    return {"status": "OBSERVED", "reason_code": None, "options": list(views.values()), "neighbors": neighbors,
            "ranking": ranking, "ties": ties, "recommendation": ranking[0]}
