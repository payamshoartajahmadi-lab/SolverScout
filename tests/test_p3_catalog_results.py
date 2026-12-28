from copy import deepcopy

from p_mc_optimizer.reporting import html_bytes
from p_mc_optimizer.reporting.catalog_result import catalog_result_html


def _saved_report():
    identifier = "mealpy:evolutionary_based.DE:OriginalDE"
    pilot = {"algorithm_id": identifier, "phase": "pilot", "config_id": "pilot-config",
             "effective_parameters": {"pop_size": 40}, "execution_status": "completed",
             "started_evaluations": 500, "objective_raw": -1}
    main = dict(pilot, phase="main", config_id="main-config", effective_parameters={"pop_size": 30}, objective_raw=-0.95)
    return {
        "schema_version": "2.0", "solution_status": "valid_best_found",
        "problem_revision": {"spec": {"objective": {"sense": "minimize", "source": {"expression": "x1*x2"}},
                                      "variables": [{"name": "x1", "type": "real", "lower": -1, "upper": 1}],
                                      "constraints": []}},
        "candidate_plan": {"candidates": [{"algorithm_id": identifier, "config_id": "proposed-config"}]},
        "trials": [pilot, main], "solution_origin": {"phase": "pilot", "execution_id": "pilot-origin"},
        "budget": {"max_objective_evaluations": 5502, "known_started": 5502, "charged_unknown": 0},
    }


def test_saved_catalog_projection_differentiates_proposal_pilot_and_main():
    report = _saved_report()
    before = deepcopy(report)
    html = catalog_result_html(report)
    proposal, pilot_and_main = html.split("نتایج پایلوت", 1)
    pilot, main = pilot_and_main.split("نتیجهٔ اجرای اصلی", 1)
    assert "proposed-config" in proposal and "pilot-config" not in proposal
    assert "pilot-config" in pilot and ">40<" in pilot and "main-config" not in pilot
    assert "main-config" in main and ">30<" in main
    assert "منشأ جواب تأییدشده · پایلوت" in main and "pilot-origin" in main
    assert "صورت‌بندی ثبت‌شده" in html and "کمینه‌سازی" in html and "x1*x2" in html
    assert "حساب ارزیابی‌های تابع هدف" in html and "5502" in html
    assert html in html_bytes(report).decode()
    assert report == before


def test_catalog_diagnostic_projection_preserves_missing_information():
    report = _saved_report()
    report.update(solution_status="validation_incomplete", trials=[report["trials"][0]], budget={"charged_unknown": 4})
    row = report["trials"][0]
    row.update(execution_status="unknown_outcome", started_evaluations=None, effective_parameters=None)
    report["problem_revision"]["spec"]["objective"]["source"]["expression"] = "<img onerror=alert(1)>"
    html = catalog_result_html(report)
    assert "نتیجه نامعلوم" in html and "ثبت نشده" in html
    assert "اجرای اصلی در شواهد این کار ثبت نشده است" in html
    assert "منشأ نقطهٔ ثبت‌شده" in html and "منشأ جواب تأییدشده" not in html
    assert "&lt;img" in html and "<img" not in html
