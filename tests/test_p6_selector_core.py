"""Pure P6 contract tests. No observed source, solver, objective or model call."""

from copy import deepcopy
import csv
from hashlib import sha256
from io import StringIO
import json
import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from p_mc_optimizer.catalog.configuration import digest
from p_mc_optimizer.profiling.configuration import ConfigurationProfile
from p_mc_optimizer.profiling.landscape_interpreter import interpret_landscape
from p_mc_optimizer.selector import POLICY_SHA256, POLICY_VERSION, SelectorSettings, _profile, _scope, load_settings, observe, save_settings
from p_mc_optimizer.selector.artifacts import _training_index, load_model
from p_mc_optimizer.selector.knn import FEATURES, R3_SOLVERS, fit_r3, predict_r3
from p_mc_optimizer.selector.product import SelectorError, score_product


DE = "mealpy:evolutionary_based.DE:OriginalDE"
PSO = "mealpy:swarm_based.PSO:OriginalPSO"
ABC = "mealpy:swarm_based.ABC:OriginalABC"
JOB = "11111111-1111-4111-8111-111111111111"
PROFILE = "22222222-2222-4222-8222-222222222222"
PROBLEM = "33333333-3333-4333-8333-333333333333"
ENVIRONMENT = "e" * 64
SCOPE = {"dimension": 5, "total_fe": 10_000, "profile_fe": 500, "remaining_fe": 9500, "total_seconds": 300,
         "remaining_seconds": 280, "environment_fingerprint": ENVIRONMENT, "evaluator_version": "1.0", "objective_sense": "minimize"}


def features(value):
    return dict.fromkeys(FEATURES, None) | {"linear_model_r2": value, "quadratic_model_r2": 0.9}


def card(name, checksum, population=30):
    return {"solver_id": name, "implementation_id": name, "config_id": checksum * 64, "catalog_hash": "a" * 64,
            "version": "3.0.3", "parameters": {"pop_size": population}}


CARDS = [card(DE, "d"), card(PSO, "b"), card(ABC, "c")]


def group(i, value, scores, *, scope=SCOPE):
    return {"instance_id": f"instance-{i}", "problem_math_hash": str(i) * 64, "scope": dict(scope),
            "profiles": [{"seed": seed, "features": features(value), "profile_sha256": digest([i, seed, value])}
                         for seed in (1405, 1406)],
            "options": [{"product_option": deepcopy(option), "research_solver_id": method,
                         "research_config_id": f"{method}.test", "outcomes": [
                             {"seed": seed, "normalized_regret": score, "run_status": "completed",
                              "normalization_error": None, "source_ref": f"instance-{i}|{method}|{seed}"}
                             for seed in (1405, 1406)]}
                        for option, method, score in zip(CARDS, ("de.original", "pso.original", "abc.original"), scores, strict=True)]}


def example():
    return [group(1, .2, ("0.10", "0.25", "0.20")), group(2, .4, ("0.20", "0.30", "0.10")),
            group(3, .7, ("0.15", "0.20", "0.30"))]


def export(name, data):
    destination = os.getenv("P6_EVIDENCE_DIR")
    if destination:
        root = Path(destination)
        root.mkdir(parents=True, exist_ok=True)
        (root / name).write_text(json.dumps({"data_kind": "synthetic_contract_fixture", **data},
                                            indent=2, allow_nan=False) + "\n", encoding="utf-8")


def route(**changes):
    eligible = [option | {"configuration_status": "qualified", "evaluation_accounting": "metered"} for option in CARDS]
    payload = {"schema_version": "routing_decision.v1", "job_id": JOB, "problem_ref": PROBLEM,
               "problem_sha256": "1" * 64, "problem_revision": 1,
               "environment_fingerprint": ENVIRONMENT, "frozen_environment_fingerprint": ENVIRONMENT,
               "routing_requirement": "global_approximate", "decision": "dispatch", "family": "bounded_continuous",
               "evidence": {"representation": "expression", "objective_count": 1, "objective_senses": ["minimize"],
                            "variable_count": 5, "variable_type_counts": {"real": 5}, "constraint_count": 0,
                            "finite_bound_count": 5, "distinct_finite_bound_count": 5,
                            "deterministic": True, "bounded_catalog_compatible": True},
               "remaining_budget": {"objective_evaluations": 9500, "compute_seconds": 280, "active_seconds": 300},
               "hard_fe": True, "eligible": eligible, "excluded": [], "recommended": None, "question_fa": None}
    payload.update(changes)
    return payload | {"ref": "routing-ref", "kind": "routing_decision", "sha256": digest(payload)}


