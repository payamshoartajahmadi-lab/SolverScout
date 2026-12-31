"""Authenticated loopback routes for the agent engine."""
import json
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Literal
from fastapi import APIRouter, File, Header, Query, UploadFile
from fastapi.responses import HTMLResponse, PlainTextResponse
from pydantic import ValidationError

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.assistant import AssistantReply, AssistantRequest, converse
from p_mc_optimizer.agent.compute.settings import ComputeSettings, load_compute_settings, save_compute_settings
from p_mc_optimizer.agent.contracts import CreateJob, FormulationReview, UserMessage
from p_mc_optimizer.agent.report import report_html, report_markdown
from p_mc_optimizer.agent.workspace_read import event_page, event_rows, job_summaries, report_view, workspace_snapshot
from p_mc_optimizer.application.errors import ApiError
from p_mc_optimizer.persistence.repository import utc_now

UPLOAD_LIMIT = 20 * 1024 * 1024
SESS = Annotated[str, Header(min_length=24, max_length=128, alias="X-PMC-Agent-Session")]
TYPES = {".csv": "text/csv", ".tsv": "text/tab-separated-values", ".json": "application/json",
         ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
         ".txt": "text/plain", ".md": "text/markdown", ".pdf": "application/pdf"}


def agent_router(engine):
    router = APIRouter(prefix="/agent")
    repo = engine.repo

    @router.post("/assistant", response_model=AssistantReply)
    def assistant(payload: AssistantRequest, session: SESS):
        return converse(engine, payload, session)

    @router.post("/artifacts", status_code=201)
    def upload(file: Annotated[UploadFile, File()], session: SESS):
        name = file.filename or ""
        suffix = Path(name).suffix.lower()
        if name != Path(name).name or "\\" in name or len(name) > 240 or suffix not in TYPES:
            raise ApiError(422, "INVALID_UPLOAD_TYPE", "فایل ورودی باید CSV، TSV، JSON، XLSX، TXT، MD یا PDF باشد.")
        body = file.file.read(UPLOAD_LIMIT + 1)
        if not body or len(body) > UPLOAD_LIMIT:
            raise ApiError(422, "UPLOAD_SIZE_LIMIT", "اندازهٔ فایل باید بین یک بایت و ۲۰ MiB باشد.")
        if suffix in {".csv", ".tsv", ".json", ".txt", ".md"}:
            try:
                text = body.decode("utf-8-sig")
            except UnicodeDecodeError:
                raise ApiError(422, "UNSUPPORTED_ENCODING", "فایل متنی باید UTF-8 باشد.") from None
            if engine.sanitize(text) != text:
                raise ApiError(422, "SECRET_IN_UPLOAD", "کلید یا توکن را در فایل مسئله قرار ندهید.")
        storage_name, digest = db.save_bytes(repo, body, suffix)
        ref = db.new_id()
        with repo.transaction() as conn:
            conn.execute("INSERT INTO agent_uploads VALUES(?,?,?,?,?,?,?,?,?)",
                         (ref, None, sha256(session.encode()).hexdigest(), name, storage_name, TYPES[suffix],
                          digest, len(body), utc_now()))
        return {"artifact_ref": ref, "name": name, "bytes": len(body), "sha256": digest}

    @router.post("/jobs", status_code=202)
    def create(payload: CreateJob, session: SESS,
               idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key",
                                                             pattern=r"^[!-~]{1,200}$")] = None):
        try:
            identity = engine.create(payload, sha256(session.encode()).hexdigest(), idempotency_key=idempotency_key)
        except ValidationError:
            raise ApiError(422, "INVALID_AGENT_BUDGET", "سقف‌های کار با سیاست عامل سازگار نیستند.") from None
        except ValueError as exc:
            raise ApiError(422, getattr(exc, "code", "INVALID_AGENT_POLICY"),
                           getattr(exc, "message_fa", "سیاست منابع معتبر نیست.")) from None
        return {"job_id": identity, "execution_engine": "agent_v1"}

    @router.get("/jobs")
    def jobs():
        with repo.connect() as conn:
            return {"jobs": job_summaries(conn)}

    @router.get("/jobs/{identity}")
    def get(identity: str):
        return engine.public_job(identity)

    @router.post("/jobs/{identity}/messages", status_code=202)
    def answer(identity: str, payload: UserMessage):
        engine.respond(identity, payload)
        return {"job_id": identity, "status": engine.get(identity)["status"]}

    @router.post("/jobs/{identity}/review", status_code=202)
    def review(identity: str, payload: FormulationReview):
        engine.review_formulation(identity, payload)
        return {"job_id": identity, "status": engine.get(identity)["status"]}

    @router.post("/jobs/{identity}/cancel", status_code=202)
    def cancel(identity: str):
        engine.cancel(identity)
        return {"job_id": identity, "status": engine.get(identity)["status"]}

    @router.post("/jobs/{identity}/resume", status_code=202)
    def resume(identity: str):
        engine.resume(identity)
        return {"job_id": identity, "status": engine.get(identity)["status"]}

    @router.get("/jobs/{identity}/events")
    def events(identity: str, after_seq: int = Query(0, ge=0), limit: int = Query(500, ge=1, le=500)):
        with repo.connect() as conn:
            db.get_job(conn, identity)
            return event_page(conn, identity, after_seq, limit, sanitize=engine.sanitize)

    @router.get("/jobs/{identity}/local-explanation")
    def local_explanation(identity: str):
        """For the private workspace only. Downloads always use the export projection."""
        from p_mc_optimizer.agent.source_read import validate_history
        with repo.connect() as conn:
            conn.execute("BEGIN")
            job = db.get_job(conn, identity)
            if job["report"] is None:
                raise db.invalid_state("هنوز گزارش ذخیره نشده است.")
            try:
                validate_history(engine.executor, job, db.refs(conn, identity, "source"), for_model=False)
            except db.RefError as error:
                raise ApiError(409, error.code, error.message_fa) from error
            view = report_view(job["report"], active_problem_ref=job.get("active_problem_ref"), job_id=identity)
            return {k: view[k] for k in ("job_id", "answer_markdown", "narrative_origin")}

    @router.get("/jobs/{identity}/report")
    def report(identity: str, format: Literal["json", "html", "markdown"] = "json"):
        with repo.connect() as conn:
            conn.execute("BEGIN")
            job = db.get_job(conn, identity)
            value = job["report"]
            if value is None:
                raise db.invalid_state("هنوز گزارش ذخیره نشده است.")
            from p_mc_optimizer.agent.knowledge import export_report
            value = export_report(engine.executor, job, db.refs(conn, identity, "source"), value)
            value = report_view(value, active_problem_ref=job.get("active_problem_ref"), job_id=identity)
            if format == "html":
                facts = value["facts"]
                if "workspace" not in facts:
                    workspace = workspace_snapshot(conn, job, active_problem_ref=facts.get("problem_ref"))
                    events = event_rows(conn, identity, include_invocations=False)
                    return HTMLResponse(report_html(value, workspace=workspace, events=events))
                return HTMLResponse(report_html(value))
        if format == "markdown":
            return PlainTextResponse(report_markdown(value), media_type="text/markdown")
        return value

    @router.get("/settings/compute", response_model=ComputeSettings)
    def compute_settings():
        return load_compute_settings(repo.data_dir)

    @router.put("/settings/compute", response_model=ComputeSettings)
    def update_compute_settings(settings: ComputeSettings):
        save_compute_settings(repo.data_dir, settings)
        return settings

    @router.get("/health")
    def health():
        state = engine.gateway.get_profile()
        profile = state.get("profile")
        probe = None
        if profile:
            with repo.connect() as conn:
                for row in conn.execute("SELECT status,metadata FROM agent_model_calls "
                                        "WHERE purpose='agent_connection_test' ORDER BY rowid DESC"):
                    data = json.loads(row["metadata"])
                    binding = data.get("profile", {})
                    if (binding.get("profile_id") == profile["profile_id"] and
                            binding.get("revision") == profile["revision"] and
                            binding.get("credential_generation") == state["credential_status"]["credential_generation"]):
                        probe = {"status": row["status"], "code": data.get("code")}
                        break
        return {"capabilities": engine.executor.capabilities(),
                "profile": {"model": profile["model"], "available": state["credential_status"]["available"]} if profile else None,
                "tool_calling": probe or {"status": "not_tested"}}

    @router.post("/health/test-tool-calling")
    def test_connection():
        return engine.test_connection()

    @router.post("/jobs/{identity}/method-options/{review_id}")
    def method_options(identity: str, review_id: str):
        """Freeze only on explicit preview, against the pending formulation, without dispatch."""
        with repo.transaction() as conn:
            job = db.get_job(conn, identity)
            pending = (job.get("review") or {}).get("pending")
            if (job["status"] != "waiting_review" or job.get("cancel_requested") or not pending
                    or pending["review_id"] != review_id):
                raise db.invalid_state("بازبینی جاری برای این نسخه پیدا نشد.")
            try:
                problem = db.get_ref(conn, identity, pending["problem_ref"], {"problem"})
                if problem["sha256"] != pending["problem_sha256"]:
                    raise db.invalid_state("نسخهٔ مدل با بازبینی جاری یکسان نیست.")
                _, route, remaining, _ = engine.executor.route_snapshot(
                    conn, job, problem, {"tool": "list_capabilities"})
            except db.RefError as error:
                raise ApiError(409, error.code, error.message_fa) from error
            fields = ("solver_id", "implementation_id", "config_id", "catalog_hash", "reason_codes",
                      "pilot_500_compatible", "qualification_sha256", "certificate_hash")
            return {"problem_ref": problem["ref"], "remaining": remaining,
                    **{group: [{k: row[k] for k in fields if k in row} for row in route[group]]
                       for group in ("eligible", "excluded")}}

    @router.get("/method-evidence")
    def method_evidence(offset: int = Query(0, ge=0), limit: int = Query(10, ge=1, le=20)):
        from p_mc_optimizer.agent.knowledge import browse
        return browse(engine, offset=offset, limit=limit)

    @router.get("/sources")
    def sources():
        from p_mc_optimizer.agent.sources import freeze_policy, initial_source_rules
        return {"source_policy": freeze_policy(engine.search_settings), "official_presets": initial_source_rules()}

    return router
