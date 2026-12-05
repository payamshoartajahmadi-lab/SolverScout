"""Bind optional user review to a saved formulation and its job-owned input snapshots."""
from pydantic import ValidationError

from p_mc_optimizer.domain.models import strict_json_loads
from p_mc_optimizer.persistence.repository import utc_now

from . import storage as db
from .contracts import TOOLS
from .tools import resolve_problem

REVIEW_TOOLS = {"run_solver", "run_python"}
REVIEW_HINT = ("صورت‌بندی معتبر را در problem یا problem_ref همین کار ارائه کن تا کاربر آن را بازبینی کند. "
               "پیش از آن می‌توانی فایل را با read_data بخوانی.")


def new_review():
    return {"pending": None, "approved": None, "history": []}


def prepare_review(conn, job, tool, call_id, message_id, arguments, verify_file):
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
    if request.problem_ref:
        model = db.get_ref(conn, identity, request.problem_ref, {"problem"})["problem"]
        refs = model["data_refs"]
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
    uploads = conn.execute("SELECT ref FROM agent_uploads WHERE job=?", (identity,))
    inputs = declared | {row["ref"] for row in uploads}
    files = [artifact for artifact in db.file_refs(conn, identity) if artifact["ref"] in inputs]
    for artifact in files:
        verify_file(artifact)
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
    job["review"].update(pending=pending, approved=None)
    job["status"] = "waiting_review"
    db.update_job(conn, job)
    db.event(conn, identity, "formulation_review_requested", tool=tool, review_id=pending["review_id"],
             problem_ref=pending["problem_ref"], revision=pending["revision"])
    return None
