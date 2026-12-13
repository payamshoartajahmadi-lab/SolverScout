"""Bind optional user review to a saved formulation and its job-owned input snapshots."""
from pydantic import ValidationError

from p_mc_optimizer.domain.models import strict_json_loads
from p_mc_optimizer.persistence.repository import utc_now

from . import storage as db
from .contracts import TOOLS
from .formulations import registered_files, require_active_problem, require_expression_solver
from .problems.executable import executable_problem_sha256, is_executable
from .tools import resolve_problem

REVIEW_TOOLS = {"run_solver", "run_python"}
REVIEW_HINT = ("صورت‌بندی معتبر را در problem یا problem_ref همین کار ارائه کن تا کاربر آن را بازبینی کند. "
               "برای مدل اجرایی از register_problem و ارجاع برگشتی استفاده کن. "
               "پیش از آن می‌توانی داده و منبع را با read_data و read_source بخوانی.")


def new_review():
    return {"pending": None, "approved": None, "history": []}


def validate_executable_approval(conn, job, pending, verify_file):
    record = db.get_ref(conn, job["job_id"], pending["problem_ref"], {"problem"})
    if not is_executable(record):
        return
    require_active_problem(job, record)
    if (record["revision"] != pending["revision"] or record["sha256"] != pending["problem_sha256"]
            or executable_problem_sha256(record) != pending["problem_sha256"]):
        raise db.RefError("PROBLEM_SNAPSHOT_CHANGED", "مدل اجرایی با صورت‌بندی بازبینی‌شده یکسان نیست.")
    if record["input_bindings"] != pending["files"]:
        raise db.RefError("ARTIFACT_SNAPSHOT_CHANGED", "فایل‌های مدل با دادهٔ بازبینی‌شده یکسان نیستند.")
    registered_files(conn, job["job_id"], record, verify_file)


def prepare_review(conn, job, tool, call_id, message_id, arguments, verify_file, *, catalog_configuration=None):
    """Return bounded tool arguments, or pause before any invocation is admitted."""
    try:
        data = strict_json_loads(arguments, limit=2 * 1024 * 1024)
    except ValueError:
        raise db.RefError("INVALID_TOOL_ARGUMENTS", "آرگومان ابزار JSON معتبر نیست.") from None
    if not isinstance(data, dict):
        raise db.RefError("INVALID_TOOL_ARGUMENTS", "آرگومان ابزار باید JSON object باشد.")
    if data.get("problem") is None and data.get("problem_ref") is None:
        raise db.RefError("FORMULATION_REQUIRED_FOR_REVIEW", REVIEW_HINT,
                          {"expected": ["problem", "problem_ref"], "repair_hint": REVIEW_HINT})
    try:
        request = TOOLS[tool][0].model_validate(data)
    except ValidationError as error:
        issues = error.errors(include_input=False, include_url=False)[:8]
        raise db.RefError("INVALID_TOOL_ARGUMENTS", "آرگومان ابزار یا صورت‌بندی معتبر نیست.",
                          {"fields": [{"field": list(item["loc"]), "type": item["type"]} for item in issues],
                           "repair_hint": REVIEW_HINT}) from None

    identity = job["job_id"]
    saved = None
    if request.problem_ref:
        saved = db.get_ref(conn, identity, request.problem_ref, {"problem"})
        if tool == "run_solver":
            require_expression_solver(saved)
        require_active_problem(job, saved)
        refs = saved["problem"]["data_refs"]
    else:
        refs = request.problem.data_refs
    declared = {db.resolve_file(conn, identity, ref, f"problem.data_refs.{index}")["ref"]
                for index, ref in enumerate(refs)}
    for index, ref in enumerate(data.get("input_artifact_refs") or []):
        artifact = db.resolve_file(conn, identity, ref, f"input_artifact_refs.{index}")
        if artifact["ref"] not in declared:
            raise db.RefError("FORMULATION_INPUT_NOT_DECLARED", "فایل Python در داده‌های صورت‌بندی ثبت نشده است.",
                              {"field_path": f"input_artifact_refs.{index}", "artifact_alias": artifact["alias"],
                               "repair_hint": "این فایل را به data_refs صورت‌بندی اضافه کن."})
    if is_executable(saved):
        if executable_problem_sha256(saved) != saved["sha256"]:
            raise db.RefError("PROBLEM_SNAPSHOT_CHANGED", "مدل اجرایی با شناسهٔ ثبت‌شده یکسان نیست.")
        files = registered_files(conn, identity, saved, verify_file)
    else:
        uploads = conn.execute("SELECT ref FROM agent_uploads WHERE job=?", (identity,))
        inputs = declared | {row["ref"] for row in uploads}
        files = [artifact for artifact in db.file_refs(conn, identity) if artifact["ref"] in inputs]
        for artifact in files:
            verify_file(artifact)
    if saved is None:
        provenance = {"assistant_message_id": message_id, "tool_call_id": call_id, "origin": "model",
                      "stage": "review_proposal", "tool": tool}
        problem = resolve_problem(conn, job, data, provenance)
        saved = db.get_ref(conn, identity, problem["ref"], {"problem"})
    binding = {"problem_ref": saved["ref"], "problem_sha256": saved["sha256"],
               "revision": saved["revision"], "files": [db.file_metadata(artifact) for artifact in files]}
    approved = job["review"]["approved"]
    if approved and all(approved[key] == value for key, value in binding.items()):
        data.pop("problem", None)
        data["problem_ref"] = saved["ref"]
        return db.dump(data)

    pending = dict(binding, review_id=db.new_id(), requested_at=utc_now(), tool=tool,
                   assistant_message_id=message_id, tool_call_id=call_id)
    if catalog_configuration is not None:
        pending["catalog_configuration"] = catalog_configuration
    job["review"].update(pending=pending, approved=None)
    job["status"] = "waiting_review"
    db.update_job(conn, job)
    db.event(conn, identity, "formulation_review_requested", tool=tool, review_id=pending["review_id"],
             problem_ref=pending["problem_ref"], revision=pending["revision"])
    return None
