"""Verify that the shared P2 display distinguishes recorded pilot activity from ranking."""

import pytest

from p_mc_optimizer.reporting import html_bytes
from p_mc_optimizer.reporting.landscape import configuration_analysis_view


DE = "mealpy:evolutionary_based.DE:OriginalDE"
CONFIG = "b" * 64


def _report(trials=None, metrics=None):
    return {
        "schema_version": "2.0",
        "configuration_profile": {"landscape_features": {"sample_count": 492}},
        "configuration_decision": {"recommendations": [
            {"implementation_id": DE, "effective_config_id": CONFIG},
        ]},
        "solver_cards": [{"implementation_id": DE, "config_id": CONFIG}],
        "candidate_plan": {"candidates": [{"algorithm_id": DE, "config_id": CONFIG}]},
        "trials": trials or [],
        "decision": {"selection_status": "selected", "metrics": metrics or []},
    }


def _trial(replicate):
    trial_id = f"trial-{replicate}"
    execution_id = f"attempt-{replicate}"
    return {
        "implementation_id": DE, "algorithm_id": DE, "config_id": CONFIG, "phase": "pilot",
        "trial_id": trial_id, "execution_id": execution_id, "attempt_id": execution_id, "job_id": "job",
        "replicate_index": replicate, "problem_math_hash": "c" * 64, "evaluation_quota": 500,
        "execution_status": "completed", "termination_reason": "evaluation_budget",
        "started_evaluations": 500, "successful_evaluations": 500, "failed_evaluations": 0,
        "rejected_proposals": 0, "history_complete": True, "history_sha256": "a" * 64,
        "best": {"job_id": "job", "execution_id": execution_id, "trial_id": trial_id,
                 "problem_math_hash": "c" * 64, "status": "successful"},
    }


@pytest.mark.parametrize("status", [None, "running", "failed", "cancelled", "unknown_outcome"])
def test_p2_fix_never_claims_zero_start_pilot_was_compared(status):
    trial = {"implementation_id": DE, "config_id": CONFIG, "phase": "pilot"}
    if status is not None:
        trial |= {
            "trial_id": "reserved", "replicate_index": 0, "evaluation_quota": 500,
            "started_evaluations": 0, "execution_status": status,
        }
    report = _report([trial])
    assert "این تنظیم در مقایسهٔ روش‌ها اجرا شد" not in html_bytes(report).decode()
    view = dict(configuration_analysis_view(report))
    assert view["پایلوت‌های شروع‌شده"] == 0
    assert view["تکرارهای معتبر پایلوت"] == 0
    assert view["فهرست نامزدها"] == "این تنظیم در فهرست مؤثر این کار قرار داشت."
    assert ("محدودیت شواهد پایلوت" in view) == (status is None)


@pytest.mark.parametrize("case", ["ranked", "two_complete", "wrong_metric", "duplicate_repeat", "duplicate_id"])
def test_p2_fix_counts_only_exact_pilot_pair_and_checks_recorded_ranking(case):
    rows = [_trial(rep) for rep in range(3)]
    metric = {"algorithm_id": DE, "eligible": True, "trial_ids": [trial["trial_id"] for trial in rows]}
    if case == "two_complete":
        rows[2] |= {"execution_status": "unknown_outcome", "started_evaluations": 37}
    elif case == "wrong_metric":
        metric["trial_ids"][1] = "foreign-trial"
    elif case == "duplicate_repeat":
        rows[2]["replicate_index"] = 1
    elif case == "duplicate_id":
        rows[2]["trial_id"] = rows[1]["trial_id"]
        rows[2]["best"]["trial_id"] = rows[1]["trial_id"]
        metric["trial_ids"][2] = rows[1]["trial_id"]
    other = {**_trial(0), "config_id": "f" * 64, "execution_status": "cancelled", "started_evaluations": 0}
    report = _report([*rows, other], [metric, {"algorithm_id": "other", "eligible": True}])
    view = dict(configuration_analysis_view(report))
    assert view["پایلوت‌های شروع‌شده"] == (2 if case == "duplicate_repeat" else 3)
    assert view["تکرارهای معتبر پایلوت"] == {"two_complete": 2, "duplicate_repeat": 1, "duplicate_id": 1}.get(case, 3)
    assert ("این تنظیم در رتبه‌بندی معتبر پایلوت شرکت کرد" in html_bytes(report).decode()) == (case == "ranked")
    if case == "two_complete":
        assert view["پایلوت‌های با نتیجهٔ نامعلوم"] == 1


def test_p2_fix_explains_interrupted_analysis_from_measured_evidence_only():
    report = {"configuration_status": "interrupted", "configuration_reason": "USER_CANCELLED",
              "timing": {"elapsed_configuration_seconds": None}}
    view = dict(configuration_analysis_view(report))
    assert view["زمان ثبت‌شدهٔ تحلیل (ثانیه)"] == "نامعلوم"
    assert "پیش از ثبت نتیجه" in html_bytes(report).decode()
    assert "تحلیل به درخواست کاربر متوقف شد" in html_bytes(report).decode()
    assert "نمونه‌های معتبر پروفایل" not in html_bytes(report).decode()
