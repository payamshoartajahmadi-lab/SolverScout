"""P10-04/05 checks on fixed, saved software fixtures only."""

from collections import Counter
import csv
import os
from pathlib import Path

import pytest

from scripts import p10_replay as replay


@pytest.fixture(scope="module")
def fixtures():
    location = os.getenv("P6_FIXTURE_DIR")
    if not location:
        pytest.skip("Set P6_FIXTURE_DIR to the saved E2/input with F/input alongside E2")
    return Path(location).resolve().parents[1]


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as stream:
        return list(csv.DictReader(stream))


@pytest.fixture(scope="module")
def output(tmp_path_factory, fixtures):
    root = tmp_path_factory.mktemp("p10") / "replay"
    args = ["--fixtures-dir", str(fixtures), "--output-dir", str(root)]
    assert replay.main(args) == 0
    assert replay.main(args) == 2  # no overwrite
    return root


def test_p10_04_heldout_outcome_is_hidden(output):
    probes = replay.p4._load_json(output / "leakage_control.json")
    for name in ("E2", "F"):
        probe = probes[name]
        assert probe["training_sha256_before"] == probe["training_sha256_after"]
        assert probe["unchanged"] is True and probe["before"] == probe["after"]


def test_p10_04_equivalent_instance_under_another_id_is_rejected(output):
    probes = replay.p4._load_json(output / "leakage_control.json")
    for name in ("E2", "F"):
        rows = probes[name]["equivalent_problem_probes"]
        assert len({r["fold_id"] for r in rows}) == 8
        assert all(r["train_id"] != r["test_id"] and r["rejected"] == "TRAIN_TEST_LEAKAGE" for r in rows)


def test_replay_manifest_and_limits(output, fixtures):
    summary = replay.p4._load_json(output / "summary.json")
    assert summary["software"] == "PASS" and summary["scientific_result"] == "NOT_EVALUATED"
    assert summary["data_permission"] == "SYNTHETIC_TEST_ONLY" and summary["training_allowed"] is False
    assert summary["activation"] == "BLOCKED" and not any(summary["consumption"].values())
    assert summary["files"] == {p.name: replay.p4._fingerprint(p)
                                for p in output.iterdir() if p.name != "summary.json"}
    assert all(str(fixtures) not in p.read_text(encoding="utf-8") for p in output.iterdir())
    manifest = replay.p4._load_json(output / "input_manifest.json")
    assert set(manifest["fixtures"]) == {"E2", "F"}
    assert all(r["synthetic_index_references"] == 8640 for r in manifest["fixtures"].values())


