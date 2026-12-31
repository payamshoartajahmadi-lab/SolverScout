"""Read-only structural classification and authorization of registered solve routes."""

from __future__ import annotations

from collections import Counter
import re

from pydantic import ValidationError

from .capabilities import registered_dependency_reason
from .problems import mealpy_solver, scipy_solver
from .problems.checkers import CheckerError, ROUTING, SCHEDULING, checker_binding
from .problems.executable import EXECUTABLE_SCHEMA_VERSION, ExecutableProblem
from .problems.expressions import NumericError, difference
from .problems.models import AgentProblem


POLICY_VERSION = "routing_policy.v1"
REQUIREMENTS = {"auto", "global_approximate", "global_optimality_required"}
SHA256 = re.compile(r"[a-f0-9]{64}")


def _parts(problem):
    if isinstance(problem, dict) and "problem" in problem:
        return problem["problem"], problem
    return problem, {}


def _affine_checks(model):
    failures = []
    objective_count = constraint_count = 0
    for expression in model.objective_expressions:
        try:
            expression.affine()
        except NumericError as error:
            failures.append({"name": expression.name, "reason": error.code})
        else:
            objective_count += 1
    for constraint, (lhs, rhs) in zip(model.constraints, model.constraint_expressions, strict=True):
        try:
            difference(lhs.affine(), rhs.affine())
        except (NumericError, ArithmeticError) as error:
            failures.append({"name": constraint.name, "reason": getattr(error, "code", "EXPRESSION_DOMAIN_ERROR")})
        else:
            constraint_count += 1
    return objective_count, constraint_count, failures


def _invalid_model(error, evidence):
    if isinstance(error, ValidationError):
        issues = [{"field": list(issue["loc"]), "reason": issue["type"]}
                  for issue in error.errors(include_input=False, include_url=False)[:8]]
    else:
        issues = [{"field": error.field_path, "reason": error.code}]
    return {"family": "invalid_model", "evidence": {**evidence, "issues": issues},
            "reason_codes": list(dict.fromkeys(item["reason"] for item in issues))}


def classify_problem(problem, *, requirement="auto"):
    """Derive family only from the registered model/contract, without evaluating it."""
    evidence = {"requirement": requirement}
    if requirement not in REQUIREMENTS:
        return {"family": "invalid_model", "evidence": evidence, "reason_codes": ["INVALID_ROUTING_REQUIREMENT"]}
    raw, record = _parts(problem)
    if raw is None:
        return {"family": "unformulated", "evidence": evidence, "reason_codes": ["FORMULATION_REQUIRED"]}
    try:
        if isinstance(raw, dict) and raw.get("schema_version") == EXECUTABLE_SCHEMA_VERSION:
            return _classify_executable(raw, record, evidence)
        model = AgentProblem.model_validate(raw)
    except (ValidationError, CheckerError) as error:
        return _invalid_model(error, evidence)

    types = dict(Counter(variable.type for variable in model.variables))
    affine_objectives, affine_constraints, failures = _affine_checks(model)
    smoothness_failures = scipy_solver.smoothness_failures(model)
    bounded_compatible = mealpy_solver._compatibility(model) is None
    all_linear = not failures
    evidence.update(
        representation="expression", objective_count=len(model.objectives),
        objective_senses=[objective.sense for objective in model.objectives],
        variable_count=len(model.variables), variable_type_counts=types,
        finite_bound_count=sum(v.lower is not None and v.upper is not None for v in model.variables),
        distinct_finite_bound_count=sum(v.lower is not None and v.upper is not None and v.lower < v.upper
                                        for v in model.variables),
        constraint_count=len(model.constraints), affine_objectives=affine_objectives,
        affine_constraints=affine_constraints, nonaffine_expressions=failures[:12],
        nonaffine_expression_count=len(failures), smoothness_established=not smoothness_failures,
        smoothness_failures=smoothness_failures[:12], bounded_catalog_compatible=bounded_compatible,
        deterministic=model.deterministic, parameter_count=len(model.parameters),
        parameter_names=list(model.parameters)[:12],
        data_refs=list(model.data_refs), assignment_bound=bool(record.get("assignment_binding")),
    )
    if not model.deterministic:
        family, reasons = "nondeterministic", ["DETERMINISM_REQUIRED"]
    elif len(model.objectives) != 1:
        family, reasons = "multiobjective", ["MULTIPLE_OBJECTIVES_NO_SCALARIZATION"]
    elif all_linear:
        if evidence["assignment_bound"]:
            family, reasons = "assignment", ["ASSIGNMENT_FILE_BOUND", "AFFINE_OBJECTIVE_AND_CONSTRAINTS"]
        elif set(types) == {"real"}:
            family, reasons = "linear", ["AFFINE_OBJECTIVE_AND_CONSTRAINTS", "CONTINUOUS_VARIABLES"]
        else:
            family, reasons = "mixed_integer_linear", ["AFFINE_OBJECTIVE_AND_CONSTRAINTS", "INTEGER_DOMAIN_PRESERVED"]
    elif bounded_compatible and (requirement == "global_approximate" or smoothness_failures):
        family, reasons = "bounded_continuous", ["BOUNDED_CATALOG_DOMAIN", "NOT_AFFINE_MODEL"]
    elif not smoothness_failures and set(types) == {"real"}:
        family, reasons = "smooth_nonlinear", ["STRUCTURAL_SMOOTHNESS", "NOT_AFFINE_MODEL"]
    else:
        family, reasons = "unsupported", ["NO_ESTABLISHED_REGISTERED_FAMILY"]
    return {"family": family, "evidence": evidence, "reason_codes": reasons}


