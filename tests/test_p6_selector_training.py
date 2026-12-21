"""Offline P6 intake and exact R3 reproduction; no solver, evaluator or model calls."""

from copy import deepcopy
from datetime import datetime, timezone
import csv
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts import p6_selector_training as p6


ROOT = Path(__file__).resolve().parents[1]
PUBLIC = ROOT / "docs/product/evidence/p4_selection_evaluation"
CUTOFF = "2026-12-20T09:32:30.151151+00:00"


@pytest.fixture(scope="module")
def research():
    root = os.getenv("P6_RESEARCH_DIR")
    if not root:
        pytest.skip("Set P6_RESEARCH_DIR to the clean pinned R4 worktree for exact replay")
    path = Path(root).resolve()
    assert p6.p4._checkout(path) == {"commit": p6.p4.ANALYZER_SHA, "dirty": False}
    return path


@pytest.fixture(scope="module")
def fixture_dir(research, tmp_path_factory):
    location = os.getenv("P6_FIXTURE_DIR")
    if location:
        path = Path(location).resolve()
    else:
        destination = tmp_path_factory.mktemp("p6-fixtures") / "reconstructed"
        subprocess.run([sys.executable, "-B", str(PUBLIC/"research-examples/generate_synthetic_examples.py"),
                        str(research), str(destination)], check=True, env={**os.environ, "OPENBLAS_NUM_THREADS": "1"})
        path = destination/"E2/input"
    expected = json.loads((PUBLIC/"research-examples/E2/fixture.json").read_text())["inputs"]
    for name, binding in expected.items():
        assert p6.p4._fingerprint(path/name) == {"status": "READ", **binding}
    return path


def invoke(tmp, research, kind, evidence, *, inputs=None, more=()):
    output = tmp/"out"
    args = ["--data-kind", kind, "--p4-dir", str(evidence), "--research-dir", str(research),
            "--output-dir", str(output), "--cutoff", CUTOFF]
    if inputs:
        args += ["--input-dir", str(inputs)]
    result = p6.main([*args, *more])
    return result, output


def read_csv(path):
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def export(name, *, records=None, rows=None, source=None):
    location = os.getenv("P6_EVIDENCE_DIR")
    if not location:
        return
    target = Path(location)/"training_probes"/name
    target.mkdir(parents=True, exist_ok=False)
    if records is not None:
        p6.p4._write_json(target/"control.json", records)
    if rows is not None:
        p6.p4._write_csv(target/"exclusions.csv", p6.EXCLUSION_FIELDS, rows)
    if source:
        shutil.copytree(source, target, dirs_exist_ok=True)


def test_observed_p4_blocked_and_synthetic_mislabel_rejected(tmp_path, research):
    code, output = invoke(tmp_path/"actual", research, "observed", PUBLIC/"p4-observed-blocked")
    assert code == 2
    manifest = json.loads((output/"model_manifest.json").read_text())
    assert manifest["status"] == "BLOCKED" and manifest["training_status"] == "NOT_RUN"
    assert manifest["product_loadable"] is False and manifest["actual_training_authorized"] is False
    assert {row["reason"] for row in read_csv(output/"exclusions.csv")} >= {"AUTHORIZATION_REQUIRED", "TRAINING_INDEX_REQUIRED"}
    assert not (output/"training_folds.json").exists() and not (output/"product_candidate").exists()
    activation = json.loads((output/"activation.json").read_text())
    assert all(value["gate2_simulated_raw"] == value["gate2_simulated_holm"] == "FAIL"
               for value in activation["p4_synthetic_negative_control_F"]["budgets"].values())
    export("missing_authorization", source=output)
    code, output = invoke(tmp_path/"mislabel", research, "observed", PUBLIC/"p4-E2")
    assert code == 2 and "DATA_KIND_MISMATCH" in {row["reason"] for row in read_csv(output/"exclusions.csv")}
    export("synthetic_mislabel", source=output)


def test_changed_hash_refused_before_reconstruction(tmp_path, research, fixture_dir):
    changed = tmp_path/"changed.json"
    changed.write_bytes((fixture_dir/p6.INPUT_NAMES["metadata"]).read_bytes()+b"\n")
    code, output = invoke(tmp_path/"hash", research, "synthetic-contract", PUBLIC/"p4-E2", inputs=fixture_dir,
                          more=("--metadata", str(changed)))
    assert code == 2
    assert "SOURCE_INPUT_HASH_MISMATCH" in {row["reason"] for row in read_csv(output/"exclusions.csv")}
    assert not (output/"training_folds.json").exists()
    export("changed_input_hash", source=output)


