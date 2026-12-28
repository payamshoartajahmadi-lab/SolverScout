"""Register explicit revisions without executing evaluator code."""

import json
from pathlib import Path

from . import storage as db
from .problems import Tolerances
from .problems.executable import executable_problem_sha256, is_executable


def registered_files(conn, job_id, record, verify_file):
    files = []
    for index, binding in enumerate(record["input_bindings"]):
        path = f"problem.data_refs.{index}"
        artifact = db.resolve_file(conn, job_id, binding["artifact_ref"], path)
        if db.file_metadata(artifact) != binding:
            raise db.RefError("ARTIFACT_SNAPSHOT_CHANGED", "ارجاع فایل با snapshot مدل ثبت‌شده یکسان نیست.",
                              {"field_path": path, "expected": binding})
        verify_file(artifact)
        files.append(artifact)
    return files


def _require_active(record, active_ref, *, field_path):
    if active_ref and (record is None or record["ref"] != active_ref):
        raise db.RefError("MODEL_REVISION_CONFLICT", "این مدل نسخهٔ فعال کار نیست.",
                          {"field_path": field_path, "expected": active_ref,
                           "problem_ref": active_ref, "repair_hint": "از ارجاع آخرین مدل ثبت‌شده استفاده کن."})


def require_active_problem(job, record):
    _require_active(record, job.get("active_problem_ref"), field_path="problem_ref")


def require_expression_solver(record):
    if is_executable(record):
        raise db.RefError("UNSUPPORTED_PROBLEM_REPRESENTATION", "این مدل اجرایی را با run_python اجرا کن.",
                          {"field_path": "problem_ref", "expected": "agent.problem/1",
                           "received": record["problem"]["schema_version"], "supported_tool": "run_python"})


def require_solver_representation(record, solver_id):
    if not is_executable(record):
        return
    from .problems.structured_solver import ROUTING_SOLVER, SCHEDULING_SOLVER
    expected = {"routing.tsp_cycle.v1": ROUTING_SOLVER,
                "scheduling.job_shop.v1": SCHEDULING_SOLVER}.get((record.get("checker_binding") or {}).get("id"))
    if solver_id != expected:
        require_expression_solver(record)


def _data_bindings(conn, job_id, model, verify_file, *, canonical):
    files = []
    paths = {}
    for index, token in enumerate(model["data_refs"]):
        artifact = db.resolve_file(conn, job_id, token, f"problem.data_refs.{index}")
        paths[artifact["ref"]] = verify_file(artifact)
        files.append(db.file_metadata(artifact))
    if canonical:
        files = sorted({row["artifact_ref"]: row for row in files}.values(), key=lambda row: row["artifact_ref"])
    model["data_refs"] = [row["artifact_ref"] for row in files]
    return files, paths


def _checker_binding(model, files, paths):
    from .problems.checkers import CheckerError, checker_binding, checker_input_suffix, validate_checker_input

    verification = model["verification"]
    token = verification["input_alias"]
    if token is None:
        return None
    selected = next((row for row in files if token in (row["alias"], row["artifact_ref"])), None)
    if selected is None:
        raise db.RefError("INVALID_CHECKER_BINDING", "فایل بررسی‌کننده باید جزو داده‌های خود مدل باشد.",
                          {"field_path": "problem.verification.input_alias",
                           "expected": [row["alias"] for row in files]})
    verification["input_alias"] = selected["alias"]
    try:
        binding = checker_binding(model)
        expected_suffix = checker_input_suffix(binding)
        if Path(selected["filename"]).suffix.lower() != expected_suffix:
            raise db.RefError("CHECKER_MODEL_INCOMPATIBLE", "نوع فایل با بررسی‌کننده سازگار نیست.",
                              {"field_path": "problem.verification.input_alias", "expected": expected_suffix})
        validate_checker_input(binding, paths[selected["artifact_ref"]])
        return binding
    except CheckerError as error:
        raise db.RefError(error.code, str(error), {"field_path": error.field_path, "expected": error.expected}) from None


def _source_bindings(conn, job_id, model):
    bindings = []
    for index, ref in enumerate(dict.fromkeys(model["source_refs"])):
        try:
            source = db.get_ref(conn, job_id, ref, {"source"})
        except db.RefError as error:
            raise db.RefError(error.code, error.message_fa,
                              {"field_path": f"problem.source_refs.{index}",
                               "expected": "source_ref from this job"}) from None
        bindings.append({"source_ref": ref, "source_record_sha256": source["sha256"],
                         "document_sha256": source.get("document_sha256"),
                         "passage_sha256": source.get("passage_sha256")})
    bindings.sort(key=lambda row: row["source_ref"])
    model["source_refs"] = [row["source_ref"] for row in bindings]
    return bindings


def _preview(record, *, review_required):
    model = record["problem"]
    executable = is_executable(record)
    preview = {"title": model["title"], "objectives": model["objectives"]}
    if executable:
        text = model["statement_markdown"]
        preview.update(statement_markdown=text[:2000], statement_truncated=len(text) > 2000,
                       check_count=len(model["checks"]), checker=model["verification"]["checker_id"])
    else:
        preview.update(variable_count=len(model["variables"]), constraint_count=len(model["constraints"]))
    tools = (["run_python", "verify_solution"] if executable and not record.get("checker_binding")
             else ["run_solver", "run_python", "verify_solution"])
    routing = {}
    if record.get("routing_requirement", "auto") != "auto":
        routing["routing_requirement"] = record["routing_requirement"]
    if record.get("assignment_binding"):
        routing["assignment_binding"] = record["assignment_binding"]
    return {**routing,"problem_ref": record["ref"], "revision": record["revision"], "problem_sha256": record["sha256"],
            "representation": "executable" if executable else "expression", "schema_version": model["schema_version"],
            "preview": preview, "input_bindings": record["input_bindings"],
            "review_required": review_required, "supported_execution_tools": tools}