def _classify_executable(raw, record, evidence):
    model = ExecutableProblem.model_validate(raw).model_dump(mode="json")
    expected = checker_binding(model)
    saved = record.get("checker_binding")
    bound = expected is not None and saved == expected
    evidence.update(representation="executable", objective_count=len(model["objectives"]),
                    objective_senses=[item["sense"] for item in model["objectives"]],
                    check_count=len(model["checks"]), deterministic=model["deterministic"],
                    parameter_count=len(model["parameters"]), parameter_names=list(model["parameters"])[:12],
                    data_refs=model["data_refs"],
                    checker_id=model["verification"]["checker_id"], checker_bound=bound)
    if not model["deterministic"]:
        return {"family": "nondeterministic", "evidence": evidence,
                "reason_codes": ["DETERMINISM_REQUIRED"]}
    if bound:
        return {"family": saved["id"], "evidence": evidence, "reason_codes": ["REGISTERED_CHECKER_BOUND"]}
    return {"family": "executable_general", "evidence": evidence,
            "reason_codes": ["CHECKER_BINDING_UNVERIFIED"] if expected else ["GENERAL_EXECUTABLE_MODEL"]}


def _route_card_reason(card, model, record, classification, hard_fe, seconds, environment, input_path):
    if not card.get("available"):
        return card.get("reason_code") or "SOLVER_UNAVAILABLE"
    identity = card["id"]
    solver = card["kind"] == "registered_solver"
    if not solver and identity != "run_python":
        return None
    if (seconds is not None and seconds <= 0) or (hard_fe is not None and hard_fe <= 0):
        return "BUDGET_EXHAUSTED"
    accounting = card.get("evaluation_accounting", card.get("supports", {}).get("evaluation_accounting"))
    if hard_fe is not None and (identity == "run_python" or accounting != "metered"):
        return "BUDGET_POLICY_INCOMPATIBLE"
    requirement = classification["evidence"]["requirement"]
    executable = isinstance(model, dict) and model.get("schema_version") == EXECUTABLE_SCHEMA_VERSION
    if classification["family"] == "invalid_model":
        return "INVALID_ROUTING_MODEL"
    if identity == "run_python":
        if executable and not card.get("supports", {}).get("executable_problem"):
            return "COMPUTE_RUNTIME_UNAVAILABLE"
        if classification["family"] == "assignment":
            return "REGISTERED_ASSIGNMENT_MILP_REQUIRED"
        return "GLOBAL_OPTIMALITY_REQUIRED" if requirement == "global_optimality_required" else None
    catalog = mealpy_solver.is_catalog_solver(identity)
    if catalog or card.get("config_id") is not None:
        if (not catalog or card.get("configuration_status") != "qualified"
                or card.get("implementation_id", identity) != identity
                or any(not isinstance(card.get(key), str) or not SHA256.fullmatch(card[key])
                       for key in ("config_id", "catalog_hash"))):
            return "CATALOG_QUALIFICATION_REQUIRED"
        from p_mc_optimizer.catalog.budget_policy import ALLOWLIST
        certificate = card.get("certificate_hash")
        if identity in ALLOWLIST and not (isinstance(certificate, str) and SHA256.fullmatch(certificate)):
            return "NUMERIC_POLICY_QUALIFICATION_REQUIRED"
    if model is None:
        # A catalogue inquiry before formulation can show installation status;
        # a solve decision always uses the actual active formulation.
        return registered_dependency_reason(card, environment) if card.get("version") is not None else None
    from .problems import structured_solver

    if identity in structured_solver.PARAMETERS:
        if executable and (environment or {}).get("runtime", {}).get("backend") not in (None, "local_process"):
            return "COMPUTE_RUNTIME_UNAVAILABLE"
        reason = structured_solver.compatibility(model, identity, checker_binding=record.get("checker_binding"),
                                                 input_path=input_path)
    else:
        if executable:
            return "UNSUPPORTED_PROBLEM_REPRESENTATION"
        expression = AgentProblem.model_validate(model)
        if identity in scipy_solver.PARAMETERS:
            reason = scipy_solver.compatibility(expression, identity)
        elif mealpy_solver.recognizes(identity):
            reason = mealpy_solver._compatibility(expression)
        else:
            reason = "SOLVER_NOT_REGISTERED"
    if reason:
        return reason
    reason = registered_dependency_reason(card, environment)
    if reason:
        return reason
    exact_routes = {scipy_solver.LP, scipy_solver.MILP, structured_solver.SCHEDULING_SOLVER}
    if requirement == "global_optimality_required" and identity not in exact_routes:
        return "GLOBAL_OPTIMALITY_REQUIRED"
    if (requirement == "global_approximate" and identity == scipy_solver.SLSQP
            and classification["family"] not in {"linear", "mixed_integer_linear", "assignment"}):
        return "GLOBAL_SEARCH_REQUIRED"
    return None


