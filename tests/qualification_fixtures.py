"""Synthetic qualification ledgers for admission tests that never run a solver."""

from p_mc_optimizer.catalog import store as storage
from p_mc_optimizer.catalog.models import QualificationCheck, QualificationReport
from p_mc_optimizer.catalog.qualification import QUALIFICATION_CASES, QUALIFICATION_FE_PER_CHECK


def passed_check(name, quota):
    fault = name == "controlled_failure"
    return QualificationCheck(
        check=name, status="passed", started_evaluations=1 if fault else quota, charged_unknown=0,
        history_sha256="a" * 64, outcome="OBJECTIVE_EVALUATION_FAILED" if fault else "evaluation_budget",
        elapsed_seconds=0,
    )


def base_report(config, *, reserve, finish, rejected=False, **kwargs):
    checks = []
    for name, *_ in QUALIFICATION_CASES:
        reserve(name, QUALIFICATION_FE_PER_CHECK)
        check = passed_check(name, QUALIFICATION_FE_PER_CHECK)
        if rejected:
            check = check.model_copy(update={"status": "failed", "started_evaluations": 1})
        finish(check)
        checks.append(check)
        if rejected:
            break
    return QualificationReport(
        config_id=config.config_id, status="rejected" if rejected else "qualified",
        checks=tuple(checks), pilot_500_compatible=not rejected, environment=storage.environment_id(),
    )
