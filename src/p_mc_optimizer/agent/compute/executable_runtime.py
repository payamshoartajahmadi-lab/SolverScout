"""Execute and verify a frozen executable model using job-owned snapshots."""
from __future__ import annotations

from hashlib import sha256
from pathlib import Path
from time import monotonic

from .. import storage as db
from ..problems.executable import ExecutableValidationError, executable_problem_sha256, validate_solution
from ..problems.verification import _comparison
from . import local_runner


def bound_files(conn, job_id, problem, requested_refs=()):
    """Resolve aliases by exact frozen binding, independently of argument order."""
    if executable_problem_sha256(problem) != problem.get("sha256"):
        raise db.RefError("PROBLEM_REVISION_MISMATCH", "هش مدل اجرایی با نسخهٔ ثبت‌شده برابر نیست.")
    files = {}
    for binding in problem["input_bindings"]:
        artifact = db.resolve_file(conn, job_id, binding["artifact_ref"], "problem.data_refs")
        if db.file_metadata(artifact) != binding:
            raise db.RefError("ARTIFACT_SNAPSHOT_CHANGED", "هویت یکی از ورودی‌های مدل تغییر کرده است.",
                              {"field_path": "problem.data_refs", "artifact_alias": binding["alias"]})
        files[artifact["ref"]] = artifact
    for index, token in enumerate(requested_refs):
        artifact = db.resolve_file(conn, job_id, token, f"input_artifact_refs.{index}")
        if artifact["ref"] not in files:
            raise db.RefError(
                "PROBLEM_DATA_BINDING_MISMATCH", "این فایل در نسخهٔ مدل ثبت نشده است.",
                {"field_path": ["input_artifact_refs", index], "expected": "a file bound to this model revision",
                 "actual_type": "string", "allowed_aliases": [item["alias"] for item in files.values()],
                 "repair_hint": "فقط ورودی‌های همان نسخه را استفاده کنید یا ابتدا revision تازه ثبت کنید."},
            )
    return files


def runtime_inputs(problem, files, artifact_path, *, mode):
    model = problem["problem"]
    public_model = {"problem_ref": problem["ref"], "revision": problem["revision"],
                    "problem_sha256": problem["sha256"], "schema_version": model["schema_version"]}
    executable = {
        "mode": mode, "model": public_model, "solution_schema": model["solution_schema"],
        "parameters": model["parameters"], "evaluator_seed": problem["evaluator_seed"],
        "objective_names": [objective["name"] for objective in model["objectives"]],
        "checks": {check["name"]: {key: check[key] for key in ("kind", "relation") if key in check}
                   for check in model["checks"]},
    }
    return {
        "executable": executable, "problem": None,
        "evaluator_code": None if mode == "checker" else model["evaluator"]["code"].encode("utf-8"),
        "artifacts": {ref: artifact_path(artifact) for ref, artifact in files.items()},
        "artifact_aliases": {artifact["alias"]: ref for ref, artifact in files.items()},
        "artifact_hashes": {ref: artifact["sha256"] for ref, artifact in files.items()},
    }


def _record_matches(record):
    payload = {key: value for key, value in record.items() if key not in {"ref", "kind", "sha256"}}
    return db.digest(payload) == record["sha256"]


def verification_candidates(conn, job_id, target, problem):
    """Authenticate candidate/run linkage before calling any code."""
    if target["kind"] == "run":
        run = target
        candidates = [db.get_ref(conn, job_id, ref, {"candidate"}) for ref in run["candidate_refs"]]
    else:
        candidates = [target]
        run = db.get_ref(conn, job_id, target.get("run_ref"), {"run"})
    expected = (problem["ref"], problem["sha256"], run["invocation_id"])
    for record in [run, *candidates]:
        if (record.get("problem_ref"), record.get("problem_sha256"), record.get("invocation_id")) != expected:
            raise db.RefError("PROBLEM_REVISION_MISMATCH", "رکورد اجرا یا جواب به نسخهٔ دیگری از مدل تعلق دارد.")
        if not _record_matches(record):
            raise db.RefError("EXECUTABLE_RECORD_CHANGED", "هش رکورد اجرایی با رکورد ذخیره‌شده برابر نیست.")
    for candidate in candidates:
        if candidate.get("run_ref") != run["ref"] or candidate["ref"] not in run["candidate_refs"]:
            raise db.RefError("INVALID_REFERENCE", "جواب به اجرای اعلام‌شده تعلق ندارد.")
    return candidates


def _comparison_policy(problem, kind):
    tolerances = problem["tolerances"]
    return tolerances[f"{kind}_atol"], tolerances[f"{kind}_rtol"]


