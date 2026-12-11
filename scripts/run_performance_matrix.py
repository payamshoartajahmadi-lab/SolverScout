"""Run the frozen solver-by-instance performance matrix.

Each process owns an isolated Repository because the current repository worker
contract permits only one active job per database. Jobs still execute through
SolverScout's existing ApplicationService and Workflow contracts.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import platform
import subprocess
import sys
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from datetime import datetime, timezone
from importlib.metadata import version
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "src"
if str(SOURCE) not in sys.path:
    sys.path.insert(0, str(SOURCE))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

BUDGETS = (10_000, 20_000)
CHECKPOINT_FRACTIONS = (0.01, 0.05, 0.10, 0.25, 0.50, 0.75, 1.00)


def _within(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError(f"Manifest path escapes its directory: {relative}")
    return path


def _git_value(*args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=ROOT, check=True, capture_output=True, text=True,
        encoding="utf-8", errors="replace",
    )
    return result.stdout.strip()


def _provenance(runner_path: Path) -> dict:
    tracked_diff = subprocess.run(
        ["git", "diff", "--binary", "HEAD", "--"], cwd=ROOT,
        check=True, capture_output=True,
    ).stdout
    staged_diff = subprocess.run(
        ["git", "diff", "--cached", "--binary", "--"], cwd=ROOT,
        check=True, capture_output=True,
    ).stdout
    return {
        "commit_hash": _git_value("rev-parse", "HEAD"),
        "working_tree_diff_sha256": hashlib.sha256(tracked_diff).hexdigest(),
        "staged_diff_sha256": hashlib.sha256(staged_diff).hexdigest(),
        "runner_sha256": hashlib.sha256(runner_path.read_bytes()).hexdigest(),
        "working_tree_status": _git_value("status", "--porcelain"),
    }


def _load_inputs(manifest_path: Path):
    from p_mc_optimizer.domain.models import ProblemInput, strict_json_loads
    from p_mc_optimizer.problems.registry import freeze_problem, objective_for, problem_hashes

    manifest_path = manifest_path.resolve()
    manifest_root = manifest_path.parent
    manifest_bytes = manifest_path.read_bytes()
    manifest = strict_json_loads(manifest_bytes, limit=1024 * 1024)
    if manifest.get("schema_version") != "1.0":
        raise ValueError("Only benchmark manifest schema 1.0 is supported.")
    if manifest.get("provider_profile_revision") is not None:
        raise ValueError("The performance matrix only runs deterministic fixed-solver jobs.")
    if manifest.get("max_compute_seconds", 0) > 300:
        raise ValueError("The preregistered per-run wall-clock cap is 300 seconds.")

    instances = []
    for item in manifest["instances"]:
        problem_path = _within(manifest_root, item["problem"])
        problem = ProblemInput.model_validate(
            strict_json_loads(problem_path.read_bytes(), limit=256 * 1024)
        )
        digest, _ = problem_hashes(problem)
        if digest != item["problem_math_hash"]:
            raise ValueError(f"Problem hash mismatch: {item['instance_id']}")
        if len(problem.variables) != item["dimensions"]:
            raise ValueError(f"Problem dimension mismatch: {item['instance_id']}")
        if problem.objective.sense != "minimize":
            raise ValueError("The preregistered normalized-regret metric requires minimization problems.")

        spec = freeze_problem(problem).spec
        zero = [0.0] * len(problem.variables)
        try:
            f_zero = float(objective_for(spec)(zero))
            if not math.isfinite(f_zero):
                raise ValueError("f(0) is not finite")
            f_zero_error = None
        except Exception as exc:  # Keep the instance visible; normalization will be flagged.
            f_zero = None
            f_zero_error = type(exc).__name__
        instances.append({
            "instance_id": item["instance_id"],
            "family": item["instance_id"].split("_")[0],
            "split": item["split"],
            "dimensions": item["dimensions"],
            "generator_seed": item.get("generator_seed"),
            "problem_math_hash": digest,
            "problem_payload": problem.model_dump(mode="json"),
            "f_zero": f_zero,
            "f_zero_error": f_zero_error,
        })

    seeds = manifest.get("master_seeds", [])
    if len(seeds) < 10:
        raise ValueError("At least 10 master seeds are required by the preregistered protocol.")
    return manifest, hashlib.sha256(manifest_bytes).hexdigest(), manifest_root, instances, seeds


def normalized_regret(best_raw, f_star, f_zero):
    if best_raw is None:
        return None, "no_objective_value"
    if f_star is None or f_zero is None:
        return None, "missing_reference_or_zero_value"
    denominator = f_zero - f_star
    if not math.isfinite(denominator) or denominator <= 0:
        return None, "nonpositive_or_invalid_reference_gap"
    value = (best_raw - f_star) / denominator
    if not math.isfinite(value):
        return None, "nonfinite_normalized_regret"
    return value, None


def budget_accounting(budget_data: dict) -> tuple[bool, int, int | None]:
    limit = budget_data.get("max_objective_evaluations")
    known = budget_data.get("known_started", 0)
    unknown = budget_data.get("charged_unknown", 0)
    active = budget_data.get("reserved_active", 0)
    if type(limit) is not int or any(type(value) is not int or value < 0 for value in (known, unknown, active)):
        return False, 0, limit if type(limit) is int else None
    charged = known + unknown + active
    return charged <= limit, charged, limit


def convergence_checkpoints(progress: list[dict], budget: int) -> list[dict]:
    points = sorted(
        (p for p in progress if p.get("score_for_minimization") is not None),
        key=lambda p: p["started_evaluations"],
    )
    result = []
    for fraction in CHECKPOINT_FRACTIONS:
        fe = max(1, math.ceil(budget * fraction))
        eligible = [p for p in points if p["started_evaluations"] <= fe]
        best = min(eligible, key=lambda p: p["score_for_minimization"]) if eligible else None
        result.append({
            "fraction": fraction,
            "evaluation_limit": fe,
            "best_objective_raw": None if best is None else best["score_for_minimization"],
        })
    return result


def _pilot_cases(instances: list[dict], solvers: list[str], seeds: list[int]) -> list[tuple]:
    """Twenty deterministic runs: four solvers across five spread-out cases."""
    cases = [(instance, budget) for instance in instances for budget in BUDGETS]
    if len(cases) < 5:
        raise ValueError("The manifest does not contain enough instance-budget cases for the 20-run pilot.")
    chosen_indices = sorted({round(i * (len(cases) - 1) / 4) for i in range(5)})
    chosen = [cases[index] for index in chosen_indices]
    if len(chosen) != 5:
        raise ValueError("Could not construct five distinct pilot cases.")
    seed = seeds[0]
    return [(instance, solver, budget, seed) for solver in solvers for instance, budget in chosen]


def _run_key(instance_id: str, solver: str, budget: int, seed: int) -> str:
    return f"{instance_id}|{solver}|{budget}|{seed}"


def _make_request(spec: dict, max_compute_seconds: int):
    from p_mc_optimizer.domain.models import CreateJob

    return CreateJob.model_validate({
        "input": {"kind": "structured_problem", "problem": spec["problem_payload"]},
        "policy": {
            "policy_version": "1.0", "portfolio_id": "continuous_v1",
            "selection_policy": "fixed_solver", "fixed_algorithm_id": spec["solver_id"],
            "max_objective_evaluations": spec["budget"],
            "max_compute_seconds": max_compute_seconds,
            "master_seed": spec["seed"], "explain_via_llm": False,
        },
        "llm_profile": None,
    })


def _record_result(spec: dict, wrapper: dict, worker_exception: str | None,
                   worker_elapsed: float, solver_card: dict, commit_hash: str,
                   batch_mode: str, worker_dir: str) -> dict:
    report = wrapper["report"]
    progress = report.get("progress") or []
    scores = [p["score_for_minimization"] for p in progress
              if p.get("score_for_minimization") is not None]
    best_raw = min(scores) if scores else None
    budget_data = report.get("budget") or {}
    budget_valid, budget_charged, budget_limit = budget_accounting(budget_data)
    timed_out = report.get("termination_reason") == "time_budget" or any(
        trial.get("execution_status") == "timed_out" for trial in report.get("trials", [])
    )
    if not budget_valid:
        run_status = "budget_violation"
    elif timed_out:
        run_status = "timed_out"
    elif report.get("job_status") == "completed" and report.get("solution_status") == "valid_best_found":
        run_status = "completed"
    else:
        run_status = "failed"
    return {
        "run_key": spec["run_key"], "batch_mode": batch_mode,
        "instance_id": spec["instance_id"], "family": spec["family"],
        "split": spec["split"], "dimensions": spec["dimensions"],
        "generator_seed": spec["generator_seed"], "problem_math_hash": spec["problem_math_hash"],
        "solver_id": spec["solver_id"], "solver_card": solver_card,
        "budget": spec["budget"], "seed": spec["seed"], "commit_hash": commit_hash,
        "job_id": report.get("job_id"), "job_status": report.get("job_status"),
        "solution_status": report.get("solution_status"), "termination_reason": report.get("termination_reason"),
        "run_status": run_status, "worker_exception": worker_exception,
        "best_objective_raw": best_raw,
        "objective_evaluation_budget": budget_limit,
        "objective_evaluations_charged_total": budget_charged,
        "budget_accounting_valid": budget_valid,
        "objective_evaluations_known": budget_data.get("known_started"),
        "objective_evaluations_unknown_charged": budget_data.get("charged_unknown"),
        "objective_evaluations_reserved_active": budget_data.get("reserved_active"),
        "objective_evaluations_allocated": budget_data.get("allocated"),
        "objective_evaluations_unallocated": budget_data.get("unallocated"),
        "objective_evaluations_unused": budget_data.get("unused"),
        "elapsed_compute_seconds": (report.get("timing") or {}).get("elapsed_compute_seconds"),
        "elapsed_wall_seconds": (report.get("timing") or {}).get("elapsed_wall_seconds"),
        "worker_elapsed_seconds": worker_elapsed,
        "checkpoints": convergence_checkpoints(progress, spec["budget"]),
        "execution_history_artifact_ids": report.get("execution_history_artifacts", []),
        "artifact_ids": [item["artifact_id"] for item in wrapper.get("artifacts", [])],
        "worker_data_dir": worker_dir,
        "partial": wrapper.get("partial"), "complete": wrapper.get("complete"),
        "main_success": report.get("main_success"),
        "environment": report.get("environment"),
    }


def _worker_batch(worker_index: int, worker_dir: str, specs: list[dict],
                  max_compute_seconds: int, solver_cards_by_id: dict,
                  commit_hash: str, batch_mode: str) -> dict:
    """Execute a sequential batch in a private DB, enabling safe process parallelism."""
    from p_mc_optimizer.application.jobs import ApplicationService
    from p_mc_optimizer.persistence import Repository
    from p_mc_optimizer.workflow.worker import run_claimed

    repo = Repository(Path(worker_dir))
    service = ApplicationService(repo)
    worker_id = str(uuid4())
    repo.recover_expired_jobs()
    shard = Path(worker_dir) / "performance_matrix_runs.jsonl"
    shard.parent.mkdir(parents=True, exist_ok=True)
    written = 0

    for spec in specs:
        job_started = time.perf_counter()
        request = _make_request(spec, max_compute_seconds)
        idem = "performance-matrix-" + hashlib.sha256(spec["run_key"].encode()).hexdigest()
        created = service.create_job(request, idem)
        job_id = created["job_id"]
        state = repo.get_job(job_id)
        worker_elapsed = 0.0
        worker_exception = None
        if state["job_status"] not in {"completed", "failed", "cancelled", "needs_input", "needs_configuration"}:
            claimed = repo.claim_job(worker_id, job_id=job_id)
            if claimed is None:
                raise RuntimeError(f"Matrix worker could not claim {job_id}; its lease may still be active.")
            try:
                run_claimed(repo, claimed, worker_id)
            except Exception as exc:
                worker_exception = type(exc).__name__
            worker_elapsed = time.perf_counter() - job_started
            # This database belongs exclusively to this worker process. If the workflow
            # escaped with a live lease, reconcile it before processing the next job.
            if repo.get_job(job_id)["job_status"] == "running":
                repo.recover_expired_jobs(force=True)
        try:
            wrapper = repo.get_report(job_id)
            if worker_elapsed == 0.0:
                worker_elapsed = (wrapper["report"].get("timing") or {}).get("elapsed_wall_seconds") or 0.0
            row = _record_result(
                spec, wrapper, worker_exception, worker_elapsed,
                solver_cards_by_id[spec["solver_id"]], commit_hash, batch_mode, worker_dir,
            )
        except Exception as report_error:
            state = repo.get_job(job_id)
            executions = repo.list_executions(job_id)
            budget_valid, budget_charged, budget_limit = budget_accounting(state["budget"])
            row = {
                "run_key": spec["run_key"], "batch_mode": batch_mode,
                "instance_id": spec["instance_id"], "family": spec["family"],
                "split": spec["split"], "dimensions": spec["dimensions"],
                "generator_seed": spec["generator_seed"], "problem_math_hash": spec["problem_math_hash"],
                "solver_id": spec["solver_id"], "solver_card": solver_cards_by_id[spec["solver_id"]],
                "budget": spec["budget"], "seed": spec["seed"], "commit_hash": commit_hash,
                "job_id": job_id, "job_status": state["job_status"],
                "run_status": "failed" if budget_valid else "budget_violation",
                "worker_exception": worker_exception or type(report_error).__name__,
                "error": str(report_error),
                "objective_evaluation_budget": budget_limit,
                "objective_evaluations_charged_total": budget_charged,
                "budget_accounting_valid": budget_valid,
                "objective_evaluations_known": state["budget"].get("known_started"),
                "objective_evaluations_unknown_charged": state["budget"].get("charged_unknown"),
                "objective_evaluations_reserved_active": state["budget"].get("reserved_active"),
                "objective_evaluations_allocated": state["budget"].get("allocated"),
                "objective_evaluations_unallocated": state["budget"].get("unallocated"),
                "objective_evaluations_unused": state["budget"].get("unused"),
                "worker_elapsed_seconds": worker_elapsed,
                "execution_history_artifact_ids": [item["history_artifact_id"] for item in executions
                                                    if item.get("history_artifact_id")],
                "worker_data_dir": worker_dir,
            }
        with shard.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
            stream.flush()
        written += 1
    return {"worker_index": worker_index, "written": written, "shard": str(shard)}


def _apply_reference(row: dict, references: dict, instances_by_id: dict) -> dict:
    instance = instances_by_id[row["instance_id"]]
    f_star = references.get(row["instance_id"], {}).get("f_star")
    regret, error = normalized_regret(row.get("best_objective_raw"), f_star, instance["f_zero"])
    row["f_zero"] = instance["f_zero"]
    row["f_star"] = f_star
    row["normalized_regret"] = regret
    row["normalization_error"] = error or instance["f_zero_error"]
    return row


def _read_jsonl(path: Path) -> list[dict]:
    if not path.exists():
        return []
    lines = path.read_text(encoding="utf-8").splitlines()
    rows = []
    valid_lines = []
    for index, line in enumerate(lines):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line))
            valid_lines.append(line)
        except json.JSONDecodeError:
            if index != len(lines) - 1:
                raise
            # A process may have been interrupted during its final append.
            path.write_text("".join(item + "\n" for item in valid_lines), encoding="utf-8")
    return rows


def _merge_shards(worker_dirs: list[Path], output: Path, completed: set[str],
                   references: dict, instances_by_id: dict) -> int:
    added = 0
    with output.open("a", encoding="utf-8", newline="\n") as stream:
        for worker_dir in worker_dirs:
            for raw in _read_jsonl(worker_dir / "performance_matrix_runs.jsonl"):
                if raw["run_key"] in completed:
                    continue
                row = _apply_reference(raw, references, instances_by_id)
                stream.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
                stream.flush()
                completed.add(row["run_key"])
                added += 1
    return added


def main(argv=None) -> int:
    from p_mc_optimizer.config import data_directory
    from p_mc_optimizer.domain.models import strict_json_loads
    from p_mc_optimizer.solvers.registry import solver_cards

    parser = argparse.ArgumentParser(description="Build SolverScout's fixed-solver performance matrix.")
    parser.add_argument("--manifest", type=Path, default=ROOT / "examples" / "benchmark_research.json")
    parser.add_argument("--data-dir", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--mode", choices=("pilot", "full"), default="pilot")
    parser.add_argument("--seed-count", type=int, default=20,
                        help="Number of manifest seeds for --mode full (minimum 10).")
    parser.add_argument("--workers", type=int, default=os.cpu_count() or 1)
    args = parser.parse_args(argv)

    if args.workers < 1:
        parser.error("--workers must be at least 1")
    if args.seed_count < 10:
        parser.error("--seed-count cannot be below the preregistered minimum of 10")

    manifest, manifest_hash, manifest_root, instances, seeds = _load_inputs(args.manifest)
    if args.seed_count > len(seeds):
        parser.error(f"--seed-count exceeds the {len(seeds)} seeds in the manifest")
    data_dir = data_directory(args.data_dir)
    reference_bytes = _within(manifest_root, manifest["reference_file"]).read_bytes()
    references = strict_json_loads(reference_bytes, limit=1024 * 1024)
    reference_hash = hashlib.sha256(reference_bytes).hexdigest()
    cards = {card["algorithm_id"]: card for card in solver_cards()}
    solver_ids = sorted(cards)
    runner_path = Path(__file__).resolve()
    provenance = _provenance(runner_path)
    environment = {
        "python": platform.python_version(), "platform": platform.platform(),
        "processor": platform.processor(), "cpu_count": os.cpu_count(),
        "numpy": version("numpy"), "mealpy": version("mealpy"),
    }
    output = (args.output or (data_dir / "benchmarks" / "performance_matrix.jsonl")).resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    metadata_path = output.with_suffix(".meta.json")
    worker_root = data_dir / "performance_matrix_workers"
    worker_dirs = [worker_root / f"worker-{index:02d}" for index in range(args.workers)]
    metadata = {
        "suite_id": manifest["suite_id"], "manifest_sha256": manifest_hash,
        "generator_version": manifest["generator_version"], "reference_sha256": reference_hash,
        "budgets": list(BUDGETS), "solver_ids": solver_ids,
        "master_seeds": seeds, "max_compute_seconds": manifest["max_compute_seconds"],
        "worker_count": args.workers, "provenance": provenance,
        "hardware_environment": environment,
        "created_at_utc": datetime.now(timezone.utc).isoformat(),
    }
    if metadata_path.exists():
        previous = json.loads(metadata_path.read_text(encoding="utf-8"))
        for key in ("suite_id", "manifest_sha256", "generator_version", "reference_sha256",
                    "budgets", "solver_ids", "worker_count"):
            if previous.get(key) != metadata.get(key):
                raise ValueError(f"Existing matrix metadata differs at {key}; use a new --output path.")
        provenance_keys = ("commit_hash", "working_tree_diff_sha256", "staged_diff_sha256", "runner_sha256")
        if any(previous.get("provenance", {}).get(key) != provenance.get(key) for key in provenance_keys):
            raise ValueError("Repository or runner provenance changed since the previous matrix batch; use a new --output path.")
    else:
        temporary_metadata = metadata_path.with_suffix(metadata_path.suffix + ".tmp")
        temporary_metadata.write_text(
            json.dumps(metadata, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
        )
        temporary_metadata.replace(metadata_path)

    instances_by_id = {item["instance_id"]: item for item in instances}
    existing_rows = _read_jsonl(output)
    completed = {row["run_key"] for row in existing_rows}
    _merge_shards(worker_dirs, output, completed, references, instances_by_id)
    existing_rows = _read_jsonl(output)

    if args.mode == "full":
        pilot_rows = [row for row in existing_rows
                      if row.get("batch_mode") == "pilot" and row.get("worker_elapsed_seconds", 0) > 0]
        if len({row["run_key"] for row in pilot_rows}) < 20:
            raise ValueError("Run the 20-run timing pilot first, using the same --output path.")
        pilot_times = sorted(row["worker_elapsed_seconds"] for row in pilot_rows)
        p75_index = min(len(pilot_times) - 1, math.ceil(0.75 * len(pilot_times)) - 1)
        conservative_pilot = pilot_times[p75_index]
        per_seed_jobs = len(instances) * len(solver_ids) * len(BUDGETS)
        max_seeds_24h = math.floor((24 * 3600 * args.workers) / (per_seed_jobs * conservative_pilot))
        max_seeds_24h = min(len(seeds), max_seeds_24h)
        if max_seeds_24h < 10:
            raise ValueError("Pilot estimate exceeds 24 hours even at 10 seeds; stop and revise the experiment plan.")
        if args.seed_count > max_seeds_24h:
            raise ValueError(
                f"Pilot estimate allows at most {max_seeds_24h} seeds within 24 hours at {args.workers} workers; "
                f"rerun with --seed-count {max_seeds_24h}."
            )

    if args.mode == "pilot":
        combinations = _pilot_cases(instances, solver_ids, seeds)
        if len(combinations) != 20:
            raise ValueError("The preregistered timing pilot must contain exactly 20 runs.")
    else:
        combinations = [
            (instance, solver, budget, seed)
            for instance in instances for solver in solver_ids
            for budget in BUDGETS for seed in seeds[:args.seed_count]
        ]

    pending = []
    for instance, solver, budget, seed in combinations:
        key = _run_key(instance["instance_id"], solver, budget, seed)
        if key in completed:
            continue
        pending.append({
            "run_key": key, "instance_id": instance["instance_id"],
            "family": instance["family"], "split": instance["split"],
            "dimensions": instance["dimensions"], "generator_seed": instance["generator_seed"],
            "problem_math_hash": instance["problem_math_hash"],
            "problem_payload": instance["problem_payload"], "solver_id": solver,
            "budget": budget, "seed": seed,
        })

    if not pending:
        print(json.dumps({"status": "already_complete", "mode": args.mode, "runs": len(combinations)}))
        return 0

    batches = [pending[index::args.workers] for index in range(args.workers)]
    batches = [(index, batch) for index, batch in enumerate(batches) if batch]
    failures = []
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(
                _worker_batch, index, str(worker_dirs[index]), batch,
                manifest["max_compute_seconds"], cards, provenance["commit_hash"], args.mode,
            ): index
            for index, batch in batches
        }
        for future in as_completed(futures):
            try:
                result = future.result()
                print(json.dumps({"worker": result["worker_index"], "written": result["written"],
                                  "shard": result["shard"]}, ensure_ascii=False))
            except Exception as exc:
                failures.append({"worker": futures[future], "error": type(exc).__name__, "detail": str(exc)})

    _merge_shards(worker_dirs, output, completed, references, instances_by_id)
    run_rows = _read_jsonl(output)
    pilot_rows = [row for row in run_rows
                  if row.get("batch_mode") == "pilot" and row.get("worker_elapsed_seconds", 0) > 0]
    median_wall = None
    p75_wall = None
    estimate_20_seed_seconds = None
    estimate_10_seed_seconds = None
    if pilot_rows:
        ordered = sorted(row["worker_elapsed_seconds"] for row in pilot_rows)
        middle = len(ordered) // 2
        median_wall = (ordered[middle] if len(ordered) % 2 else
                       (ordered[middle - 1] + ordered[middle]) / 2)
        p75_index = min(len(ordered) - 1, math.ceil(0.75 * len(ordered)) - 1)
        p75_wall = ordered[p75_index]
        per_seed_jobs = len(instances) * len(solver_ids) * len(BUDGETS)
        estimate_20_seed_seconds = math.ceil(per_seed_jobs * 20 / args.workers) * p75_wall
        estimate_10_seed_seconds = math.ceil(per_seed_jobs * 10 / args.workers) * p75_wall
    print(json.dumps({
        "status": "finished", "mode": args.mode, "attempted": len(pending),
        "worker_failures": failures, "output": str(output), "metadata": str(metadata_path),
        "workers": args.workers, "pilot_median_worker_seconds": median_wall,
        "pilot_p75_worker_seconds": p75_wall,
        "estimated_full_20_seed_hours": None if estimate_20_seed_seconds is None else estimate_20_seed_seconds / 3600,
        "estimated_full_10_seed_hours": None if estimate_10_seed_seconds is None else estimate_10_seed_seconds / 3600,
    }, ensure_ascii=False))
    return 0 if not failures else 4


if __name__ == "__main__":
    raise SystemExit(main())