@pytest.mark.parametrize("name", ["E2", "F"])
def test_p10_05_exact_r3_replay_and_r4_controls(output, name):
    summary = replay.p4._load_json(output / "summary.json")
    assert summary["fixtures"][name] == {"decisions": 720, "exact_r3_matches": 720}
    results = [r for r in read_csv(output / "decisions.csv") if r["fixture"] == name]
    assert len({r["decision_key"] for r in results}) == 720
    assert Counter(r["fold_id"] for r in results) == {
        f"{budget}|{family}": 90 for budget in replay.p4.BUDGETS for family in replay.p4.FAMILIES}
    # Independently compare every choice and its full canonical evidence to P6.
    prior = read_csv(replay.P6 / f"synthetic-{name}/r3_row_comparison.csv")
    for actual, expected in zip(results, prior, strict=True):
        assert actual["decision_key"] == expected["decision_key"]
        assert actual["actual_solver_id"] == actual["expected_solver_id"] == expected["expected_solver_id"]
        assert actual["match"] == "True" and actual["evidence_sha256"] == replay.p4._hash_text(expected["expected_evidence"])
        assert actual["p5_exclusion"] == replay.NO_PAIR
    folds = [r for r in read_csv(output / "folds.csv") if r["fixture"] == name]
    exclusions = [r for r in read_csv(output / "exclusions.csv") if r["fixture"] == name]
    assert len(folds) == len(exclusions) == 8
    assert all(int(r["excluded_decisions"]) == 90 and r["reason"] == replay.NO_PAIR for r in exclusions)
    for row in folds:
        assert row["train_instances"] == "27" and row["test_instances"] == row["r4_instance_pairs"] == "9"
        assert row["total"] == row["eligible"] == row["recommended"] == row["exact_r3_matches"] == "90"
        assert row["failed"] == row["abstained"] == row["p5_comparable_pairs"] == "0"
        assert row["coverage"] == "1.0" and row["p5_delta_nr"] == ""
    budgets = [r for r in summary["budgets"] if r["fixture"] == name]
    assert {r["budget"] for r in budgets} == {10000, 20000}
    for row in budgets:
        assert row["total"] == row["eligible"] == row["recommended"] == row["exact_r3_matches"] == 360
        assert row["gate1"] == "PASS" and row["gate2"] == row["p5_status"] == "NOT_EVALUATED"
        assert row["gate2_simulated_raw"] == row["gate2_simulated_holm"] == ("FAIL" if name == "F" else "PASS")
        assert row["r4_instance_pairs"] == 36 and row["p5_comparable_pairs"] == 0
        assert row["p5_unpaired"] == 360 and row["p5_delta_nr"] is None
        assert row["mean_policy_nr_exact"] == ("7/20" if name == "F" else "1/20")
        assert row["mean_sbs_nr_exact"] == ("7/20" if name == "F" else "1/4")
        assert row["mean_vbs_nr_exact"] == "1/20"


def test_replay_rejects_unbound_input_before_opening_matrix(tmp_path, monkeypatch, capsys):
    source, output = tmp_path / "fixtures", tmp_path / "result"
    sample = source / "E2/input"
    sample.mkdir(parents=True)
    (sample / replay.p6.INPUT_NAMES["matrix"]).write_text("unexpected content", encoding="utf-8")
    monkeypatch.setattr(replay.p6, "indexed_rows", lambda *_: pytest.fail("unbound source decoded"))
    assert replay.main(["--fixtures-dir", str(source), "--output-dir", str(output)]) == 2
    assert "SOURCE_INPUT_HASH_MISMATCH" in capsys.readouterr().err and not output.exists()


@pytest.mark.parametrize("changed", ["gate2_simulated_raw", "gate2_simulated_holm", "comparisons"])
def test_negative_control_cannot_be_promoted_or_lose_holm_comparisons(changed):
    root = replay.P4 / "p4-F"
    science = replay.p4._load_json(root / "scientific_decision.json")
    stats = replay.p4._load_json(root / "analysis/statistics.json")
    if changed == "comparisons":
        stats["comparisons"].pop()
    else:
        science["budgets"]["10000"][changed] = stats["budgets"]["10000"][changed] = "PASS"
        for row in stats["comparisons"]:
            if row["budget"] == 10000 and row["policy"] == "ela_knn":
                row[changed] = "PASS"
    with pytest.raises(replay.p6.IntakeError) as error:
        replay.gate_results("F", 10000, science, stats,
                            {"r4_instance_pairs": 36, "mean_improvement_exact": "0", "ratio_of_sums_exact": "0"})
    assert error.value.code == ("R4_COMPARISON_SET_CHANGED" if changed == "comparisons" else "R4_CONTROL_CHANGED")


def test_same_recommendation_with_altered_neighbor_evidence_fails(fixtures, monkeypatch):
    from p_mc_optimizer.selector import knn

    original = knn.predict_r3

    def change_evidence(*args):
        prediction = original(*args)
        prediction["evidence"]["neighbors"][0]["distance_squared"] += 1
        return prediction

    monkeypatch.setattr(knn, "predict_r3", change_evidence)
    with pytest.raises(replay.p6.IntakeError) as error:
        replay.replay(fixtures, "E2")
    assert error.value.code == "R3_PREDICTIONS_MISMATCH"