def summarize_evaluation(problem, candidate, evaluation):
    model = problem["problem"]
    objective_policy = _comparison_policy(problem, "objective")
    constraint_policy = _comparison_policy(problem, "constraint")
    objective = model["objectives"][0]["name"]
    value = evaluation["objective_values"][objective]
    claims = candidate.get("reported_objective_values")
    comparison = (_comparison(float(claims[0]), float(value), "eq", *objective_policy)
                  if claims is not None else {"passed": True})
    checks = []
    for definition in model["checks"]:
        name = definition["name"]
        check = evaluation["checks"][name]
        if definition["kind"] == "numeric":
            comparison_row = _comparison(float(check["lhs"]), float(check["rhs"]),
                                         definition["relation"], *constraint_policy)
        else:
            comparison_row = dict(check, passed=check["satisfied"])
        checks.append(dict(comparison_row, name=name, kind=definition["kind"]))
    feasible = all(check["passed"] for check in checks)
    errors = [] if comparison["passed"] else [
        {"code": "OBJECTIVE_VALUE_MISMATCH", "message_fa": "هدف اعلام‌شده با مقدار بازحساب‌شده برابر نیست.",
         "details": {"field_path": ["reported_objective_values", 0], "expected": value, "actual_type": "number",
                     "repair_hint": "هدف واقعی را با همان evaluator و داده‌های ثبت‌شده محاسبه کنید."}},
    ]
    return {"feasible": feasible, "objective_values": [value],
            "objectives": [dict(comparison, name=objective, value=value)], "checks": checks,
            "metrics": evaluation.get("metrics", {}), "errors": errors}


def _disagreements(problem, generated, registered):
    differences = []
    objective_name = problem["problem"]["objectives"][0]["name"]
    value_a = generated["objective_values"][objective_name]
    value_b = registered["objective_values"][objective_name]
    if not _comparison(float(value_a), float(value_b), "eq", *_comparison_policy(problem, "objective"))["passed"]:
        differences.append(["objective_values", objective_name])
    for definition in problem["problem"]["checks"]:
        name = definition["name"]
        a, b = generated["checks"][name], registered["checks"][name]
        if definition["kind"] == "predicate":
            different = a["satisfied"] != b["satisfied"]
        else:
            policy = _comparison_policy(problem, "constraint")
            different = any(not _comparison(float(a[key]), float(b[key]), "eq", *policy)["passed"]
                            for key in ("lhs", "rhs"))
        if different:
            differences.append(["checks", name])
        if len(differences) >= 8:
            break
    return differences


def _candidate_row(candidate):
    return {"candidate_ref": candidate["ref"], "candidate_sha256": candidate["sha256"],
            "solution": candidate.get("solution"), "objective_values": [], "checks": [], "errors": [],
            "validation_status": "unavailable", "verification_level": "none", "feasible": None,
            "optimality_evidence": candidate.get("optimality_evidence", "none")}


def _problem_checker(problem):
    binding = problem["checker_binding"]
    if binding is None:
        return None
    from ..problems import checkers

    try:
        source = Path(checkers.__file__).read_bytes()
    except OSError:
        return None
    if sha256(source).hexdigest() != binding["sha256"]:
        return None
    return source