def test_cutoff_protects_later_snapshot(tmp_path, research):
    code, output = invoke(tmp_path, research, "observed", PUBLIC/"p4-observed-blocked", more=("--cutoff", "2025-01-01T00:00:00+00:00"))
    assert code == 2 and "AFTER_DATA_CUTOFF" in {row["reason"] for row in read_csv(output/"exclusions.csv")}


def test_duplicate_source_reference_counted_once_and_changed_reference_rejected():
    record = {"fold_id":"10000|sphere", "budget":10000, "test_family":"sphere", "instance_id":"ackley_5d_0",
              "seed":1405, "solver_id":"de.original", "algorithm_id":"de.original", "config_id":"de.default.v1",
              "run_key":"ackley_5d_0|de.original|10000|1405", "matrix_sha256":"a"*64, "source_line":1, "profile_sha256":"b"*64}
    rejected = []
    accepted = p6.validate_training_index([record, deepcopy(record)], [record], rejected)
    assert accepted == [record] and [row["reason"] for row in rejected] == ["DUPLICATE_SOURCE_REFERENCE"]
    with pytest.raises(p6.IntakeError, match=record["run_key"]) as error:
        p6.validate_training_index([{**record, "profile_sha256":"f"*64}], [record], [])
    assert error.value.code == "TRAINING_INDEX_BINDING_MISMATCH"
    with pytest.raises(p6.IntakeError) as error:
        p6.validate_training_index([], [record], [])
    assert error.value.code == "TRAINING_INDEX_INCOMPLETE"
    export("duplicate_reference", records={"data_kind":"synthetic_contract", "input_count":2, "admitted_count":len(accepted),
                                           "admitted":accepted, "changed_and_missing_rejected": True}, rows=rejected)


def test_equivalent_problem_hash_does_not_cross_family_fold():
    instances = {f"{family}_{index}": (f"{family}-math-{index}", family, 5)
                 for family in p6.p4.FAMILIES for index in range(9)}
    fold = {"test_family":"sphere", "fold_id":"10000|sphere", "seeds":list(p6.p4.SEEDS),
            "train_ids":[key for key, row in instances.items() if row[1]!="sphere"],
            "test_ids":[key for key,row in instances.items() if row[1]=="sphere"]}
    p6.check_fold(fold, instances)
    instances[fold["train_ids"][0]] = (instances[fold["test_ids"][0]][0], "ackley", 5)
    with pytest.raises(p6.IntakeError) as error:
        p6.check_fold(fold, instances)
    assert error.value.code == "TRAIN_TEST_LEAKAGE"
    export("equivalent_hash", records={"data_kind":"synthetic_contract", "fold":fold, "reason":error.value.code})


def test_missing_method_or_outcome_never_imputed_to_zero():
    group = {("x",10000,1405,solver): {"profile_sha256":"a"*64,"row":{"run_key":solver,"normalized_regret":0.6,
             "budget_accounting_valid":True,"objective_evaluation_budget":10000,"objective_evaluations_charged_total":9950}}
             for solver in p6.p4.SOLVERS}
    assert len(p6.source_group(group,"x",10000,1405)) == 4
    one = dict(group)
    one.pop(("x",10000,1405,p6.p4.SOLVERS[0]))
    with pytest.raises(p6.IntakeError) as error:
        p6.source_group(one,"x",10000,1405)
    assert error.value.code == "UNMATCHED_METHOD_GROUP"
    group[("x",10000,1405,p6.p4.SOLVERS[0])]["row"]["normalized_regret"] = None
    with pytest.raises(p6.IntakeError) as error:
        p6.source_group(group,"x",10000,1405)
    assert error.value.code == "INCOMPLETE_COMPARABLE_OUTCOME"


def test_same_named_de_pop_size_40_rejected_from_pop_size_30_source():
    card = {"algorithm_id":"de.original", "config_id":"de.default.v1", "configuration_snapshot":{"pop_size":30}}
    row = {"research_card":card,"research_card_sha256":p6.canonical_hash(card),"product_option":{"parameters":{"pop_size":40}}}
    with pytest.raises(p6.IntakeError) as error:
        p6.reviewed_mapping({"rows":[row]}, {}, {"de.original":card})
    assert error.value.code == "EFFECTIVE_CONFIGURATION_MISMATCH"
    rows = []
    p6.exclusion(rows, error.value.code, error.value.detail, scope="mapping")
    export("different_population", rows=rows, records={"data_kind":"synthetic_contract", "research_population":30,"product_population":40})


