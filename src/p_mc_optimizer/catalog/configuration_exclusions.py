"""One eligibility check for catalog inventory previews and Agent dispatch.

The store validates the reservation, qualification ledger and latest certificate.
These checks bind its result to the exact installed class, policy and environment.
"""
from __future__ import annotations

from . import adapter, budget_policy
from .budget_models import JobCertificateAuthorization
from .configuration import SolverConfiguration, canonical_json, digest
from .models import QualificationReport


def certificate_exclusion(implementation_id, config_id, authority):
    if implementation_id not in budget_policy.ALLOWLIST:
        return None
    if not authority:
        return "NUMERIC_POLICY_QUALIFICATION_REQUIRED"
    try:
        certificate = authority["certificate"]
        JobCertificateAuthorization(kind="job_certificate", qualification_id=certificate["qualification_id"],
                                    **authority)
        if (certificate["implementation_id"] != implementation_id or certificate["base_config_id"] != config_id
                or certificate["policy_id"] != budget_policy.POLICY_DEFINITION["policy_id"]
                or certificate["policy_hash"] != budget_policy.POLICY_HASH):
            return "NUMERIC_POLICY_AUTHORIZATION_INVALID"
        fingerprint = certificate["numeric_runtime_fingerprint_sha256"]
        if (digest(certificate["numeric_runtime_fingerprint"]) != fingerprint
                or fingerprint != budget_policy.numeric_runtime_fingerprint_hash()):
            return "NUMERIC_POLICY_ENVIRONMENT_MISMATCH"
    except (KeyError, TypeError, ValueError):
        return "NUMERIC_POLICY_AUTHORIZATION_INVALID"
    return None


def configuration_exclusion(config, report):
    if report.status != "qualified" or report.config_id != config.config_id:
        return "CATALOG_QUALIFICATION_REQUIRED"
    if report.environment != adapter.environment_id():
        return "SOLVER_CONFIGURATION_MISMATCH"
    try:
        installed = adapter.resolve_configuration(config.implementation_id, config.kwargs())
    except (ImportError, ValueError, OSError):
        return "SOLVER_CONFIGURATION_MISMATCH"
    if installed is None or installed.config_id != config.config_id:
        return "SOLVER_CONFIGURATION_MISMATCH"
    return None


def catalog_exclusion(item):
    """Return None only for a currently executable CatalogStore.list_configurations row."""
    if item.get("disabled") or item.get("implementation_disabled"):
        return "CATALOG_CONFIGURATION_DISABLED"
    if item.get("status") != "qualified":
        return item.get("reason") or "CATALOG_QUALIFICATION_REQUIRED"
    try:
        config = SolverConfiguration.model_validate_json(canonical_json(item["configuration"]))
        report = QualificationReport.model_validate_json(canonical_json(item["qualification"]))
        if config.config_id != item["config_id"] or config.implementation_id != item["implementation_id"]:
            return "SOLVER_CONFIGURATION_MISMATCH"
    except (KeyError, TypeError, ValueError):
        return "CATALOG_QUALIFICATION_REQUIRED"
    reason = configuration_exclusion(config, report)
    if reason:
        return reason
    if config.implementation_id in budget_policy.ALLOWLIST and item.get("budget_policy_status") != "qualified":
        return ("NUMERIC_POLICY_ENVIRONMENT_MISMATCH" if item.get("budget_policy_status") ==
                "NUMERIC_POLICY_ENVIRONMENT_MISMATCH" else "NUMERIC_POLICY_QUALIFICATION_REQUIRED")
    return certificate_exclusion(config.implementation_id, config.config_id, item.get("budget_policy_qualification"))