def _option(card, reason):
    verification = card.get("verification_support", [])
    result = {"solver_id": card["id"], "version": card.get("installed_version", card.get("version")),
              "parameter_schema": card.get("parameter_schema"),
              "evaluation_accounting": card.get("evaluation_accounting", card.get("supports", {}).get("evaluation_accounting")),
              "verification_support": verification,
              "verification_level": ("model_dependent" if card["id"] == "run_python" else
                                     "registered_checker_recompute" if "registered_checker" in verification else
                                     "expression_recompute" if "expression" in verification else None),
              "reason_codes": [reason] if reason else ["ROUTE_COMPATIBLE"]}
    if mealpy_solver.is_catalog_solver(card["id"]) and card.get("config_id") is not None:
        result.update(implementation_id=card["id"], config_id=card["config_id"],
                      catalog_hash=card.get("catalog_hash"), is_default=card.get("is_default", False),
                      configuration_status=card.get("configuration_status"), parameters=card.get("parameters"))
        result.update({k: card[k] for k in ("pilot_500_compatible", "qualification_sha256", "certificate_hash")
                       if k in card})
    return result


def _recommendation(classification, eligible):
    family = classification["family"]
    from .problems import structured_solver

    priority = {"linear": [scipy_solver.LP, scipy_solver.MILP],
                "mixed_integer_linear": [scipy_solver.MILP], "assignment": [scipy_solver.MILP],
                "smooth_nonlinear": [scipy_solver.SLSQP], ROUTING: [structured_solver.ROUTING_SOLVER],
                SCHEDULING: [structured_solver.SCHEDULING_SOLVER]}.get(family, [])
    for identity in priority:
        option = next((item for item in eligible if item["solver_id"] == identity), None)
        if option is not None:
            return option
    # There is no P5 empirical ranking of Catalog configurations. Expose all
    # eligible pairs so the agent chooses using the request and its evidence.
    return None


