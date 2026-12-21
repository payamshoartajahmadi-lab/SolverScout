"""Local observe-only model pointer and hash-bound training/mapping artifacts.

No synthetic or unreviewed offline dataset is a loadable product artifact.
Nothing here trains, installs, activates or changes a solver's configuration.
"""

from __future__ import annotations

import csv
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from io import StringIO
import json
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal

from pydantic import Field, model_validator

from p_mc_optimizer.catalog.models import CatalogSnapshot, canonical_json, digest
from p_mc_optimizer.domain.base import ContractModel

from .knn import FEATURES, R3_SOLVERS
from .product import (POLICY_SHA256, POLICY_VERSION, SelectorError, option_identity, sha256_valid,
                      source_ref_valid, valid_option, valid_scope, validate_groups)


VERSION_RE = r"^[A-Za-z0-9][A-Za-z0-9._-]{0,80}$"
RESEARCH_SHA = "edf02e1a298cdcc9b0a9df183772c7fecd1b2b79"
SEEDS = set(range(1405, 1415))
FAMILIES = {"sphere", "rosenbrock", "rastrigin", "ackley"}
SHA40 = re.compile(r"[a-f0-9]{40}")
MODEL_FILES = {"training.json": 32*1024*1024, "mapping.json": 8*1024*1024,
               "eligibility.json": 256*1024, "authorization.json": 256*1024,
               "training_index.csv": 16*1024*1024}


class SelectorSettings(ContractModel):
    mode: Literal["off", "observe"] = "observe"
    model_version: Annotated[str, Field(pattern=VERSION_RE)] | None = None
    model_manifest_sha256: Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")] | None = None

    @model_validator(mode="after")
    def paired_pointer(self):
        if (self.model_version is None) != (self.model_manifest_sha256 is None):
            raise ValueError("An explicit version and manifest SHA-256 must be supplied together.")
        return self


def load_settings(data_dir):
    path = Path(data_dir) / "selector" / "settings.json"
    try:
        if path.is_symlink():
            raise SelectorError("SELECTOR_SETTINGS_INVALID")
        with path.open("rb") as stream:
            raw = stream.read(4097)
    except FileNotFoundError:
        return SelectorSettings()
    except OSError:
        raise SelectorError("SELECTOR_SETTINGS_INVALID") from None
    try:
        if len(raw) > 4096:
            raise ValueError
        return SelectorSettings.model_validate(_decode(raw))
    except (ValueError, TypeError):
        raise SelectorError("SELECTOR_SETTINGS_INVALID") from None