def profile_record(*, problem_revision=1):
    source = {"job_id": JOB, "execution_id": "44444444-4444-4444-8444-444444444444",
              "history_artifact_id": "55555555-5555-4555-8555-555555555555", "history_sha256": "5" * 64,
              "sampling_seed": 1405, "expected_count": 492, "preflight_evaluations": 8,
              "problem_ref": PROBLEM, "problem_revision": problem_revision, "problem_sha256": "1" * 64}
    landscape = {"schema_version": "ela.v1", "sample_count": 492, "dimension": 5, "valid": True,
                 "objective_coefficient_of_variation": None, "quadratic_r2_gain": None, "objective_correlation_max": None,
                 "variable_correlation_mean": None, "variable_correlation_max": None, "feature_status": {}}
    landscape.update(features(.3))
    scientific = {"schema_version": "configuration_profile.v1", "problem_math_hash": "9" * 64,
                  "evaluation_contract_hash": "8" * 64, "evaluator_version": "1.0", "objective_sense": "minimize",
                  "sample_evaluations": 492, "extraction_evaluations": 0,
                  "landscape_features": landscape, "landscape_interpretation": interpret_landscape(landscape)}
    payload = scientific | {"profile_ref": PROFILE, "source": source, "problem_revision_id": PROBLEM,
                            "extraction_seconds": 0.0, "scientific_sha256": digest(scientific | {"sampling_seed": 1405})}
    sealed = payload | {"sha256": digest(payload)}
    ConfigurationProfile.model_validate_json(json.dumps(sealed))
    record = {"configuration_profile": sealed, "brief": {"profile_ref": PROFILE, "problem_ref": PROBLEM,
              "problem_revision": problem_revision, "problem_sha256": "1" * 64, "history_artifact_ref": source["history_artifact_id"],
              "history_sha256": source["history_sha256"], "historical_objective_evaluations": 500, "status": "available"},
              "sample_stages": [{"phase": "preflight", "known_started": 8, "history_complete": True},
                                {"phase": "profile", "known_started": 492, "history_complete": True}]}
    return record | {"ref": PROFILE, "kind": "configuration_profile", "sha256": digest(record)}


def test_r3_training_seed_medians_imputation_constant_and_ties():
    profiles = {"a": [features(.1), features(.3)], "b": [features(None), features(None)],
                "c": [features(.5), features(.7)], "d": [features(.2), features(.2)]}
    labels = {name: dict.fromkeys(R3_SOLVERS, "1/5") for name in profiles}
    model = fit_r3(profiles, labels)
    linear = model.feature_statistics["linear_model_r2"]
    assert model.training["a"]["linear_model_r2"] == pytest.approx(.2)
    assert model.training["b"]["linear_model_r2"] is None
    assert linear["imputation_median"] == pytest.approx(.2)
    assert linear["missing_count"] == 1 and linear["missing_profile_count"] == 2
    assert model.feature_statistics["quadratic_model_r2"]["reason"] == "CONSTANT"
    assert model.feature_statistics["objective_skewness"]["reason"] == "ALL_MISSING"
    assert model.active_features == ("linear_model_r2",)
    result = predict_r3(model, features(.2))
    assert [row["instance_id"] for row in result["evidence"]["neighbors"]] == ["a", "b", "d"]
    assert result["evidence"]["solver_ties"] == list(R3_SOLVERS)
    assert result["evidence"]["scores_exact"] == dict.fromkeys(R3_SOLVERS, "1/5")
    assert result["solver_id"] == R3_SOLVERS[0]
    assert predict_r3(model, features(None))["reason"] == "NO_OBSERVED_ACTIVE_FEATURE"


