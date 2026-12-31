"""Synthetic P10 pre-solve and paired descriptive controls only."""

from copy import deepcopy
import json
from pathlib import Path

import pytest

from p_mc_optimizer.selector.product import SelectorError
from p_mc_optimizer.selector.replay import predict_fold, replay, synthetic_fixture, synthetic_report


EXAMPLE = Path(__file__).resolve().parents[1] / "docs/product/evidence/p6_evidence_selector/controls/example-three-neighbors.json"


@pytest.fixture
def example():
    return json.loads(EXAMPLE.read_text(encoding="utf-8"))


@pytest.fixture
def sample(example):
    fold, rows = synthetic_fixture(example)
    return fold | {"queries": fold["queries"][:1]}, rows[:2]


def test_p10_04_hidden_score_never_enters_pre_solve_decisions(example):
    fold, rows = synthetic_fixture(example)
    frozen = deepcopy(fold)
    before = replay([fold], rows)
    rows[0]["normalized_regret"] = "-99"
    rows[1]["normalized_regret"] = "999"
    after = replay([fold], rows)
    assert frozen == fold
    assert before["decisions"] == after["decisions"]
    assert before["comparisons"][0]["delta_vs_p5"] == "-3/20"
    assert after["comparisons"][0]["delta_vs_p5"] == "-1098"
    fold["training"][0]["options"][0]["outcomes"][0]["normalized_regret"] = "999"
    changed = predict_fold(fold)[0]
    assert changed["training_sha256"] != before["decisions"][0]["training_sha256"]
    assert changed["recommendation"]["solver_id"].endswith("OriginalABC")


@pytest.mark.parametrize("field", ["family", "instance_id", "problem_math_hash"])
def test_p10_04_train_test_intersection_rejected_even_for_renamed_problem(sample, field):
    fold, _ = sample
    fold["training"][0][field] = fold["queries"][0][field]
    with pytest.raises(SelectorError, match="TRAIN_TEST_LEAKAGE"):
        predict_fold(fold)


def test_p10_04_training_only_feature_transform_and_duplicate_independence(sample):
    fold, _ = sample
    original = predict_fold(fold)[0]
    fold["queries"][0]["features"]["quadratic_model_r2"] = -999  # constant in training
    changed = predict_fold(fold)[0]
    assert changed["neighbors"] == original["neighbors"]
    assert changed["training_sha256"] == original["training_sha256"]
    fold["queries"][0]["features"]["linear_model_r2"] = None
    assert predict_fold(fold)[0]["reason_code"] == "NO_OBSERVED_ACTIVE_FEATURE"
    fold["training"][1]["problem_math_hash"] = fold["training"][0]["problem_math_hash"]
    with pytest.raises(SelectorError, match="DUPLICATE_TRAINING_PROBLEM"):
        predict_fold(fold)


def test_p10_06_frozen_p6_ranking_and_coverage(example):
    report = synthetic_report(example)
    assert report == synthetic_report(example)
    assert report["scientific_result"] == "NOT_EVALUATED" and report["activation"] == "BLOCKED"
    assert report["controls"]["two_neighbors"] == "INSUFFICIENT_INDEPENDENT_NEIGHBORS"
    assert report["controls"]["one_option"] == "INSUFFICIENT_ELIGIBLE_OPTIONS"
    assert report["decisions"][0]["ranking"] == example["eligible_all"]["ranking"]
    assert [r["score_exact"] for r in report["controls"]["ranking"]] == ["3/20", "1/5", "1/4"]
    assert all(not d["applied"] for d in report["decisions"])
    proof = report["leakage_control"]
    assert proof["unchanged"] and proof["changed_held_out_score"] and proof["equivalent_problem_rejected"]
    assert report["coverage"] == [{
        "budget": 10000, "family": "toy-test", "total": 6, "eligible": 5, "recommended": 5,
        "abstained": 1, "failed": 1, "paired": 2, "unpaired": 4, "coverage": 1.0,
        "mean_selector_nr": "1/4", "mean_p5_nr": "1/4", "mean_delta_vs_p5": "0",
        "excluded_reasons": {"INSUFFICIENT_ELIGIBLE_OPTIONS": 1, "SELECTOR_NO_OBJECTIVE_VALUE": 1,
                             "SELECTOR_MISSING_OUTCOME": 1, "UNEQUAL_CHARGED_COST": 1},
    }]


def test_p10_06_needs_two_common_exact_options(sample):
    fold, _ = sample
    del fold["training"][0]["options"][0]
    del fold["training"][1]["options"][1]
    result = predict_fold(fold)[0]
    assert result["reason_code"] == "INSUFFICIENT_COMMON_OPTIONS" and result["recommendation"] is None
    assert len(result["neighbors"]) == 3
    fold["training"][2]["scope"]["remaining_seconds"] -= 1
    assert predict_fold(fold)[0]["reason_code"] == "INSUFFICIENT_INDEPENDENT_NEIGHBORS"
    assert predict_fold(fold | {"training": []})[0]["recommendation"] is None


