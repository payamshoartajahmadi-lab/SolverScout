"""Job-local checks shared by selection and the durable reservation boundary."""
import re

from p_mc_optimizer.catalog.models import canonical_json, digest
from p_mc_optimizer.domain.models import CandidatePlan, DomainError


def exact_catalog_pair(card):
    """Return the P5 observation identity of one explicit Catalog configuration.

    This is deliberately separate from default resolution: an unbound or
    legacy algorithm name cannot stand in for a qualified product card.
    """
    if not isinstance(card, dict):
        return None
    implementation = card.get("implementation_id")
    config = card.get("config_id")
    catalog = card.get("catalog_hash")
    if (not isinstance(implementation, str) or not implementation.startswith("mealpy:")
            or card.get("solver_id") != implementation
            or not all(isinstance(value, str) and re.fullmatch(r"[a-f0-9]{64}", value) for value in (config, catalog))):
        return None
    return implementation, config, catalog


def advisor_defaults(frozen, catalog):
    readiness = frozen.get("catalog_readiness") or {}
    cards = catalog["cards"]
    pairs = {(card["implementation_id"], card["config_id"]) for card in cards}
    binding = frozen.get("catalog_advisor_selection")
    if binding is None and "catalog_advisor_selection" not in frozen and (
        "qualified_configuration_count" not in readiness
        and len({implementation for implementation, _ in pairs}) == len(cards)
    ):
        return None  # The historical admission format froze only one card per implementation.

    defaults = binding.get("defaults") if isinstance(binding, dict) else None
    catalog_hash = catalog["catalog_hash"]
    if (
        not isinstance(defaults, dict)
        or any(not isinstance(config_id, str) for config_id in defaults.values())
        or not defaults.items() <= pairs
        or binding.get("catalog_hash") != catalog_hash
        or binding.get("sha256") != digest({"catalog_hash": catalog_hash, "defaults": defaults})
    ):
        raise DomainError("PLAN_VALIDATION_ERROR", "نماینده‌های مشاور با snapshot همین کار سازگار نیستند.")
    return defaults


def configuration_policy(policy, frozen):
    value = policy.get("configuration_policy", "off")
    if value not in {"off", "ela_de_v1"} or frozen.get("configuration_policy", "off") != value:
        raise DomainError("CONFIGURATION_DECISION_INVALID", "سیاست پیکربندی با snapshot همین کار سازگار نیست.")
    return value


def effective_defaults(frozen, catalog, workflow, policy, *, profile_stage=None, revision=None):
    defaults = advisor_defaults(frozen, catalog)
    if configuration_policy(policy, frozen) == "off":
        return defaults

    from p_mc_optimizer.catalog.models import CatalogSnapshot
    from p_mc_optimizer.domain.models import EVALUATOR_VERSION
    from p_mc_optimizer.profiling.configuration import ConfigurationProfile, validate_configuration_binding
    from p_mc_optimizer.selection.policies import derive_seed

    try:
        analysis = workflow["configuration_analysis"]
        if analysis["status"] != "completed" or defaults is None or profile_stage is None:
            raise ValueError("configuration analysis is incomplete")
        # Both the typed evidence and the owning profile ledger must agree.
        profile = ConfigurationProfile.model_validate_json(canonical_json(analysis["profile"]))
        source = profile.source
        outcome = profile_stage["outcome"]
        if (profile.problem_revision_id != revision["problem_revision_id"]
                or profile.problem_math_hash != revision["problem_math_hash"]
                or profile.evaluation_contract_hash != revision["evaluation_contract_hash"]
                or profile.evaluator_version != EVALUATOR_VERSION
                or profile.profile_ref != profile_stage["history_artifact_id"]
                or source.job_id != profile_stage["job_id"]
                or source.execution_id != profile_stage["execution_id"]
                or source.history_artifact_id != profile_stage["history_artifact_id"]
                or source.history_sha256 != outcome["history_sha256"]
                or source.expected_count != profile_stage["known_started"]
                or source.expected_count != policy["profile_evaluations"]
                or source.preflight_evaluations != policy["preflight_evaluations"]
                or source.sampling_seed != derive_seed(policy["master_seed"], profile.problem_math_hash,
                                                       "profile", "none", 0)):
            raise ValueError("configuration profile does not match the durable sample stage")
        snapshot = CatalogSnapshot.model_validate_json(canonical_json(catalog))
        exclusions = {row["base_config_id"]: row["error_code"]
                      for row in (frozen.get("numeric_execution") or {}).get("exclusions", ())}
        decision = validate_configuration_binding(
            profile, analysis["decision"], snapshot, defaults, route="catalog",
            exclusions=exclusions, available_fe=policy["pilot_evaluations"],
        )
        return decision.mapping
    except (AttributeError, KeyError, TypeError, ValueError) as exc:
        raise DomainError("CONFIGURATION_DECISION_INVALID", "شواهد یا تصمیم تطبیقی ثبت‌شدهٔ همین کار معتبر نیست.") from exc


def candidate_pairs(workflow, policy, frozen, *, dimension, profile_stage=None, revision=None):
    try:
        plan = CandidatePlan.model_validate(workflow.get("candidate_plan"))
    except ValueError as exc:
        raise DomainError("PLAN_VALIDATION_ERROR", "برنامهٔ نامزدهای ثبت‌شده معتبر نیست.") from exc
    expected = policy["pilot_candidate_count"] or 1
    pairs = [(row.algorithm_id, row.config_id) for row in plan.candidates]
    if len(pairs) != expected or len({implementation for implementation, _ in pairs}) != expected:
        raise DomainError("PLAN_VALIDATION_ERROR", "تعداد و یکتایی نامزدها با سیاست ثبت‌شده سازگار نیست.")

    catalog = frozen["catalog"]
    fixed = policy["selection_policy"] == "catalog_fixed"
    if fixed and pairs != [(policy["fixed_implementation_id"], policy["fixed_config_id"])]:
        raise DomainError("PLAN_VALIDATION_ERROR", "نامزد ثبت‌شده با تنظیم ثابت این کار یکسان نیست.")
    defaults = None if fixed else effective_defaults(
        frozen, catalog, workflow, policy, profile_stage=profile_stage, revision=revision,
    )
    admitted = {
        (row.get("implementation_id"), row.get("config_id"))
        for row in (workflow.get("solver_cards") or ()) if isinstance(row, dict)
    }
    numeric = frozen.get("numeric_execution") or {}
    excluded = {row["base_config_id"] for row in numeric.get("exclusions", ())}
    eligible = {
        (row["implementation_id"], row["config_id"]) for row in catalog["cards"]
        if row["min_dimension"] <= dimension <= row["max_dimension"]
        and row["config_id"] not in excluded
        and (fixed or row["pilot_500_compatible"])
    }
    allowed = admitted & eligible
    if any((method, config) not in allowed or (defaults is not None and defaults.get(method) != config)
           for method, config in pairs):
        raise DomainError("PLAN_VALIDATION_ERROR", "نامزد ثبت‌شده خارج از فهرست مجاز همین کار است.")
    return pairs


def require_selected_pair(policy, decision, pair, phase):
    if phase != "main":
        return
    if decision is None:
        if policy["selection_policy"] != "catalog_fixed":
            raise DomainError("PLAN_VALIDATION_ERROR", "تصمیم اجرای اصلی ثبت نشده است.")
    elif pair != (decision.get("selected_algorithm_id"), decision.get("selected_config_id")):
        raise DomainError("PLAN_VALIDATION_ERROR", "پیکربندی اجرای اصلی با تصمیم ثبت‌شده یکسان نیست.")