def test_p6_05_example_exact_order_and_removed_de_uses_abc():
    groups = example()
    before = score_product(groups, CARDS, SCOPE, features(.4), "9" * 64)
    assert before["status"] == "OBSERVED"
    assert [(row["solver_id"], row["score_exact"]) for row in before["ranking"]] == [(DE, "3/20"), (ABC, "1/5"), (PSO, "1/4")]
    assert all(row["support_count"] == 3 for row in before["ranking"])
    after = score_product(groups, CARDS[1:], SCOPE, features(.4), "9" * 64)
    assert [row["solver_id"] for row in after["ranking"]] == [ABC, PSO]
    assert after["recommendation"]["config_id"] == CARDS[2]["config_id"]
    assert score_product(groups, CARDS, SCOPE, features(.4), "9" * 64) == before
    export("example-three-neighbors.json", {"input_groups": groups, "feature_query": features(.4),
                                             "eligible_all": before, "de_ineligible": after})


def test_hidden_query_outcome_is_not_used_and_new_configuration_has_no_history():
    rows = example() + [group(9, .4, ("0", "0", "0"))]
    before = score_product(rows, CARDS, SCOPE, features(.4), "9" * 64)
    for option in rows[-1]["options"]:
        for outcome in option["outcomes"]:
            outcome["normalized_regret"] = "999"
    assert score_product(rows, CARDS, SCOPE, features(.4), "9" * 64) == before
    new = card(DE, "7", 40)
    observed = score_product(rows, CARDS + [new], SCOPE, features(.4), "9" * 64)
    assert next(row for row in observed["options"] if row["config_id"] == new["config_id"])["status"] == "NO_HISTORY"
    assert observed["recommendation"]["config_id"] != new["config_id"]


def test_exact_option_same_name_and_identity_different_effective_parameters_cannot_score():
    changed = card(DE, "d", 40)
    result = score_product(example(), [changed, *CARDS[1:]], SCOPE, features(.3), "9" * 64)
    assert result["recommendation"]["solver_id"] == ABC
    assert next(row for row in result["options"] if row["solver_id"] == DE)["status"] == "NO_HISTORY"


@pytest.mark.parametrize("scope,reason", [
    (SCOPE | {"dimension": 10}, "DIMENSION_NOT_OBSERVED"),
    (SCOPE | {"environment_fingerprint": "f" * 64}, "ENVIRONMENT_NOT_COMPARABLE"),
    (SCOPE | {"total_fe": 20_000, "remaining_fe": 19_500}, "BUDGET_OR_SCOPE_NOT_COMPARABLE"),
    (SCOPE | {"remaining_seconds": 279}, "BUDGET_OR_SCOPE_NOT_COMPARABLE"),
])
def test_unseen_dimension_environment_budget_or_time_abstains(scope, reason):
    result = score_product(example(), CARDS, scope, features(.4), "9" * 64)
    assert result["reason_code"] == reason and result["recommendation"] is None


def test_single_method_and_distinct_mathematical_problems_required():
    rows = example()
    for row in rows:
        row["options"] = row["options"][:1]
    assert score_product(rows, CARDS, SCOPE, features(.4), "9" * 64)["reason_code"] == "INSUFFICIENT_INDEPENDENT_NEIGHBORS"
    duplicate = example()
    duplicate[1]["problem_math_hash"] = duplicate[0]["problem_math_hash"]
    with pytest.raises(SelectorError, match="DUPLICATE_TRAINING_PROBLEM"):
        score_product(duplicate, CARDS, SCOPE, features(.4), "9" * 64)