def test_exact_p4_synthetic_replay_with_renamed_input_is_non_loadable(tmp_path, research, fixture_dir):
    renamed = tmp_path/"renamed-source.jsonl"
    shutil.copyfile(fixture_dir/p6.INPUT_NAMES["matrix"], renamed)
    assert p6.p4._fingerprint(renamed) == p6.p4._fingerprint(fixture_dir/p6.INPUT_NAMES["matrix"])
    code, output = invoke(tmp_path/"replay", research, "synthetic-contract", PUBLIC/"p4-E2", inputs=fixture_dir,
                          more=("--matrix",str(renamed)))
    assert code == 0
    manifest = json.loads((output/"model_manifest.json").read_text())
    assert manifest["status"] == "SYNTHETIC_CONTRACT_COMPLETE" and manifest["data_kind"] == "synthetic_contract"
    assert manifest["product_loadable"] is False and manifest["actual_training_authorized"] is False
    assert not (output/"product_candidate").exists() and manifest["activation"] == "BLOCKED"
    rows = read_csv(output/"r3_row_comparison.csv")
    assert len(rows) == 720 and all(row["match"] == "True" for row in rows)
    assert len(read_csv(output/"synthetic_index.csv")) == 8640
    folds = json.loads((output/"training_folds.json").read_text())["folds"]
    assert len(folds) == 8
    assert all(len(fold["train_ids"])==27 and len(fold["test_ids"])==9 and
               not set(fold["train_ids"]) & set(fold["test_ids"]) and
               all(len(profiles)==10 and all(set(profile)==set(p6.p4.FEATURES) for profile in profiles)
                   for profiles in fold["training_profiles"].values()) for fold in folds)
    leakage = json.loads((output/"leakage_control.json").read_text())
    assert leakage["unchanged"] and leakage["before"] == leakage["after"]
    assert leakage["training_sha256_before"] == leakage["training_sha256_after"]
    export("renamed_source", records={"data_kind":"synthetic_contract", "matrix_sha256":p6.p4._fingerprint(renamed)["sha256"],
                                      "rows_matched":len(rows),"folds":len(folds),"index_count":8640,"leakage_control":leakage})


def test_reviewed_scope_requires_exact_cost_ledger_and_timestamp(tmp_path):
    run_key = "sphere_5d_0|abc.original|10000|1405"
    group = {"dimension":5,"total_fe":10000,"profile_fe":500,"remaining_fe":9500,"total_seconds":300,
             "remaining_seconds":270,"environment_fingerprint":"a"*64,"evaluator_version":"1.0","objective_sense":"minimize"}
    row = {"fold_id":"10000|ackley", "instance_id":"sphere_5d_0","budget":10000,"seed":1405,"solver_id":"abc.original",
           "run_key":run_key,"profile_sha256":"b"*64}
    source = {"job_id":"job-one","problem_math_hash":"c"*64,"dimensions":5,"budget":10000}
    ledger = {"schema_version":p6.LEDGER_SCHEMA,"run_key":run_key,"job_id":"job-one","problem_math_hash":"c"*64,
              "profile_sha256":"b"*64,"observed_at_utc":"2026-12-19T12:00:00+00:00","scope":group,
              "complete_accounting":True,"preflight_fe":8,"profile_sample_fe":492,"charged_fe_at_decision":500,
              "elapsed_seconds_at_decision":20,"reserved_verification_seconds":10}
    ledger_path = tmp_path/"ledger.json"
    ledger_path.write_text(json.dumps(ledger))
    manifest = {"schema_version":p6.SCOPE_SCHEMA,"data_kind":"observed","matrix_sha256":"d"*64,"mapping_sha256":"e"*64,
                "permission_ref":"test fixture","review_ref":"test fixture","authorized_at":"2026-12-19T00:00:00+00:00",
                "reviewed_at":"2026-12-19T12:00:00+00:00","training_fold_id":row["fold_id"],
                "ledgers":[{"run_key":run_key,"file":ledger_path.name,"sha256":p6.p4._fingerprint(ledger_path)["sha256"]}]}
    manifest_path = tmp_path/"scope.json"
    manifest_path.write_text(json.dumps(manifest))
    indexed = {("sphere_5d_0",10000,1405,"abc.original"):{"row":source}}
    args = (manifest_path,"e"*64,"d"*64,[row],indexed,datetime.fromisoformat(CUTOFF))
    fold, ledgers, hashes = p6.read_scope_ledgers(*args)
    assert fold == row["fold_id"] and ledgers == {run_key:group} and hashes[run_key]["status"] == "READ"
    ledger["elapsed_seconds_at_decision"] = 19
    ledger_path.write_text(json.dumps(ledger))
    with pytest.raises(p6.IntakeError) as error:
        p6.read_scope_ledgers(*args)
    assert error.value.code == "SCOPE_LEDGER_HASH_MISMATCH"
    manifest["ledgers"][0]["sha256"] = p6.p4._fingerprint(ledger_path)["sha256"]
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(p6.IntakeError) as error:
        p6.read_scope_ledgers(*args)
    assert error.value.code == "SCOPE_TIME_UNVERIFIED"