def save_settings(data_dir, settings):
    settings = SelectorSettings.model_validate(settings)
    directory = Path(data_dir) / "selector"
    temporary = None
    try:
        directory.mkdir(parents=True, exist_ok=True)
        if directory.is_symlink():
            raise SelectorError("SELECTOR_SETTINGS_INVALID")
        with NamedTemporaryFile(dir=directory, prefix=".settings-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(settings.model_dump_json().encode("utf-8"))
        temporary.replace(directory / "settings.json")
    except OSError:
        raise SelectorError("SELECTOR_SETTINGS_WRITE_FAILED") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    return settings


def _pairs(items):
    result = {}
    for key, value in items:
        if key in result:
            raise ValueError("Duplicate JSON key")
        result[key] = value
    return result


def _invalid_constant(value):
    raise ValueError(f"Invalid JSON constant: {value}")


def _decode(raw):
    value = json.loads(raw, object_pairs_hook=_pairs, parse_constant=_invalid_constant)
    canonical_json(value).encode("utf-8")  # Reject non-finite numeric overflow and invalid Unicode.
    return value


def _read_model_file(directory, name, maximum):
    path = directory / name
    if path.is_symlink():
        raise SelectorError("MODEL_FILE_INVALID")
    try:
        with path.open("rb") as stream:
            raw = stream.read(maximum + 1)
    except OSError:
        raise SelectorError("MODEL_FILE_MISSING") from None
    if len(raw) > maximum or not raw:
        raise SelectorError("MODEL_FILE_INVALID")
    return raw


def _model_directory(data_dir, version):
    directory = Path(data_dir) / "selector" / "models" / version
    if any(path.is_symlink() for path in (directory, directory.parent, directory.parent.parent)):
        raise SelectorError("MODEL_PATH_INVALID")
    return directory


def _timestamp(value):
    try:
        if not isinstance(value, str) or datetime.fromisoformat(value).utcoffset() is None:
            raise ValueError
    except (ValueError, TypeError):
        raise SelectorError("MODEL_AUTHORIZATION_INVALID") from None


def _attestation(value):
    return isinstance(value, str) and 0 < len(value.strip()) <= 2000


def _authorized(eligibility, authorization, authorization_hash):
    if (not isinstance(eligibility, dict) or eligibility.get("schema_version") != "solverscout.p4.training_eligibility/1"
            or eligibility.get("status") != "ELIGIBLE_FOR_OFFLINE_TRAINING"
            or eligibility.get("training_allowed") is not True or eligibility.get("data_kind") != "observed"
            or eligibility.get("authorization_sha256") != authorization_hash
            or eligibility.get("analyzer_commit") != RESEARCH_SHA
            or not isinstance(eligibility.get("product_commit"), str) or not SHA40.fullmatch(eligibility["product_commit"])
            or eligibility.get("training_index") != "training_index.csv"):
        raise SelectorError("MODEL_DATA_NOT_AUTHORIZED")
    domain = eligibility.get("domain", {})
    if (set(domain.get("families", [])) != FAMILIES or domain.get("dimensions") != [5, 10, 20]
            or domain.get("features") != list(FEATURES) or domain.get("budgets") != [10_000, 20_000]
            or set(eligibility.get("budgets", {})) != {"10000", "20000"}):
        raise SelectorError("MODEL_SCOPE_NOT_AUTHORIZED")
    fields = {"schema_version", "source", "permission_ref", "authorized_at", "prior_observation_at", "producer_commit",
              "ela_path", "seed_count", "allow_analysis", "allow_training", "files", "professor_decision"}
    if (not isinstance(authorization, dict) or set(authorization) != fields
            or authorization["schema_version"] != "solverscout.p4.authorization/1"
            or authorization["allow_analysis"] is not True or authorization["allow_training"] is not True
            or not _attestation(authorization["source"]) or not _attestation(authorization["permission_ref"])
            or not isinstance(authorization["producer_commit"], str) or not SHA40.fullmatch(authorization["producer_commit"])
            or authorization["producer_commit"] != eligibility.get("producer_commit")
            or type(authorization["seed_count"]) is not int or authorization["seed_count"] != 10
            or not _attestation(authorization["ela_path"])):
        raise SelectorError("MODEL_AUTHORIZATION_INVALID")
    _timestamp(authorization["authorized_at"])
    if authorization["prior_observation_at"] is not None:
        _timestamp(authorization["prior_observation_at"])
    files = authorization["files"]
    if not isinstance(files, dict) or set(files) != {"matrix", "metadata", "manifest", "references", "runner"} or not all(
        sha256_valid(value) for value in files.values()
    ):
        raise SelectorError("MODEL_AUTHORIZATION_INVALID")
    return files["matrix"]


def _scope_in_handoff(scope, eligibility):
    domain = eligibility.get("domain", {})
    if (not valid_scope(scope) or scope["dimension"] not in domain.get("dimensions", [])
            or scope["total_fe"] not in domain.get("budgets", [])
            or domain.get("features") != list(FEATURES)
            or scope["profile_fe"] != 500 or scope["objective_sense"] != "minimize"
            or scope["total_seconds"] != 300
            or eligibility.get("budgets", {}).get(str(scope["total_fe"]), {}).get("eligible") is not True):
        raise SelectorError("MODEL_SCOPE_NOT_AUTHORIZED")


def _validate_mapping(mapping, eligibility):
    if (not isinstance(mapping, dict) or set(mapping) != {"schema_version", "reviewed", "review_ref", "catalogs", "rows"}
            or mapping["schema_version"] != "selector_mapping.v1" or mapping["reviewed"] is not True
            or not _attestation(mapping["review_ref"]) or not isinstance(mapping["catalogs"], dict)
            or not isinstance(mapping["rows"], list) or not mapping["rows"]):
        raise SelectorError("MODEL_MAPPING_NOT_REVIEWED")
    snapshots = {}
    for identity, snapshot in mapping["catalogs"].items():
        model = CatalogSnapshot.model_validate_json(canonical_json(snapshot))
        if model.catalog_hash != identity:
            raise SelectorError("MODEL_MAPPING_INVALID")
        snapshots[identity] = model
    indexed = {}
    for row in mapping["rows"]:
        if (not isinstance(row, dict) or set(row) != {"research_card", "research_card_sha256", "product_option", "scope", "review_ref"}
                or not _attestation(row["review_ref"]) or not valid_option(row["product_option"])):
            raise SelectorError("MODEL_MAPPING_INVALID")
        card, option, scope = row["research_card"], row["product_option"], row["scope"]
        _scope_in_handoff(scope, eligibility)
        identity = option_identity(option)
        if (not isinstance(card, dict) or digest(card) != row["research_card_sha256"]
                or card.get("algorithm_id") not in R3_SOLVERS or not source_ref_valid(card.get("config_id"))
                or not all(_attestation(card.get(key)) for key in ("adapter_version", "boundary_repair", "rng"))
                or card.get("mode") != "single" or card.get("minmax") != "min"
                or card.get("library_version") != option["version"]
                or digest(card.get("configuration_snapshot")) != digest(option["parameters"])):
            raise SelectorError("MODEL_MAPPING_INVALID")
        path = card.get("class_path")
        if not isinstance(path, str) or not path.startswith("mealpy.") or "." not in path.removeprefix("mealpy."):
            raise SelectorError("MODEL_MAPPING_INVALID")
        module, name = path.removeprefix("mealpy.").rsplit(".", 1)
        if f"mealpy:{module}:{name}" != identity[0] or identity[2] not in snapshots:
            raise SelectorError("MODEL_MAPPING_INVALID")
        try:
            product = snapshots[identity[2]].get(identity[0], identity[1])
        except ValueError:
            raise SelectorError("MODEL_MAPPING_INVALID") from None
        if (product.library_version != option["version"] or digest(product.configuration.kwargs()) != digest(option["parameters"])
                or product.configuration.mode != "single" or not product.min_dimension <= scope["dimension"] <= product.max_dimension):
            raise SelectorError("MODEL_MAPPING_INVALID")
        key = (digest(scope), identity)
        if key in indexed:
            raise SelectorError("MODEL_MAPPING_INVALID")
        indexed[key] = row
    return indexed


def _training_index(raw, matrix_hash, eligibility):
    columns = {"fold_id", "budget", "test_family", "instance_id", "seed", "solver_id", "algorithm_id",
               "config_id", "run_key", "matrix_sha256", "source_line", "profile_sha256"}
    reader = csv.DictReader(StringIO(raw.decode("utf-8")), strict=True)
    if reader.fieldnames is None or len(reader.fieldnames) != len(columns) or set(reader.fieldnames) != columns:
        raise SelectorError("MODEL_TRAINING_INDEX_INVALID")
    index, folds = {}, set()
    fold_instances = defaultdict(set)
    fold_runs = defaultdict(set)
    for row in reader:
        budget, family, instance, seed, solver = (row[key] for key in ("budget", "test_family", "instance_id", "seed", "solver_id"))
        if (None in row or not all(isinstance(value, str) for value in row.values())
                or not source_ref_valid(instance) or solver not in R3_SOLVERS or row["algorithm_id"] != solver
                or family not in FAMILIES or row["fold_id"] != f"{budget}|{family}"
                or budget not in {"10000", "20000"} or eligibility.get("budgets", {}).get(budget, {}).get("eligible") is not True
                or seed not in {str(value) for value in SEEDS} or row["run_key"] != f"{instance}|{solver}|{budget}|{seed}"
                or row["matrix_sha256"] != matrix_hash or not sha256_valid(row["profile_sha256"])
                or not source_ref_valid(row["config_id"]) or not row["source_line"].isascii() or not row["source_line"].isdecimal()
                or len(row["source_line"]) > 10 or int(row["source_line"]) <= 0):
            raise SelectorError("MODEL_TRAINING_INDEX_INVALID")
        membership = row["fold_id"], row["run_key"]
        if membership in folds:
            raise SelectorError("MODEL_TRAINING_INDEX_INVALID")
        folds.add(membership)
        fold_instances[budget, family].add(instance)
        fold_runs[budget, family].add((instance, solver, int(seed)))
        source = {key: value for key, value in row.items() if key not in {"fold_id", "test_family"}}
        if index.setdefault(row["run_key"], source) != source:
            raise SelectorError("MODEL_TRAINING_INDEX_INVALID")
    # The offline builder validates the full P4 index against the immutable
    # matrix and exports one explicitly reviewed training fold only. Combining
    # folds in a product artifact would erase their held-out boundary.
    if not index or len(fold_instances) != 1:
        raise SelectorError("MODEL_TRAINING_INDEX_INVALID")
    fold, members = next(iter(fold_instances.items()))
    if len(members) != 27 or fold_runs[fold] != {
        (instance, solver, seed) for instance in members for solver in R3_SOLVERS for seed in SEEDS
    }:
        raise SelectorError("MODEL_TRAINING_INDEX_INVALID")
    return index


def _validate_training(training, mapping, index, eligibility):
    if (not isinstance(training, dict) or set(training) != {"schema_version", "data_kind", "rows"}
            or training["schema_version"] != "selector_training.v1" or training["data_kind"] != "observed"):
        raise SelectorError("MODEL_DATA_NOT_AUTHORIZED")
    groups = validate_groups(training["rows"])
    for group in groups:
        scope = group["scope"]
        _scope_in_handoff(scope, eligibility)
        profiles = {profile["seed"]: profile["profile_sha256"] for profile in group["profiles"]}
        if set(profiles) != SEEDS:
            raise SelectorError("MODEL_TRAINING_INDEX_INVALID")
        for option in group["options"]:
            identity = option_identity(option["product_option"])
            binding = mapping.get((digest(scope), identity))
            if (binding is None or digest(binding["product_option"]) != digest(option["product_option"])
                    or (binding["research_card"]["algorithm_id"], binding["research_card"]["config_id"])
                    != (option["research_solver_id"], option["research_config_id"])):
                raise SelectorError("MODEL_MAPPING_INVALID")
            for outcome in option["outcomes"]:
                source = index.get(outcome["source_ref"])
                if (source is None or source["instance_id"] != group["instance_id"] or source["solver_id"] != option["research_solver_id"]
                        or source["config_id"] != option["research_config_id"] or int(source["budget"]) != scope["total_fe"]
                        or int(source["seed"]) != outcome["seed"] or source["profile_sha256"] != profiles[outcome["seed"]]):
                    raise SelectorError("MODEL_TRAINING_INDEX_INVALID")
    return groups


@dataclass(frozen=True)
class LoadedModel:
    version: str
    manifest_sha256: str
    training_sha256: str
    groups: list


def load_model(data_dir, settings):
    """Load exactly the pinned observed package; the user can roll back its pointer."""
    settings = SelectorSettings.model_validate(settings)
    if settings.model_version is None:
        raise SelectorError("NO_AUTHORIZED_TRAINING_DATA")
    directory = _model_directory(data_dir, settings.model_version)
    raw = _read_model_file(directory, "model_manifest.json", 64*1024)
    if sha256(raw).hexdigest() != settings.model_manifest_sha256:
        raise SelectorError("MODEL_MANIFEST_CHANGED")
    try:
        manifest = _decode(raw)
        if (not isinstance(manifest, dict) or set(manifest) != {"schema_version", "model_version", "policy_version", "policy_sha256",
                "data_kind", "product_loadable", "activation", "files"}
                or manifest["schema_version"] != "selector_model_manifest.v1"
                or manifest["model_version"] != settings.model_version or manifest["policy_version"] != POLICY_VERSION
                or manifest["policy_sha256"] != POLICY_SHA256):
            raise SelectorError("MODEL_MANIFEST_INVALID")
        if manifest["data_kind"] != "observed" or manifest["product_loadable"] is not True or manifest["activation"] != "observe_only":
            raise SelectorError("MODEL_DATA_NOT_AUTHORIZED")
        files = manifest["files"]
        if not isinstance(files, dict) or set(files) != set(MODEL_FILES) or not all(sha256_valid(value) for value in files.values()):
            raise SelectorError("MODEL_MANIFEST_INVALID")
        contents = {name: _read_model_file(directory, name, maximum) for name, maximum in MODEL_FILES.items()}
        if any(sha256(content).hexdigest() != files[name] for name, content in contents.items()):
            raise SelectorError("MODEL_FILE_CHANGED")
        eligibility = _decode(contents["eligibility.json"])
        matrix_hash = _authorized(eligibility, _decode(contents["authorization.json"]), files["authorization.json"])
        mapping = _validate_mapping(_decode(contents["mapping.json"]), eligibility)
        index = _training_index(contents["training_index.csv"], matrix_hash, eligibility)
        groups = _validate_training(_decode(contents["training.json"]), mapping, index, eligibility)
    except SelectorError:
        raise
    except (ValueError, TypeError, KeyError, AttributeError, ArithmeticError, csv.Error, RecursionError, UnicodeError):
        raise SelectorError("MODEL_EVIDENCE_INVALID") from None
    return LoadedModel(settings.model_version, settings.model_manifest_sha256, files["training.json"], groups)