def test_missing_numeric_failure_is_not_zero_and_common_options_required():
    rows = example()
    for index, row in enumerate(rows):
        outcome = row["options"][index]["outcomes"][0]
        outcome.update(normalized_regret=None, run_status="failed", normalization_error="no_objective_value")
    result = score_product(rows, CARDS, SCOPE, features(.4), "9" * 64)
    assert result["status"] == "ABSTAINED" and result["reason_code"] == "INSUFFICIENT_COMMON_OPTIONS"
    assert len(result["neighbors"]) == 3 and not result["ranking"]


def test_default_observation_and_profile_status_do_not_create_model_or_compute(tmp_path):
    decision = route()
    actual = observe(tmp_path, decision, profile_record())
    assert actual["status"] == "ABSTAINED" and actual["reason_code"] == "NO_AUTHORIZED_TRAINING_DATA"
    assert actual["profile_status"] == "AVAILABLE" and actual["profile_ref"] == PROFILE
    assert actual["applied"] is False and actual["objective_evaluations"] == 0
    assert not (tmp_path / "selector").exists()
    stale = observe(tmp_path, decision, profile_record(problem_revision=2))
    assert stale["profile_status"] == "PROFILE_STALE" and stale["recommendation"] is None
    corrupted = profile_record() | {"sha256": "0" * 64}
    invalid = observe(tmp_path, decision, corrupted)
    assert invalid["profile_status"] == "PROFILE_EVIDENCE_INVALID"
    single_method = example()
    for row in single_method:
        row["options"] = row["options"][:1]
    export("abstention-controls.json", {"missing_model": actual, "stale_profile": stale, "corrupted_profile": invalid,
          "single_method": score_product(single_method, CARDS, SCOPE, features(.4), "9" * 64),
          "unseen_budget": score_product(example(), CARDS, SCOPE | {"total_fe": 20000, "remaining_fe": 19500}, features(.4), "9" * 64)})


def test_explicit_and_exact_method_and_constrained_route_are_not_replaced(tmp_path):
    explicit = observe(tmp_path, route(), None, explicit_method=True)
    assert explicit["reason_code"] == "EXPLICIT_METHOD_REQUEST"
    linear = route(family="linear", recommended={"solver_id": "scipy.linprog.highs"})
    assert observe(tmp_path, linear, None)["reason_code"] == "P5_PRIORITY_METHOD"
    details = route()["evidence"] | {"constraint_count": 1}
    assert observe(tmp_path, route(evidence=details), None)["reason_code"] == "OUTSIDE_SELECTOR_SCOPE"
    denied = observe(tmp_path, route(decision="rejected"), None)
    assert denied["reason_code"] == "P5_DISPATCH_REJECTED" and denied["recommendation"] is None


def _synthetic_pointer(root, version):
    directory = root / "selector" / "models" / version
    directory.mkdir(parents=True)
    manifest = {"schema_version": "selector_model_manifest.v1", "model_version": version, "policy_version": POLICY_VERSION,
                "policy_sha256": POLICY_SHA256, "data_kind": "synthetic", "product_loadable": False,
                "activation": "observe_only", "files": {}}
    body = json.dumps(manifest).encode()
    (directory / "model_manifest.json").write_bytes(body)
    return SelectorSettings(model_version=version, model_manifest_sha256=sha256(body).hexdigest()), directory


def test_p6_09_and_10_no_synthetic_load_activation_hash_corruption_rollback(tmp_path):
    old, old_path = _synthetic_pointer(tmp_path, "synthetic-old")
    new, new_path = _synthetic_pointer(tmp_path, "synthetic-new")
    assert load_settings(tmp_path).mode == "observe"
    with pytest.raises(ValidationError):
        SelectorSettings(mode="active")
    with pytest.raises(ValidationError):
        SelectorSettings(model_version="../escape", model_manifest_sha256="a" * 64)
    save_settings(tmp_path, old)
    before = observe(tmp_path, route(), None, settings=old)
    assert before["reason_code"] == "MODEL_DATA_NOT_AUTHORIZED" and before["applied"] is False
    assert load_settings(tmp_path) == old
    save_settings(tmp_path, new)
    (new_path / "model_manifest.json").write_bytes(b"corrupt")
    corrupted = observe(tmp_path, route(), None, settings=new)
    assert corrupted["reason_code"] == "MODEL_MANIFEST_CHANGED" and corrupted["recommendation"] is None
    assert observe(tmp_path, route(), None, settings=old)["reason_code"] == before["reason_code"]
    save_settings(tmp_path, old)
    assert load_settings(tmp_path) == old and (old_path / "model_manifest.json").is_file()
    off = observe(tmp_path, route(), None, settings=SelectorSettings(mode="off"))
    assert off["status"] == "OFF" and off["objective_evaluations"] == 0