def verify(job, call, problem, candidates, files, artifact_path, data_dir, cancelled, started):
    """Fresh worker per evaluator/checker with a deadline shared by the entire invocation."""
    model = problem["problem"]
    deadline = started + min(60, call["timeout"])
    binding = problem["checker_binding"]
    checker_source = _problem_checker(problem)
    usage = {"evaluation_accounting": "not_applicable", "evaluator_seconds": 0.0, "checker_seconds": 0.0,
             "observed_evaluator_calls": None, "cleanup_seconds": 0.0}

    def execute(candidate, index, mode):
        stage = runtime_inputs(problem, files, artifact_path, mode=mode)
        stage["executable"]["solution"] = candidate["solution"]
        if mode == "checker":
            stage["executable"].update(checker_id=binding["id"], checker_alias=model["verification"]["input_alias"])
            stage["checker_code"] = checker_source
        response = local_runner.execute(
            code=local_runner.VERIFICATION_DRIVER, **stage, seed=problem["evaluator_seed"],
            timeout=call["timeout"], absolute_deadline=deadline, cancelled=cancelled, job_id=job["job_id"],
            invocation_id=local_runner.verification_invocation(call["id"], index, mode),
            data_dir=data_dir, runtime_binding=call.get("runtime_binding"),
        )
        usage[f"{mode}_seconds"] += response["elapsed_seconds"]
        usage["cleanup_seconds"] += response["cleanup_seconds"]
        observations = response.get("evaluation_observations", {})
        calls = observations.get("observed_evaluator_calls")
        if calls is not None:
            usage["observed_evaluator_calls"] = (usage["observed_evaluator_calls"] or 0) + calls
            usage["evaluation_accounting"] = "partial"
        elif mode == "evaluator" and response["evaluation_accounting"] == "unmetered":
            if usage["evaluation_accounting"] == "not_applicable":
                usage["evaluation_accounting"] = "unmetered"
        return response

    checks = []
    status, error = "succeeded", None
    stop_statuses = {"timed_out", "cancelled", "outcome_unknown"}
    for index, candidate in enumerate(candidates):
        row = _candidate_row(candidate)
        checks.append(row)
        if status in stop_statuses:
            row["reason"] = "not_checked"
            continue
        if cancelled():
            status, error = "cancelled", local_runner._error("PYTHON_CANCELLED")
        elif monotonic() >= deadline:
            status, error = "timed_out", local_runner._error("PYTHON_TIMEOUT")
        if status in stop_statuses:
            row["reason"] = "not_checked"
            continue
        if binding is not None and checker_source is None:
            row["reason"] = "checker_version_unavailable"
            continue
        try:
            validate_solution(candidate.get("solution"), model["solution_schema"])
            generated_response = execute(candidate, index, "evaluator")
        except (db.RefError, ExecutableValidationError) as exc:
            row.update(validation_status="error", errors=[
                {"code": exc.code, "message_fa": exc.message_fa, "details": exc.details},
            ])
            continue
        if generated_response["status"] != "succeeded":
            _store_worker_error(row, generated_response)
            if generated_response["status"] in stop_statuses:
                status, error = generated_response["status"], generated_response["error"]
            continue
        generated = generated_response["result"]["evaluation"]
        row.update(summarize_evaluation(problem, candidate, generated), verification_level="generated_evaluator")
        if binding is not None:
            try:
                independent = execute(candidate, index, "checker")
            except db.RefError as exc:
                row.update(validation_status="error", feasible=None, errors=[
                    {"code": exc.code, "message_fa": exc.message_fa, "details": exc.details},
                ])
                continue
            if independent["status"] != "succeeded":
                _store_worker_error(row, independent, is_checker=True)
                if independent["status"] in stop_statuses:
                    status, error = independent["status"], independent["error"]
                continue
            registered = independent["result"]["evaluation"]
            summary = summarize_evaluation(problem, candidate, registered)
            summary["feasible"] = summary["feasible"] and row["feasible"]
            row.update(summary, verification_level="registered_checker")
            if differences := _disagreements(problem, generated, registered):
                row["errors"].append({
                    "code": "EVALUATOR_CHECKER_DISAGREEMENT",
                    "message_fa": "خروجی ارزیاب تولیدشده و checker ثبت‌شده با یکدیگر سازگار نیستند.",
                    "details": {"field_path": differences[0], "fields": differences, "expected": "matching evaluations",
                                "actual_type": "object", "repair_hint": "ارزیاب را در یک revision تازه اصلاح کنید."},
                })
        row["validation_status"] = "passed" if row["feasible"] and not row["errors"] else "failed"

    eligible = [index for index, row in enumerate(checks) if row["validation_status"] == "passed"]
    sign = 1 if model["objectives"][0]["sense"] == "minimize" else -1
    preferred = min(eligible, key=lambda index: sign * checks[index]["objective_values"][0], default=None)
    representative = checks[preferred] if preferred is not None else next(iter(checks), {})
    if checks and len(eligible) == len(checks):
        validation = "passed"
    else:
        # Mixed verification is never promoted by one passing candidate.
        validation = next((state for state in ("error", "failed", "unavailable")
                           if any(row["validation_status"] == state for row in checks)), "unavailable")
    if error is None and validation == "error":
        error = next((issue for row in checks if row["validation_status"] == "error" for issue in row["errors"]), None)
        status = "failed"
    feasibility = [row["feasible"] for row in checks]
    return status, {
        "representation": model["schema_version"], "problem_ref": problem["ref"], "problem_sha256": problem["sha256"],
        "evaluator_sha256": sha256(model["evaluator"]["code"].encode("utf-8")).hexdigest(),
        "evaluator_seed": problem["evaluator_seed"], "input_bindings": problem["input_bindings"],
        "checker_binding": binding, "tolerances": problem["tolerances"],
        "verification_status": validation if validation != "unavailable" else "verification_unavailable",
        "validation_status": validation, "verification_level": representative.get("verification_level", "none"),
        "feasible": False if False in feasibility else (
            True if feasibility and all(value is True for value in feasibility) else None),
        "optimality_evidence": representative.get("optimality_evidence", "none"),
        "objective_values": representative.get("objective_values", []), "preferred_index": preferred,
        "candidate_refs": [candidate["ref"] for candidate in candidates], "candidates": checks,
    }, error, dict(usage, compute_seconds=monotonic() - started), []


def _store_worker_error(row, response, *, is_checker=False):
    error = response["error"]
    if error is not None:
        row["errors"].append(error)
    # A checker can decisively reject a candidate whose objective is undefined.
    if is_checker and error is not None and error["code"] == "INVALID_STRUCTURED_SOLUTION":
        row.update(validation_status="failed", verification_level="registered_checker", feasible=False,
                   objective_values=[], objectives=[], checks=[])
    elif response["status"] in {"cancelled", "timed_out", "outcome_unknown"}:
        row.update(validation_status="unavailable", feasible=None, reason=response["status"])
    else:
        row.update(validation_status="error", feasible=None)