def _clarification(classification, excluded):
    family = classification["family"]
    evidence = classification["evidence"]
    reasons = {reason for item in excluded for reason in item["reason_codes"]}
    if family == "unformulated":
        return "هدف، جهت بهینه‌سازی، انواع متغیرها، قیود و دادهٔ مسئله را مشخص کنید."
    if family == "invalid_model":
        return "صورت‌بندی دارای فیلد نامعتبر یا ناقص است. موارد مشخص‌شده در خطای ثبت مدل را اصلاح کنید."
    if family == "multiobjective":
        return "چند هدف ثبت شده‌اند و روش ثبت‌شدهٔ سازگار وجود ندارد. آیا همهٔ هدف‌ها باید حفظ شوند یا ترجیح صریح دیگری دارید؟"
    if family == "nondeterministic":
        return "مدل قطعی نیست و مسیر ثبت‌شده برای آن وجود ندارد. مدل عدم قطعیت و خواستهٔ دقیق بررسی را مشخص کنید."
    if "BUDGET_EXHAUSTED" in reasons:
        return "زمان یا شمار ارزیابی مجاز باقی نمانده است. برای محاسبهٔ بیشتر، کار تازه با بودجهٔ صریح لازم است."
    if "RUNTIME_ENVIRONMENT_CHANGED" in reasons:
        return "محیط منجمد کار تغییر کرده است. برای استفاده از محیط تازه، همین صورت‌بندی را در کار تازه ثبت کنید."
    if "BUDGET_POLICY_INCOMPATIBLE" in reasons:
        if family == "assignment":
            return "مدل تخصیص یک‌به‌یک به MILP نیاز دارد و شمارش کامل FE در این مسیر احراز نشده است. آیا سقف سخت FE باید حفظ شود یا کار تازه با محدودیت زمانی مجاز است؟"
        return "سقف سخت FE با مسیرهای موجود سازگار نیست. آیا سقف سخت باید حفظ شود یا کار تازه با محدودیت زمانی مجاز است؟"
    if evidence.get("requirement") == "global_optimality_required":
        return "روش ثبت‌شدهٔ سازگار با الزام بهینگی سراسری موجود نیست. آیا الزام حفظ شود یا جواب تقریبی با بیان سطح اعتبار مجاز است؟"
    if family in {ROUTING, SCHEDULING}:
        if reasons & {"DEPENDENCY_UNAVAILABLE", "DEPENDENCY_UNHEALTHY", "SOLVER_VERSION_MISMATCH", "DEPENDENCY_VERSION_UNSUPPORTED", "COMPUTE_RUNTIME_UNAVAILABLE"}:
            return "اجرای روش ثبت‌شدهٔ مسیر یا زمان‌بندی به افزونهٔ OR-Tools با نسخهٔ سازگار و محیط محلی نیاز دارد. برای محیط آماده، کار تازه ایجاد کنید."
        return "قرارداد داده و بررسی‌کنندهٔ همین مدل با آداپتور ثبت‌شده سازگار نیست. فایل و محدودیت مشخص‌شده در علت رد را بررسی کنید."
    if family == "assignment":
        return "روش MILP سازگار با مدل تخصیصِ یک‌به‌یک در محیط فعلی در دسترس نیست. علت ثبت‌شدهٔ عدم دسترسی را بررسی کنید."
    if family == "bounded_continuous":
        return "پیکربندی ثبت‌شدهٔ سازگار با جست‌وجوی سراسری و کران‌های این مدل موجود نیست. وضعیت صلاحیت یا دامنهٔ روش را بررسی کنید."
    if "SMOOTHNESS_NOT_ESTABLISHED" in reasons or evidence.get("smoothness_established") is False:
        return "همواری هدف یا قیدها روی دامنهٔ مدل احراز نشده است. ساختار و دامنهٔ معتبر عبارت را مشخص کنید."
    if family == "executable_general":
        return "برای مدل اجرایی فعلی آداپتور ثبت‌شدهٔ سازگار پیدا نشد. قرارداد جواب و روش بررسی مستقل را مشخص کنید."
    return "روش ثبت‌شدهٔ سازگار یافت نشد. علت‌های رد را بررسی و در صورت نیاز، تغییر مجاز محدودیت یا اطلاعات تکمیلی را مشخص کنید."