@pytest.mark.parametrize("patch,reason", [
    ({"charged_fe": None}, "SELECTOR_INVALID_COST"),
    ({"charged_fe": 10001}, "SELECTOR_INVALID_COST"),
    ({"elapsed_seconds": True}, "SELECTOR_INVALID_COST"),
    ({"elapsed_seconds": 19}, "SELECTOR_INVALID_COST"),
    ({"elapsed_seconds": 199}, "UNEQUAL_CHARGED_COST"),
    ({"seed": 1406}, "SELECTOR_RUN_BINDING_MISMATCH"),
    ({"query_sha256": "a" * 64}, "SELECTOR_RUN_BINDING_MISMATCH"),
    ({"problem_math_hash": "1" * 64}, "SELECTOR_RUN_BINDING_MISMATCH"),
    ({"normalization_sha256": "f" * 64}, "NORMALIZATION_NOT_COMPARABLE"),
    ({"independently_verified": False}, "SELECTOR_UNVERIFIED_RESULT"),
    ({"run_status": "cancelled"}, "SELECTOR_CANCELLED"),
    ({"normalized_regret": "NaN"}, "SELECTOR_INVALID_NORMALIZED_REGRET"),
])
def test_unpaired_decisions_never_enter_quality_denominator(sample, patch, reason):
    fold, rows = sample
    rows[0].update(patch)
    report = replay([fold], rows)
    assert report["comparisons"][0]["reason_code"] == reason
    assert report["coverage"][0]["paired"] == 0
    assert report["coverage"][0]["mean_selector_nr"] is None
    assert report["coverage"][0]["mean_p5_nr"] is None
    assert report["coverage"][0]["mean_delta_vs_p5"] is None
    assert report["scientific_result"] == "NOT_EVALUATED"


def test_full_card_and_environment_binding_no_retrospective_p5(sample):
    fold, rows = sample
    rows[0]["product_option"]["parameters"]["pop_size"] = 40
    assert replay([fold], rows)["comparisons"][0]["reason_code"] == "SELECTOR_RUN_BINDING_MISMATCH"
    rows[0]["product_option"]["parameters"]["pop_size"] = 30
    rows[1]["scope"]["environment_fingerprint"] = "f" * 64
    assert replay([fold], rows)["comparisons"][0]["reason_code"] == "P5_RUN_BINDING_MISMATCH"
    assert replay([fold], rows[:1])["comparisons"][0]["reason_code"] == "P5_MISSING_OUTCOME"
    assert replay([fold], [])["coverage"][0]["unpaired"] == 1
    fold["queries"][0]["p5"] = None
    assert replay([fold], rows)["comparisons"][0]["reason_code"] == "MISSING_P5_CHOICE"


def test_numeric_failure_retained_and_no_clipping(sample):
    fold, rows = sample
    rows[0].update(run_status="timed_out", normalized_regret="7/4")
    report = replay([fold], rows)
    assert report["coverage"][0]["failed"] == report["coverage"][0]["paired"] == 1
    assert report["coverage"][0]["mean_delta_vs_p5"] == "3/2"


def test_folds_separate_budget_family_and_no_eligible_denominator(sample):
    fold, rows = sample
    other, larger = deepcopy(fold), deepcopy(fold)
    other["queries"][0].update(family="another", problem_math_hash="8" * 64,
                               instance_id="instance-8", decision_ref="another-1405")
    other["training"].pop()
    larger["queries"][0].update(decision_ref="larger-1405", eligible=[], p5=None)
    for item in larger["training"] + larger["queries"]:
        item["scope"].update(total_fe=20000, remaining_fe=19500)
    summary = replay([fold, other, larger], rows)["coverage"]
    assert [(r["budget"], r["family"], r["paired"], r["coverage"]) for r in summary] == [
        (10000, "another", 0, 0), (10000, "toy-test", 1, 1), (20000, "toy-test", 0, None)]
    with pytest.raises(SelectorError, match="DUPLICATE_FOLD"):
        replay([fold, fold], rows)
    other["queries"][0]["problem_math_hash"] = fold["queries"][0]["problem_math_hash"]
    with pytest.raises(SelectorError, match="INCONSISTENT_PROBLEM_IDENTITY"):
        replay([fold, other], rows)


def test_no_source_run_on_both_sides_of_fold(sample):
    fold, rows = sample
    rows[0]["source_ref"] = fold["training"][0]["options"][0]["outcomes"][0]["source_ref"]
    with pytest.raises(SelectorError, match="TRAIN_TEST_LEAKAGE"):
        replay([fold], rows)


def test_observed_labels_and_ambiguous_results_rejected(sample):
    fold, rows = sample
    with pytest.raises(SelectorError, match="SYNTHETIC_FOLD_REQUIRED"):
        predict_fold(fold | {"data_kind": "observed"})
    with pytest.raises(SelectorError, match="UNKNOWN_HELD_OUT_RESULT"):
        replay([fold], [rows[0] | {"data_kind": "observed"}])
    with pytest.raises(SelectorError, match="DUPLICATE_HELD_OUT_RESULT"):
        replay([fold], [*rows, rows[0] | {"source_ref": "retry", "normalized_regret": "0"}])
    with pytest.raises(SelectorError, match="DUPLICATE_HELD_OUT_RESULT"):
        replay([fold], [rows[0], rows[1] | {"source_ref": rows[0]["source_ref"]}])
    fold["queries"][0]["normalized_regret"] = "0"
    with pytest.raises(SelectorError, match="QUERY_EVIDENCE_INVALID"):
        predict_fold(fold)