def test_product_loader_observed_label_without_authorized_files_fails(tmp_path):
    pointer, directory = _synthetic_pointer(tmp_path, "incomplete")
    path = directory / "model_manifest.json"
    manifest = json.loads(path.read_bytes())
    manifest.update(data_kind="observed", product_loadable=True,
                    files=dict.fromkeys(("training.json", "mapping.json", "eligibility.json", "authorization.json", "training_index.csv"), "0" * 64))
    content = json.dumps(manifest).encode()
    path.write_bytes(content)
    pointer = SelectorSettings(model_version=pointer.model_version, model_manifest_sha256=sha256(content).hexdigest())
    with pytest.raises(SelectorError, match="MODEL_FILE_MISSING"):
        load_model(tmp_path, pointer)
    decision = observe(tmp_path, route(), None, settings=pointer)
    assert decision["status"] == "ABSTAINED" and decision["recommendation"] is None


def test_frozen_budget_requires_actual_profile_cost_and_original_envelope():
    routing = route()
    saved, status = _profile(profile_record(), routing, None)
    assert status == "AVAILABLE"
    context = {"total_fe": 10_000, "total_seconds": 300, "prior_fe": 500}
    assert _scope(routing, saved, context) == SCOPE
    for changed in (context | {"prior_fe": None}, context | {"prior_fe": 400}, context | {"total_fe": 9500}):
        with pytest.raises(SelectorError, match="BUDGET_NOT_COMPARABLE"):
            _scope(routing, saved, changed)


def test_single_complete_fold_index_required_for_product_candidate():
    # Shape contract only. This fabricated, non-loadable index is neither an
    # observed matrix nor a permission record.
    matrix = "a" * 64
    rows = []
    for instance in range(27):
        for solver in R3_SOLVERS:
            for seed in range(1405, 1415):
                rows.append({"fold_id": "10000|sphere", "budget": "10000", "test_family": "sphere", "instance_id": f"fixture-{instance}",
                             "seed": str(seed), "solver_id": solver, "algorithm_id": solver, "config_id": f"{solver}.synthetic",
                             "run_key": f"fixture-{instance}|{solver}|10000|{seed}", "matrix_sha256": matrix,
                             "source_line": str(len(rows)+1), "profile_sha256": digest([instance, seed])})

    def encoded(entries):
        stream = StringIO(newline="")
        writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(entries)
        return stream.getvalue().encode()

    eligibility = {"budgets": {"10000": {"eligible": True}, "20000": {"eligible": False}}}
    assert len(_training_index(encoded(rows), matrix, eligibility)) == 1080
    for invalid in (rows[:-1], rows + [rows[-1]], rows + [rows[0] | {"fold_id": "10000|ackley", "test_family": "ackley"}]):
        with pytest.raises(SelectorError, match="MODEL_TRAINING_INDEX_INVALID"):
            _training_index(encoded(invalid), matrix, eligibility)