def route_capabilities(problem, items, *, hard_fe=None, remaining_seconds=None, environment=None,
                       requirement="auto", structured_input_path=None):
    """Classify first, authorize the complete card list, then let callers page/search."""
    model, record = _parts(problem)
    classification = classify_problem(problem, requirement=requirement)
    if classification["evidence"].get("representation") == "expression":
        model = AgentProblem.model_validate(model)
    solver_options, exclusions, amended = [], [], []
    for card in items:
        reason = _route_card_reason(card, model, record, classification, hard_fe, remaining_seconds,
                                    environment, structured_input_path)
        row = dict(card, available=reason is None, reason_code=reason)
        amended.append(row)
        if row["kind"] != "registered_solver" and row["id"] != "run_python":
            continue
        option_reason = "FORMULATION_REQUIRED" if model is None and row["kind"] == "registered_solver" and reason is None else reason
        option = _option(row, option_reason)
        (solver_options if option_reason is None else exclusions).append(option)
    recommended = _recommendation(classification, solver_options)
    question = None
    if not any(item["solver_id"] != "run_python" for item in solver_options):
        question = _clarification(classification, exclusions)
    return {**classification, "items": amended, "eligible": solver_options, "excluded": exclusions,
            "recommended": recommended, "question_fa": question}


def dispatch_option(route, solver_id, config_id=None, *, allow_default=True):
    """Require the actual requested card to be eligible; never substitute a configuration."""
    all_options = route["eligible"] + route["excluded"]
    candidates = [item for item in all_options if item["solver_id"] == solver_id]
    catalog = mealpy_solver.is_catalog_solver(solver_id)
    details = {"solver_id": solver_id, "config_id": config_id,
               "repair_hint": "list_capabilities را برای همین مدل بخوان و روش سازگار را انتخاب کن."}
    if not catalog and config_id is not None:
        raise NumericError("UNEXPECTED_CONFIG_ID", "config_id فقط برای حل‌گر Catalog مجاز است.", **details)
    if catalog:
        if config_id is None and allow_default:
            chosen = next((item for item in candidates if item.get("is_default")), None)
        else:
            chosen = next((item for item in candidates if item.get("config_id") == config_id and config_id), None)
        if chosen is None:
            details.update(field_path="config_id",
                           repair_hint="شناسهٔ کامل ۶۴ نویسه‌ای config_id را از کارت مجاز همین روش کپی کن.")
            code = "CATALOG_DEFAULT_UNAVAILABLE" if config_id is None else "CATALOG_QUALIFICATION_REQUIRED"
            raise NumericError(code, "پیکربندی دقیق و تأییدشدهٔ درخواست در فهرست مجاز یافت نشد.", **details)
    else:
        chosen = next((item for item in candidates if item.get("config_id") is None), None)
    if chosen is None:
        raise NumericError("SOLVER_NOT_REGISTERED", "روش در فهرست ثبت‌شده وجود ندارد.", **details)
    if chosen not in route["eligible"]:
        reason = chosen["reason_codes"][0]
        raise NumericError(reason, "این روش با صورت‌بندی، محیط یا بودجهٔ همین کار سازگار نیست.", **details)
    return chosen