def automatic_budget_applies(record):
    """Use P5's structural checks, never the wording, title or a benchmark name."""
    from .routing import classify_problem

    requirement = record.get("routing_requirement", "auto")
    if requirement == "global_optimality_required" or is_executable(record):
        return False
    route = classify_problem(record, requirement=requirement)
    return (route["family"] in {"bounded_continuous", "smooth_nonlinear"}
            and route["evidence"].get("bounded_catalog_compatible") is True)


def register_problem(conn, job, model, supersedes_ref, provenance, verify_file, *, routing_requirement="auto"):
    job_id = job["job_id"]
    # An already applied invocation may be observed again after interruption. Its historical result
    # stays attached to that call without changing the active revision.
    prior = conn.execute("""SELECT payload FROM agent_events WHERE job=?
        AND json_extract(payload,'$.type')='problem_registered'
        AND json_extract(payload,'$.invocation_id')=?""", (job_id, provenance["invocation_id"])).fetchone()
    if prior:
        event = json.loads(prior["payload"])
        saved = db.get_ref(conn, job_id, event["problem_ref"], {"problem"})
        return _preview(saved, review_required=event["review_required"])

    assignment = None
    if model.get("schema_version") == "agent.assignment_problem/1":
        from .problems.structured_solver import build_assignment_problem
        artifact = db.resolve_file(conn, job_id, model["artifact_ref"], "problem.artifact_ref")
        if Path(artifact["name"]).suffix.lower() != ".csv":
            raise db.RefError("ASSIGNMENT_INPUT_FORMAT", "برای این مسیر فایل CSV کامل تخصیص لازم است.",
                              {"field_path": "problem.artifact_ref", "expected": ".csv"})
        model, assignment = build_assignment_problem(verify_file(artifact), artifact["ref"], model)
        if assignment["artifact_sha256"] != artifact["sha256"]:
            raise db.RefError("ARTIFACT_SNAPSHOT_CHANGED", "محتوای فایل هنگام ساخت مدل تخصیص تغییر کرد.")
    executable = is_executable({"problem": model})
    default_tolerances = Tolerances().model_dump(mode="json")
    if not executable and model["tolerances"] != default_tolerances:
        raise db.RefError("TOLERANCE_POLICY_MISMATCH", "تلرانس صورت‌بندی باید مطابق سیاست کار باشد.",
                          {"field_path": "problem.tolerances", "expected": default_tolerances})
    files, paths = _data_bindings(conn, job_id, model, verify_file, canonical=executable)
    payload = {"problem": model, "input_bindings": files, "provenance": provenance}
    if routing_requirement != "auto":
        payload["routing_requirement"] = routing_requirement
    if assignment is not None:
        payload["assignment_binding"] = assignment
        payload["assignment_binding_sha256"] = db.digest(assignment)
    if executable:
        payload.update(source_bindings=_source_bindings(conn, job_id, model),
                       checker_binding=_checker_binding(model, files, paths),
                       tolerances=job.get("executable_tolerances") or default_tolerances,
                       evaluator_seed=job["base_seed"])
        checksum = executable_problem_sha256(payload)
    else:
        # Do not replace the canonical hash used by the expression path.
        checksum = db.digest(model)

    active_ref = job.get("active_problem_ref")
    active = db.get_ref(conn, job_id, active_ref, {"problem"}) if active_ref else None
    if (active and checksum == active["sha256"]
            and active.get("routing_requirement", "auto") == routing_requirement
            and active.get("assignment_binding") == assignment):
        saved = active
    else:
        if supersedes_ref != active_ref:
            raise db.RefError("MODEL_REVISION_CONFLICT", "برای ثبت تغییر، به نسخهٔ فعال همین کار اشاره کن.",
                              {"field_path": "supersedes_ref", "expected": active_ref,
                               "repair_hint": "supersedes_ref باید نسخهٔ فعال باشد؛ در نخستین ثبت null است."})
        revision, = conn.execute("SELECT COUNT(*)+1 FROM agent_refs WHERE job=? AND kind='problem'", (job_id,)).fetchone()
        payload.update(revision=revision, supersedes_ref=supersedes_ref)
        ref = db.add_ref(conn, job_id, "problem", payload, content_digest=checksum)
        saved = {"ref": ref, "sha256": checksum, **payload}
        job["active_problem_ref"] = ref
        if "adaptive_evaluation_limit" in job:
            # The conditional limit is fixed at creation. Revisions never reset the
            # job-wide usage ledger. An explicit unconditional cap is mutually exclusive.
            job["budget"]["objective_evaluations"] = (
                job["adaptive_evaluation_limit"] if automatic_budget_applies(saved) else None
            )
        if job.get("review_formulation"):
            job["review"]["approved"] = None
        db.update_job(conn, job)
        db.event(conn, job_id, "problem_saved", problem_ref=ref, revision=revision)
    approval = (job.get("review") or {}).get("approved") or {}
    review_required = bool(job.get("review_formulation") and approval.get("problem_ref") != saved["ref"])
    db.event(conn, job_id, "problem_registered", problem_ref=saved["ref"], revision=saved["revision"],
             invocation_id=provenance["invocation_id"], review_required=review_required)
    return _preview(saved, review_required=review_required)