def test_candidate_serialization_mock_loader_only(tmp_path, monkeypatch):
    """Test the future approved artifact wire shape; no actual observed artifact or installation."""
    from p_mc_optimizer.selector import artifacts

    fold = "10000|ackley"
    scope = {"dimension":5,"total_fe":10000,"profile_fe":500,"remaining_fe":9500,"total_seconds":300,
             "remaining_seconds":270,"environment_fingerprint":"a"*64,"evaluator_version":"1.0","objective_sense":"minimize"}
    mapping_index, index_rows, indexed, ledger_scopes = {}, [], {}, {}
    for pos, solver in enumerate(("abc.original", "de.original")):
        option = {"solver_id":f"mealpy:mock:{solver}","implementation_id":f"mealpy:mock:{solver}","config_id":str(pos+1)*64,
                  "catalog_hash":"b"*64,"version":"3.0.3","parameters":{"pop_size":30}}
        mapping_index[(p6.canonical_hash(scope),(option["implementation_id"],option["config_id"],option["catalog_hash"]))] = {
            "research_card":{"algorithm_id":solver,"config_id":solver},"product_option":option}
        for instance_index in range(3):
            instance = f"mock_instance_{instance_index}"
            for seed in p6.p4.SEEDS:
                ref = f"{instance}|{solver}|10000|{seed}"
                index_rows.append({"fold_id":fold,"budget":10000,"test_family":"ackley","instance_id":instance,"seed":seed,
                                   "solver_id":solver,"algorithm_id":solver,"config_id":solver,"run_key":ref,
                                   "matrix_sha256":"c"*64,"source_line":len(index_rows)+1,"profile_sha256":"d"*64})
                indexed[(instance,10000,seed,solver)] = {"row":{"seed":seed,"run_key":ref,"problem_math_hash":str(instance_index+1)*64,
                    "normalized_regret":0.1,"run_status":"completed","normalization_error":None},"features":dict.fromkeys(p6.p4.FEATURES,0.2),
                    "profile_sha256":"d"*64}
                ledger_scopes[ref] = scope
    authorization = tmp_path/"auth.json"
    authorization.write_text('{}')
    p4_dir = tmp_path/"p4"
    (p4_dir/"handoff").mkdir(parents=True)
    (p4_dir/"handoff/eligibility.json").write_text('{}')
    monkeypatch.setattr(artifacts,"_authorized",lambda *_:"c"*64)
    monkeypatch.setattr(artifacts,"_training_index",lambda *_:{})
    checked = []
    monkeypatch.setattr(artifacts,"_validate_training",lambda training,*_:checked.append(training))
    def fake_loader(root, settings):
        artifact = root/"selector/models"/settings["model_version"]
        manifest = json.loads((artifact/"model_manifest.json").read_text())
        assert manifest["activation"] == "observe_only" and manifest["product_loadable"] is True
        assert all(p6.p4._fingerprint(artifact/name)["sha256"] == checksum for name,checksum in manifest["files"].items())
        assert p6.p4._fingerprint(artifact/"model_manifest.json")["sha256"] == settings["model_manifest_sha256"]
        return SimpleNamespace(groups=json.loads((artifact/"training.json").read_text())["rows"])
    monkeypatch.setattr(artifacts,"load_model",fake_loader)
    output = tmp_path/"private-contract-test"
    output.mkdir()
    candidate = p6.prepare_observation_candidate(output,SimpleNamespace(authorization=authorization,p4_dir=p4_dir),{"eligible":{}},
                indexed,index_rows,{"rows":[]},mapping_index,(fold,ledger_scopes,{}),[])
    assert candidate["status"] == "PREPARED_OBSERVE_ONLY" and candidate["groups"] == 3 and not candidate["settings_changed"]
    assert len(checked)==1 and len(checked[0]["rows"])==3 and all(len(row["options"])==2 for row in checked[0]["rows"])
    assert not list(output.rglob("settings.json"))
    # Do not publish the mock artifact or let its label represent observed provenance.
    shutil.rmtree(output)
    export("candidate_wire_contract", records={"data_kind":"synthetic_contract", "status":"MOCK_ONLY_PASS", "groups":3,
                                                "actual_observed_artifact_created":False,"settings_changed":False})