def test_observe_only_wire_roundtrip_and_healthy_pointer_rollback_with_mock_authorization(tmp_path, monkeypatch):
    """Synthetic wire fixture, usable only while the authorization gate is explicitly mocked."""
    from p_mc_optimizer.catalog.models import CatalogSnapshot, SolverCardV2, SolverConfiguration, cards_hash
    from p_mc_optimizer.selector import artifacts

    # Real CatalogSnapshot validation over fabricated cards, without qualification runs.
    product_cards = []
    for method in (DE, ABC):
        configuration = SolverConfiguration.model_validate_json(json.dumps({
            "implementation_id": method, "library_version": "3.0.3", "adapter_version": "2.0",
            "parameters": [{"name": "pop_size", "value": 30}], "boundary_repair": "fixture clipping",
        }))
        product_cards.append(SolverCardV2.model_validate_json(json.dumps({
            "implementation_id": method, "config_id": configuration.config_id, "family_id": "fixture-only",
            "library_version": "3.0.3", "adapter_version": "2.0", "seed_identity": "fixture-only",
            "configuration": configuration.model_dump(mode="json"), "pilot_500_compatible": True,
            "qualified_report": {"config_id": configuration.config_id, "status": "qualified", "pilot_500_compatible": True,
                                 "environment": "synthetic mocked test environment",
                                 "checks": [{"check": "fixture contract only", "status": "passed", "started_evaluations": 0,
                                             "charged_unknown": 0, "history_sha256": None, "outcome": "mock", "elapsed_seconds": 0.0}]},
        })))
    cards = tuple(sorted(product_cards, key=lambda row: (row.implementation_id, row.config_id)))
    snapshot = CatalogSnapshot(catalog_hash=cards_hash(cards), cards=cards)
    options = [{"solver_id": row.implementation_id, "implementation_id": row.implementation_id,
                "config_id": row.config_id, "catalog_hash": snapshot.catalog_hash,
                "version": row.library_version, "parameters": row.configuration.kwargs()} for row in cards]
    research_ids = {DE: "de.original", ABC: "abc.original"}
    mapping_rows = []
    for option in options:
        method = option["implementation_id"]
        package, module, name = method.split(":")
        solver = research_ids[method]
        research = {"algorithm_id": solver, "config_id": f"{solver}.synthetic", "class_path": f"{package}.{module}.{name}",
                    "library_version": "3.0.3", "adapter_version": "fixture", "configuration_snapshot": option["parameters"],
                    "boundary_repair": "fixture clipping", "rng": "fixture", "mode": "single", "minmax": "min"}
        mapping_rows.append({"research_card": research, "research_card_sha256": digest(research), "product_option": option,
                             "scope": SCOPE, "review_ref": "synthetic unit-test mapping only"})
    mapping = {"schema_version": "selector_mapping.v1", "reviewed": True, "review_ref": "synthetic unit-test mapping only",
               "catalogs": {snapshot.catalog_hash: snapshot.model_dump(mode="json")}, "rows": mapping_rows}

    matrix = digest("fabricated matrix; no observed data")
    index = []
    for i in range(1, 28):
        instance = f"fixture-{i}"
        for solver in R3_SOLVERS:
            for seed in range(1405, 1415):
                index.append({"fold_id": "10000|sphere", "budget": "10000", "test_family": "sphere", "instance_id": instance,
                              "seed": str(seed), "solver_id": solver, "algorithm_id": solver, "config_id": f"{solver}.synthetic",
                              "run_key": f"{instance}|{solver}|10000|{seed}", "matrix_sha256": matrix,
                              "source_line": str(len(index)+1), "profile_sha256": digest([instance, seed])})
    stream = StringIO(newline="")
    writer = csv.DictWriter(stream, fieldnames=list(index[0]))
    writer.writeheader()
    writer.writerows(index)
    groups = []
    for i in (1, 2, 3):
        instance = f"fixture-{i}"
        groups.append({"instance_id": instance, "problem_math_hash": str(i) * 64, "scope": SCOPE,
                       "profiles": [{"seed": seed, "features": features(i/10), "profile_sha256": digest([instance, seed])}
                                    for seed in range(1405, 1415)],
                       "options": [{"product_option": row["product_option"], "research_solver_id": row["research_card"]["algorithm_id"],
                                    "research_config_id": row["research_card"]["config_id"], "outcomes": [
                                        {"seed": seed, "normalized_regret": "1/10" if row["product_option"]["solver_id"] == DE else "1/5",
                                         "run_status": "completed", "normalization_error": None,
                                         "source_ref": f"{instance}|{row['research_card']['algorithm_id']}|10000|{seed}"}
                                        for seed in range(1405, 1415)]} for row in mapping_rows]})
    # These are intentionally NOT genuine permission/eligibility records. The
    # real admission gate must refuse the fixture, even with correct file hashes.
    eligibility = {"data_kind": "synthetic_contract", "status": "BLOCKED", "training_allowed": False,
                   "domain": {"dimensions": [5, 10, 20], "features": list(FEATURES), "budgets": [10_000, 20_000]},
                   "budgets": {"10000": {"eligible": True}, "20000": {"eligible": False}}}
    authorization = {"purpose": "synthetic mock; no authorization"}
    contents = {"training.json": json.dumps({"schema_version": "selector_training.v1", "data_kind": "observed", "rows": groups}).encode(),
                "mapping.json": json.dumps(mapping).encode(), "eligibility.json": json.dumps(eligibility).encode(),
                "authorization.json": json.dumps(authorization).encode(), "training_index.csv": stream.getvalue().encode()}

    def package(version):
        destination = tmp_path / "selector" / "models" / version
        destination.mkdir(parents=True)
        for filename, body in contents.items():
            (destination / filename).write_bytes(body)
        manifest = {"schema_version": "selector_model_manifest.v1", "model_version": version, "policy_version": POLICY_VERSION,
                    "policy_sha256": POLICY_SHA256, "data_kind": "observed", "product_loadable": True, "activation": "observe_only",
                    "files": {name: sha256(value).hexdigest() for name, value in contents.items()}}
        raw = json.dumps(manifest).encode()
        (destination / "model_manifest.json").write_bytes(raw)
        return SelectorSettings(model_version=version, model_manifest_sha256=sha256(raw).hexdigest()), destination

    old, older_path = package("fixture-old")
    new, newer_path = package("fixture-new")
    with pytest.raises(SelectorError, match="MODEL_DATA_NOT_AUTHORIZED"):
        load_model(tmp_path, old)

    def mock_authorization(handoff, grant, authorization_hash):
        assert handoff == eligibility and grant == authorization
        assert authorization_hash == sha256(contents["authorization.json"]).hexdigest()
        return matrix

    routing = route(eligible=[option | {"configuration_status": "qualified", "evaluation_accounting": "metered"} for option in options])
    context = {"total_fe": 10_000, "total_seconds": 300, "prior_fe": 500}
    with monkeypatch.context() as mock:
        mock.setattr(artifacts, "_authorized", mock_authorization)
        save_settings(tmp_path, old)
        assert load_model(tmp_path, load_settings(tmp_path)).groups == groups
        before = observe(tmp_path, routing, profile_record(), settings=old, budget_context=context)
        assert before["status"] == "OBSERVED" and before["recommendation"]["solver_id"] == DE
        assert before["model_version"] == old.model_version and before["applied"] is False
        assert before["objective_evaluations"] == 0
        save_settings(tmp_path, new)
        (newer_path / "training.json").write_bytes(b"corrupt")
        after = observe(tmp_path, routing, profile_record(), settings=load_settings(tmp_path), budget_context=context)
        assert after["reason_code"] == "MODEL_FILE_CHANGED" and after["recommendation"] is None
        # Older frozen job and explicitly rolled-back pointer both use the same intact package.
        frozen = observe(tmp_path, routing, profile_record(), settings=old, budget_context=context)
        save_settings(tmp_path, old)
        restored = observe(tmp_path, routing, profile_record(), settings=load_settings(tmp_path), budget_context=context)
        assert all(result["ranking"] == before["ranking"] and result["neighbors"] == before["neighbors"]
                   and result["model_manifest_sha256"] == before["model_manifest_sha256"] for result in (frozen, restored))
        assert (older_path / "training.json").read_bytes() == contents["training.json"]
    # Removing the explicit test mock immediately restores the real refusal.
    assert observe(tmp_path, routing, profile_record(), budget_context=context)["reason_code"] == "MODEL_DATA_NOT_AUTHORIZED"
