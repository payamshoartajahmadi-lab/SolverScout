"""One persisted agent loop, with admission limits before every external action."""
import json
import logging
from threading import Event, Thread
from time import monotonic

import httpx
from filelock import FileLock, Timeout
from pydantic import ValidationError

from p_mc_optimizer.application.errors import ApiError
from p_mc_optimizer.domain.models import strict_json_loads
from p_mc_optimizer.llm.agent_provider import assistant_message
from p_mc_optimizer.llm.provider import error_detail
from p_mc_optimizer.persistence.repository import utc_now

from . import storage as db
from . import adaptive_execution, catalog_inventory, model_refs, paired_comparison, selector_observation
from .answer_json import parse_answer_json
from .capabilities import environment_snapshot
from .compute.settings import load_compute_settings, runner_for, runtime_health
from . import configuration_profile as ela
from .context import REVIEW_ACTION, bounded_context
from .contracts import AskUser, Budget, Final, ProfileProblem, RunSolver, ToolResult, ToolUsage, tool_definitions
from .feedback import json_diagnosis
from .graph import build_graph
from .method_cards import current_reviewed_card, resolve_arguments as resolve_card_arguments
from .model_usage import model_counts, update_provenance
from .problems import Tolerances
from .problems.executable import is_executable
from .problems.mealpy_solver import bind_catalog_configuration, is_catalog_solver
from .review import (
    REVIEW_TOOLS, approved_call, asks_for_formulation_approval, new_review, prepare_review,
    validate_executable_approval, validate_reviewed_call,
)
from .tools import (
    COMPUTE, TOOL_MESSAGE_CHARACTER_LIMIT, ToolExecutor, argument_error, campaign_tool_error,
    compact_capability_card, rejection,
)

LOG = logging.getLogger(__name__)


def unresolved_compute(conn):
    placeholders = ",".join("?" for _ in COMPUTE)
    return conn.execute(f"""SELECT 1 FROM agent_invocations
        WHERE status IN ('reserved','outcome_unknown') AND tool IN ({placeholders})
        LIMIT 1""", tuple(COMPUTE)).fetchone() is not None


def computation_lock(repo):
    path = repo.data_dir / "runtime"
    path.mkdir(mode=0o700, exist_ok=True)
    return FileLock(str(path / "local-computation.lock"), timeout=0)


class Deadline(ValueError):
    pass


def _parse_model_reply(raw_message):
    reply = assistant_message(raw_message)
    if reply.get("tool_calls"):
        return reply, None, None, False
    body, repaired = parse_answer_json(reply["content"] or "")
    if not isinstance(body, dict):
        raise ValueError("INVALID_CONTENT")
    if body.get("kind") == "ask_user":
        return reply, AskUser.model_validate(body).model_dump(mode="json"), None, False
    return reply, None, Final.model_validate(body), repaired


def routing_clarification(result):
    """Use precise validation evidence to request missing user information."""
    if result.get("status") != "rejected" or result.get("tool") not in {"register_problem", "run_solver"}:
        return None
    error = result.get("error") or {}
    fields = (error.get("details") or {}).get("fields", [])
    code = error.get("code")
    questions = []
    if code in {"INVALID_VARIABLE_BOUNDS", "EMPTY_INTEGER_DOMAIN", "INVALID_BINARY_BOUNDS"}:
        field = next((row.get("field", []) for row in fields if "variables" in row.get("field", [])), [])
        index = next((part for part in field if type(part) is int), None)
        variable = f"متغیر شمارهٔ {index + 1}" if index is not None else "متغیر موردنظر"
        questions.append({"id": "bounds", "text_fa": f"کران پایین و بالای معتبر {variable} چیست؟"})
    if any("sense" in row.get("field", []) for row in fields):
        questions.append({"id": "objective_sense", "text_fa": "جهت هدف را مشخص کنید؛ کمینه‌سازی یا بیشینه‌سازی؟"})
    semantics = {"row_entity": "سطرهای جدول نمایندهٔ چه چیزی هستند؟", "column_entity": "ستون‌های هزینه نمایندهٔ چه چیزی هستند؟",
                 "cost_unit": "واحد هزینه چیست؟", "one_to_one": "آیا الزام انتساب دقیقاً یک‌به‌یک برقرار است؟",
                 "row_id_column": "ستون شناسهٔ سطر کدام است؟"}
    for key, question in semantics.items():
        if any(key in row.get("field", []) for row in fields):
            questions.append({"id": key, "text_fa": question})
    if code in {"ASSIGNMENT_ROW_ID_INVALID", "ASSIGNMENT_HEADER_INVALID", "ASSIGNMENT_MATRIX_INCOMPLETE", "ASSIGNMENT_COST_INVALID"}:
        questions.append({"id": "assignment_data", "text_fa": "جدول تخصیص دارای شناسه یا هزینهٔ نامعتبر/ناقص است. دادهٔ درست و ستون شناسه را مشخص کنید."})
    if code == "ASSIGNMENT_EXTRA_CONSTRAINTS_UNSUPPORTED":
        questions.append({"id": "assignment_constraints", "text_fa": "قیدهای اضافهٔ تخصیص باید حفظ شوند. آیا مدل کامل دارای این قیدها را می‌توانید مشخص کنید؟"})
    if not questions:
        return None
    return AskUser(kind="ask_user", message_fa="برای انتخاب مسیر حل، صورت‌بندی یا داده به توضیح شما نیاز دارد.",
                   questions=questions[:3]).model_dump(mode="json")


class Engine:
    def __init__(self, repo, gateway, library, search_settings, *, campaign_guard=None, campaign_tool_guard=None):
        self.repo = repo
        self.gateway = gateway
        self.library = library
        self.search_settings = search_settings
        self.campaign_guard = campaign_guard
        self.campaign_tool_guard = campaign_tool_guard
        self.stop = Event()
        self.executor = ToolExecutor(repo, library, search_settings, self.sanitize)
        self.graph = build_graph(self)

    def sanitize(self, value):
        return self.search_settings.sanitize(self.gateway.broker.sanitize(value))

    def get(self, identity):
        with self.repo.connect() as conn:
            return db.get_job(conn, identity)

    def create(self, payload, session, *, idempotency_key=None):
        from .sources import freeze_policy

        if idempotency_key is not None:
            key = db.digest([session, idempotency_key])
            request_hash = db.digest(payload.model_dump(mode="json"))
            # A lost response must be replayable even after the profile or files change.
            with self.repo.connect() as conn:
                if prior := db.submitted_job(conn, key, request_hash):
                    return prior
        budget = Budget.model_validate(payload.budget_overrides)
        profile = self.gateway.agent_profile(payload.provider_profile_id)
        source_policy = freeze_policy(self.search_settings, payload.source_policy_id,
                                      source_ids=payload.source_ids or None, allow_search=payload.search_allowed and not any(phrase in payload.message for phrase in
                                          ("از جست‌وجوی منابع استفاده نکن", "جست‌وجو نکن", "بدون پژوهش")),
                                      allow_web=payload.web_allowed, allow_stale=payload.allow_stale_sources, library=self.library)
        identity = db.new_id()
        backend = load_compute_settings(self.repo.data_dir).backend
        job = {"schema_version": "agent.job/1", "execution_engine": "agent_v1", "job_id": identity,
               "status": "queued", "termination_reason": None, "profile": profile, "source_policy": source_policy,
               "python_backend": backend, "runtime_environment": environment_snapshot(backend, self.repo.data_dir),
               "model_execution_mode": self.gateway.agent_execution_mode,
               "selector_settings": selector_observation.freeze_settings(self.repo.data_dir),
               "review_formulation": payload.review_formulation, "review": new_review(),
               "active_problem_ref": None, "executable_tolerances": Tolerances().model_dump(mode="json"),
               "base_seed": payload.base_seed, "budget": budget.model_dump(), "created_at": utc_now(),
               "require_verification_for_computed_results": True,
               "cancel_requested": False, "pending_batch": None, "active_seconds": 0.,
               "last_contract_error": None, "contract_repeats": 0, "transient_retries": 0,
               "unknown_active_seconds_charged": 0., "unknown_compute_seconds_charged": 0.,
               "fresh_documents": 0, "report": None, "question": None, "ordinal": 0}
        if payload.configuration_policy != "off":
            job["configuration_policy"] = payload.configuration_policy
        if payload.execution_policy != "off":
            job["execution_policy"] = payload.execution_policy
        if payload.adaptive_evaluation_limit is not None:
            job["adaptive_evaluation_limit"] = payload.adaptive_evaluation_limit
        if payload.fixed_method_requested:
            job["fixed_method_requested"] = True
        with self.repo.transaction() as conn:
            # BEGIN IMMEDIATE serializes competing first submissions, including their uploads.
            if idempotency_key is not None:
                if prior := db.submitted_job(conn, key, request_hash):
                    return prior
                db.record_submission(conn, key, request_hash, identity)
            conn.execute("INSERT INTO agent_jobs VALUES(?,?,?)", (identity, job["status"], db.dump(job)))
            total = 0
            for ref in payload.upload_refs:
                row = conn.execute("SELECT * FROM agent_uploads WHERE ref=? AND owner=?", (ref, session)).fetchone()
                if row is None or row["job"] is not None:
                    raise db.invalid_state("فایل بارگذاری‌شده به این نشست تعلق ندارد یا قبلاً استفاده شده است.")
                total += row["size"]
                if total > 50 * 1024 * 1024:
                    raise ApiError(422, "UPLOAD_TOTAL_LIMIT", "فایل‌های کار بیش از ۵۰ MiB هستند.")
                upload = {k: row[k] for k in ("name", "size", "storage_name", "media_type")}
                conn.execute("UPDATE agent_uploads SET job=? WHERE ref=?", (identity, ref))
                db.add_ref(conn, identity, "artifact", upload, content_digest=row["digest"], identity=ref)
            db.message(conn, identity, db.new_id(), {"role": "user", "content": payload.message})
            db.event(conn, identity, "queued")
        return identity

    def respond(self, identity, payload):
        with self.repo.transaction() as conn:
            job = db.get_job(conn, identity)
            prior = conn.execute("SELECT payload FROM agent_messages WHERE job=? AND id=?",
                                 (identity, payload.client_message_id)).fetchone()
            body = {"role": "user", "content": payload.message}
            if prior:
                if json.loads(prior[0]) != body:
                    raise db.invalid_state("شناسهٔ پیام قبلاً با متن دیگری استفاده شده است.")
                return
            if job["status"] != "waiting_user":
                raise db.invalid_state()
            db.message(conn, identity, payload.client_message_id, body)
            job.update(status="queued", question=None, termination_reason=None)
            db.update_job(conn, job)
            db.event(conn, identity, "user_answered")

    def review_formulation(self, identity, payload):
        comment = self.sanitize(payload.comment.strip()) if payload.comment else None
        binding = {key: getattr(payload, key) for key in ("review_id", "problem_ref", "problem_sha256")}
        if payload.revision is not None:
            binding["revision"] = payload.revision
        with self.repo.transaction() as conn:
            job = db.get_job(conn, identity)
            if not job.get("review_formulation") or job["cancel_requested"] or job["status"] == "cancelled":
                raise db.invalid_state("این اجرا بازبینی قابل ثبت ندارد.")
            review = job["review"]
            previous = next((item for item in review["history"] if item["review_id"] == payload.review_id), None)
            decision = {"decision": payload.decision, "comment": comment}
            if previous and all(previous[key] == value for key, value in (binding | decision).items()):
                return
            pending = review["pending"]
            if (job["status"] != "waiting_review" or not pending
                    or not all(pending[key] == value for key, value in binding.items())
                    or job["pending_batch"] != pending["assistant_message_id"]):
                raise db.invalid_state("این تصمیم به بازبینی جاری تعلق ندارد.")
            if payload.decision == "approve":
                try:
                    validate_executable_approval(conn, job, pending, self.executor.artifact_path)
                except db.RefError as error:
                    raise ApiError(409, error.code, error.message_fa,
                                   field_errors=[error.details] if error.details else None) from None

            recorded = dict(pending, **decision, decided_at=utc_now())
            review["history"].append(recorded)
            review["pending"] = None
            review["approved"] = recorded if payload.decision == "approve" else None
            if payload.decision == "revise":
                self.request_formulation_revision(conn, job, pending, comment)
            job.update(status="queued", termination_reason=None)
            db.update_job(conn, job)
            kind = "formulation_review_approved" if payload.decision == "approve" else "formulation_revision_requested"
            db.event(conn, identity, kind, review_id=payload.review_id,
                     problem_ref=payload.problem_ref, revision=pending["revision"])

    def request_formulation_revision(self, conn, job, pending, comment):
        identity = job["job_id"]
        batch_id = pending["assistant_message_id"]
        batch = next(item for item in db.messages(conn, identity) if item["id"] == batch_id)
        for item in batch["tool_calls"]:
            call_id = item["id"]
            if self.has_batch_reply(conn, identity, batch_id, call_id):
                continue
            result = rejection(item["function"]["name"], None, "FORMULATION_REVISION_REQUESTED",
                               "کاربر خواسته است صورت‌بندی پیش از اجرای ابزار اصلاح شود.",
                               {"problem_ref": pending["problem_ref"], "revision": pending["revision"]})
            conn.execute("INSERT INTO agent_unadmitted VALUES(?,?,?,?)", (identity, batch_id, call_id, db.dump(result)))
            self.tool_message(conn, identity, call_id, result)
        db.message(conn, identity, db.new_id(), {"role": "user", "content": comment, "purpose": "formulation_revision"})
        job["pending_batch"] = None
        job.pop("pending_comparison_sha256", None)

    def cancel(self, identity):
        with self.repo.transaction() as conn:
            job = db.get_job(conn, identity)
            if job["status"] in {"completed", "failed", "cancelled", "interrupted"}:
                return
            job["cancel_requested"] = True
            if job["status"] in {"queued", "waiting_user", "waiting_review"}:
                if job.get("review_formulation"):
                    job["review"]["pending"] = None
                self.finish(conn, job, "cancelled", "user_cancelled")
            else:
                db.update_job(conn, job)
                db.event(conn, identity, "cancellation_requested")

    def recover(self):
        with self.repo.transaction() as conn:
            reserved_model = conn.execute("SELECT job,metadata FROM agent_model_calls WHERE status='reserved'").fetchall()
            for row in reserved_model:
                if row["job"]:
                    job = db.get_job(conn, row["job"])
                    job["unknown_active_seconds_charged"] = job.get("unknown_active_seconds_charged", 0.) + (
                        json.loads(row["metadata"]).get("reserved_seconds", 0))
                    db.update_job(conn, job)
            conn.execute("UPDATE agent_model_calls SET status='outcome_unknown' WHERE status='reserved'")
            rows = conn.execute("SELECT id FROM agent_jobs WHERE status='running'").fetchall()
            for row in rows:
                job = db.get_job(conn, row["id"])
                conn.execute("UPDATE agent_invocations SET status='outcome_unknown' WHERE job=? AND status='reserved'",
                             (row["id"],))
                if job.get("execution_policy") == "adaptive_v1":
                    for item in conn.execute(
                        "SELECT id FROM agent_invocations WHERE job=? AND status='outcome_unknown'", (row["id"],)
                    ).fetchall():
                        adaptive_execution.settle(conn, job, item["id"])
                unknown = conn.execute("SELECT 1 FROM agent_invocations WHERE job=? AND status='outcome_unknown'",
                                       (row["id"],)).fetchone()
                if job.get("cancel_requested") and not unknown:
                    self.finish(conn, job, "cancelled", "user_cancelled")
                else:
                    self.finish(conn, job, "interrupted", "tool_outcome_unknown" if unknown else "runtime_shutdown")

    def resume(self, identity):
        job = self.get(identity)
        with self.repo.connect() as conn:
            rows = [dict(row) for row in conn.execute(
                "SELECT * FROM agent_invocations WHERE job=? AND status='outcome_unknown'", (identity,))]
        # Early paired jobs could close on cancellation before reconciling a
        # worker. Permit only explicit settlement of that exact outstanding pair.
        if job["status"] != "interrupted" and not (
            job["status"] == "cancelled" and job.get("cancel_requested") and rows
            and job.get("pending_comparison_sha256")
            and all(row["tool"] == "run_solver" and row["message_id"] == job["pending_batch"]
                    and (json.loads(row["arguments"]).get("comparison_pair") or {}).get("request_sha256")
                    == job["pending_comparison_sha256"] for row in rows)
        ):
            raise db.invalid_state()
        original_status = job["status"]
        for row in rows:
            meta = json.loads(row["arguments"])
            tool = row["tool"]
            if tool == "run_python":
                backend = meta.get("python_backend", "docker")
                location = {"data_dir": self.repo.data_dir} if backend == "local_process" else {}
                outcome = runner_for(backend).reconcile(job_id=identity, invocation_id=row["id"],
                                                        runtime_binding=meta.get("runtime_binding"), **location)
                if outcome["status"] == "outcome_unknown":
                    raise db.invalid_state("پایان اجرای قبلی Python هنوز تأیید نشده است.")
            elif tool == "verify_solution" and meta.get("executable_verification"):
                from .compute.local_runner import reconcile_verification

                if not reconcile_verification(job_id=identity, invocation_id=row["id"], data_dir=self.repo.data_dir,
                                              runtime_binding=meta.get("runtime_binding")):
                    raise db.invalid_state("پایان پردازهٔ بررسی مدل اجرایی هنوز تأیید نشده است.")
            elif tool in COMPUTE:
                from .problems import numeric
                if not numeric.reconcile(self.repo.data_dir, row["id"]):
                    raise db.invalid_state("پایان پردازهٔ محاسباتی هنوز تأیید نشده است.")
        with self.repo.transaction() as conn:
            job = db.get_job(conn, identity)
            outstanding = {r["id"] for r in conn.execute(
                "SELECT id FROM agent_invocations WHERE job=? AND status='outcome_unknown'", (identity,))}
            if job["status"] != original_status or outstanding != {row["id"] for row in rows}:
                raise db.invalid_state()
            for row in rows:
                if row["tool"] == ela.TOOL:
                    recovered = ela.recovered_profile(conn, job, row["id"], self.executor.artifact_path)
                    if recovered is not None:
                        data, elapsed = recovered
                        result = ToolResult(
                            invocation_id=row["id"], tool=ela.TOOL, status="succeeded", data=data,
                            artifact_refs=[data["history_artifact_ref"]],
                            usage=ToolUsage(elapsed_seconds=elapsed, compute_seconds=elapsed,
                                            objective_evaluations=ela.PROFILE_FE, evaluation_accounting="metered"),
                        ).model_dump(mode="json")
                        conn.execute("UPDATE agent_invocations SET status='succeeded', result=?, reserved=0 WHERE id=?",
                                     (db.dump(result), row["id"]))
                        if row["result"] is None:
                            job["active_seconds"] += elapsed
                        adaptive_execution.settle(conn, job, row["id"])
                        continue
                result = rejection(row["tool"], row["id"], "EXECUTION_INTERRUPTED",
                                   "پایان فعالیت قبلی تأیید شد، خروجی کامل در دسترس نیست.", status="failed")
                unknown_time = row["reserved"]
                unknown_active = row["reserved"]
                if row["tool"] in COMPUTE:
                    result["usage"]["evaluation_accounting"] = "unmetered"
                    if row["result"]:
                        # The interrupted invocation may already have published
                        # partial counts. Preserve those charges; reserve only the
                        # unknown remainder of its existing time envelope.
                        previous_usage = json.loads(row["result"]).get("usage") or {}
                        accounting = ("unmetered" if previous_usage.get("evaluation_accounting") == "unmetered"
                                      and previous_usage.get("objective_evaluations") is None else "partial")
                        result["usage"].update(previous_usage, evaluation_accounting=accounting)
                        unknown_time = max(0.0, row["reserved"] - previous_usage.get("compute_seconds", 0.0))
                        unknown_active = max(0.0, row["reserved"] - previous_usage.get("elapsed_seconds", 0.0))
                    job["unknown_compute_seconds_charged"] = job.get("unknown_compute_seconds_charged", 0.) + unknown_time
                if row["tool"] == ela.TOOL:
                    ticket = job["profile_sampling"]
                    result["usage"].update(evaluation_accounting="partial",
                                           objective_evaluations=ticket["known_started"])
                    ticket["unknown_charged"] = ela.PROFILE_FE - ticket["known_started"]
                conn.execute("UPDATE agent_invocations SET status='failed', result=?, reserved=0 WHERE id=?",
                             (db.dump(result), row["id"]))
                job["unknown_active_seconds_charged"] = job.get("unknown_active_seconds_charged", 0.) + unknown_active
                adaptive_execution.settle(conn, job, row["id"])
            if job.get("cancel_requested"):
                self.finish(conn, job, "cancelled", "user_cancelled")
                return
            job.update(status="queued", termination_reason=None, report=None, cancel_requested=False)
            db.update_job(conn, job)
            db.event(conn, identity, "resumed")

    def start_worker(self):
        self.recover()
        thread = Thread(target=self.serve, name="solverscout-agent-engine", daemon=True)
        thread.start()
        return thread

    def serve(self):
        while not self.stop.is_set():
            try:
                with computation_lock(self.repo):
                    if self.run_one():
                        continue
            except Timeout:
                pass
            self.stop.wait(0.25)

    def run_one(self):
        with self.repo.transaction() as conn:
            if unresolved_compute(conn):
                return False
            first = conn.execute("SELECT id FROM agent_jobs WHERE status='queued' ORDER BY rowid LIMIT 1").fetchone()
            if first is None:
                return False
            job = db.get_job(conn, first["id"])
            job["status"] = "running"
            db.update_job(conn, job)
            db.event(conn, first["id"], "running")
        try:
            self.graph.invoke({"job_id": first["id"], "action": "model"}, config={"recursion_limit": 500})
        except Exception as exc:
            LOG.error("Agent runtime interrupted (%s)", type(exc).__name__)
            self.recover()
        return True

    def next_action(self, identity):
        job = self.get(identity)
        if job["status"] != "running":
            return "stop"
        return "tools" if job["pending_batch"] else "model"

    def usage(self, conn, job, *, book=None):
        identity = job["job_id"]
        if book is None:
            book = adaptive_execution.ledger(conn, job, include_usage=True)
        calls = [dict(row) for row in conn.execute(
            "SELECT status,metadata FROM agent_model_calls WHERE job=?", (identity,))]
        tokens = [json.loads(row["metadata"]).get("usage") or {} for row in calls]
        provenance = model_counts(calls)
        provenance["replay_model_calls"] += conn.execute(
            "SELECT count(*) FROM agent_events WHERE job=? AND json_extract(payload, '$.type')='model_replayed'",
            (identity,),
        ).fetchone()[0]
        return {"model_calls": book["model_used"], **provenance, "tool_invocations": book["tool_used"],
                "unadmitted_tool_calls": conn.execute("SELECT count(*) FROM agent_unadmitted WHERE job=?", (identity,)).fetchone()[0],
                "fresh_documents": job.get("fresh_documents", 0), "active_seconds": job.get("active_seconds", 0.),
                "compute_seconds": book["compute_seconds"], "reserved_compute_seconds": book["reserved_seconds"],
                "known_objective_evaluations": book["known_fe"],
                "unknown_active_seconds_charged": book["unknown_active_seconds_charged"],
                "unknown_compute_seconds_charged": book["unknown_compute_seconds_charged"],
                "unknown_compute_calls": len(book["unresolved"]), **book["usage"],
                "known_input_tokens": sum(x.get("prompt_tokens") or 0 for x in tokens),
                "known_output_tokens": sum(x.get("completion_tokens") or 0 for x in tokens),
                "unknown_token_calls": sum(x.get("prompt_tokens") is None or x.get("completion_tokens") is None for x in tokens),
                "cost": None}

    def finish(self, conn, job, status, reason, final=None):
        from .report import snapshot
        job.update(status=status, termination_reason=reason)
        db.event(conn, job["job_id"], "stopped", status=status, reason=reason)
        job["report"] = snapshot(conn, job, self.usage(conn, job), final)
        db.update_job(conn, job)

    def stop_if_needed(self, conn, job):
        if job["cancel_requested"]:
            self.finish(conn, job, "cancelled", "user_cancelled")
        elif self.stop.is_set():
            self.finish(conn, job, "interrupted", "runtime_shutdown")
        else:
            return False
        return True

    def contract_failure(self, conn, job, code, *, details=None):
        count = job["contract_repeats"] + 1 if job["last_contract_error"] == code else 1
        job.update(contract_repeats=count, last_contract_error=code)
        db.event(conn, job["job_id"], "contract_feedback", code=code)
        if count > 2 or code == "TOOL_CALLING_UNSUPPORTED":
            self.finish(conn, job, "failed", "contract_error")
            return "stop"
        content = "بازخورد قرارداد برنامه: " + code + ". پاسخ معتبر را دوباره تولید کن."
        if details:
            if details.get("allowed_refs") and details.get("expected") != ["source"]:
                by_ref = {ref: alias for alias, ref in model_refs.for_job(conn, job["job_id"]).items()}
                aliases = [by_ref[ref] for ref in details["allowed_refs"] if ref in by_ref]
                if aliases:
                    details = {**details, "allowed_aliases": aliases}
            content += "\n" + db.dump({"code": code, "details": self.sanitize(details)})
        db.message(conn, job["job_id"], db.new_id(), {"role": "user", "content": content})
        db.update_job(conn, job)
        return "model"

    def call_model(self, identity):
        from .report import check_final

        response_deadline = None
        with self.repo.transaction() as conn:
            job = db.get_job(conn, identity)
            if self.stop_if_needed(conn, job):
                return "stop"
            prior = conn.execute("SELECT * FROM agent_model_calls WHERE job=? AND status='received' ORDER BY rowid LIMIT 1",
                                 (identity,)).fetchone()
            if prior:
                call_id, outcome = prior["id"], json.loads(prior["response"])
            else:
                call_id, outcome = db.new_id(), None
            book = adaptive_execution.ledger(conn, job, include_usage=True)
            usage = self.usage(conn, job, book=book)
            remaining = book["free_active_seconds"]
            if not prior and (remaining <= 0 or usage["model_calls"] >= job["budget"]["model_calls"]):
                self.finish(conn, job, "completed", "budget_exhausted")
                return "stop"
            if not prior:
                from .source_read import validate_history
                try:
                    validate_history(self.executor, job, db.refs(conn, identity, "source"), for_model=True)
                except db.RefError as error:
                    db.event(conn, identity, "source_unavailable", code=error.code, message_fa=error.message_fa)
                    self.finish(conn, job, "failed", "contract_error")
                    return "stop"
                history = db.messages(conn, identity)
                refs = [r for r in db.refs(conn, identity) if r["kind"] not in {"source_document", "catalog_inventory"}]
                working = [{"ref": r["ref"], "kind": r["kind"], **{k: r[k] for k in
                            ("name", "title", "revision", "problem_ref", "solver_id", "config_id", "candidate_refs",
                             "verification_status", "backend_status", "status",
                             "source_kind", "document_sha256") if k in r}}
                           for r in refs if r["kind"] not in {"configuration_profile", "routing_decision", "routing_outcome",
                                                               "selector_decision", "selector_outcome",
                                                               "execution_plan", "execution_outcome", "execution_rejection"}]
                active_ref = job.get("active_problem_ref")
                latest = next((r for r in reversed(refs) if r["kind"] == "problem"
                               and (active_ref is None or r["ref"] == active_ref)), None)
                latest_problem = None
                if latest:
                    latest_problem = {"ref": latest["ref"], "revision": latest["revision"],
                                      "problem_sha256": latest["sha256"],
                                      "representation": "executable" if is_executable(latest) else "expression",
                                      "problem": latest["problem"] if len(db.dump(latest["problem"])) <= 8000 else None,
                                      "routing_requirement": latest.get("routing_requirement", "auto")}
                state = {"job": identity, "refs": working,
                         "input_files": [db.file_metadata(r) for r in db.file_refs(conn, identity, records=refs)],
                         "latest_problem": latest_problem, "remaining": {
                    key: max(0, job["budget"][key] - usage[key]) for key in
                    ("model_calls", "tool_invocations", "search_invocations", "fresh_documents", "python_invocations")},
                    "source_ids": job["source_policy"].get("source_ids"),
                    "base_seed": job["base_seed"]}
                state["remaining"].update(adaptive_execution.remaining_budget(book, job["budget"]))
                if active_ref or job.get("review_formulation"):
                    state["active_problem_ref"] = active_ref
                if job.get("review_formulation"):
                    state["review_formulation"] = True
                    if latest and active_ref:
                        card = current_reviewed_card(conn, job, latest, self.executor)
                        if card:
                            state["reviewed_method_card"] = card
                if job.get("fixed_method_requested"):
                    state["fixed_method_budget"] = adaptive_execution.fixed_method_budget(book)
                    if not state["fixed_method_budget"]["can_verify"]:
                        state["final_response_reserved"] = True
                configuration_policy = job.get("configuration_policy", "off")
                if job.get("execution_policy") == "adaptive_v1":
                    state["execution_policy"] = "adaptive_v1"
                    if "adaptive_evaluation_limit" in job:
                        state["adaptive_evaluation_limit"] = job["adaptive_evaluation_limit"]
                    state["fixed_method_requested"] = job.get("fixed_method_requested", False)
                    state["adaptive_execution"] = adaptive_execution.model_summary(conn, job)
                    if (state["adaptive_execution"].get("stages")
                            and state["remaining"]["model_calls"] <= 1):
                        state["final_response_reserved"] = True
                if configuration_policy == ela.POLICY:
                    state["configuration_policy"] = configuration_policy
                    try:
                        recommendation = ela.current_summary(conn, job)
                    except db.RefError:
                        recommendation = None
                    if recommendation is not None:
                        state["configuration_profile"] = recommendation
                model_refs.project(history, state, model_refs.aliases(refs), TOOL_MESSAGE_CHARACTER_LIMIT)
        if outcome is None:
            backend = job.get("python_backend", "docker")
            initial = self.executor.capabilities(backend=backend, environment=job.get("runtime_environment"),
                                                 include_catalog=False)
            state["python_backend"] = backend
            state["runtime_fingerprint"] = initial["runtime"]["fingerprint"]
            state["capabilities"] = [{k: r[k] for k in ("id", "kind", "available", "reason_code", "installed_version")}
                                     for r in initial["items"]
                                     if r.get("kind") in {"tool", "python_library"} or r["id"].startswith(("scipy.", "ortools."))]
            try:
                messages = bounded_context(history, state, job["budget"]["context_characters"])
            except ValueError:
                with self.repo.transaction() as conn:
                    job = db.get_job(conn, identity)
                    self.finish(conn, job, "completed", "budget_exhausted")
                return "stop"
            def reserve(request):
                with self.repo.transaction() as conn:
                    current = db.get_job(conn, identity)
                    if current["cancel_requested"] or self.stop.is_set():
                        raise Deadline("Cancelled before model dispatch")
                    if self.campaign_guard:
                        self.campaign_guard(identity, call_id)
                    conn.execute("INSERT INTO agent_model_calls VALUES(?,?,?,?,?,?,?,?)",
                                 (call_id, identity, "agent_turn", "reserved", db.dump(request), None,
                                  db.dump({"reserved_seconds": min(job["budget"]["model_timeout_seconds"], remaining),
                                           "execution_mode": self.gateway.agent_execution_mode, "dispatch_started": False,
                                           "response_received": False}), utc_now()))
                    db.event(conn, identity, "model_reserved", call_id=call_id)

            def dispatch_started():
                with self.repo.transaction() as conn:
                    if db.get_job(conn, identity)["cancel_requested"] or self.stop.is_set():
                        raise Deadline("Cancelled before model dispatch")
                    update_provenance(conn, call_id, dispatch_started=True)
                    db.event(conn, identity, "model_sending", call_id=call_id)

            def response_received():
                with self.repo.transaction() as conn:
                    update_provenance(conn, call_id, response_received=True)
                    db.event(conn, identity, "model_response_received", call_id=call_id)

            try:
                tools = tool_definitions(
                    configuration_policy=configuration_policy, execution_policy=job.get("execution_policy", "off"),
                    fixed_method_requested=job.get("fixed_method_requested", False))
                if fixed := state.get("fixed_method_budget"):
                    tools = [t for t in tools if adaptive_execution.fixed_tool_allowed(fixed, t["function"]["name"])] or None
                outcome = self.gateway.agent_chat(job["profile"], messages, tools,
                    job["budget"]["output_tokens"], min(job["budget"]["model_timeout_seconds"], remaining), reserve,
                    on_dispatch=dispatch_started, on_response=response_received)
            except (ApiError, Deadline) as exc:
                with self.repo.transaction() as conn:
                    conn.execute("UPDATE agent_model_calls SET status='not_dispatched' WHERE id=? AND status='reserved'",
                                 (call_id,))
                    job = db.get_job(conn, identity)
                    if not self.stop_if_needed(conn, job):
                        db.event(conn, identity, "provider_error", code=getattr(exc, "error_code", "MODEL_SEND_BLOCKED"))
                        self.finish(conn, job, "failed", "provider_error")
                return "stop"
            response_deadline = outcome.pop("dispatch_deadline", None)
            with self.repo.transaction() as conn:
                job = db.get_job(conn, identity)
                job["active_seconds"] += outcome["metadata"]["elapsed_seconds"]
                update_provenance(conn, call_id, **outcome["metadata"])
                conn.execute("UPDATE agent_model_calls SET status=?,response=? WHERE id=?",
                             (outcome["status"], db.dump(outcome), call_id))
                db.update_job(conn, job)
        with self.repo.transaction() as conn:
            job = db.get_job(conn, identity)
            if self.stop_if_needed(conn, job):
                return "stop"
            if prior:
                db.event(conn, identity, "model_replayed", call_id=call_id, execution_mode="replay",
                         dispatch_started=False, response_received=False)
            if outcome["status"] != "received":
                error = outcome.get("error") or {}
                db.event(conn, identity, "provider_error", code=error.get("error_code"))
                if error.get("retryable") and not error.get("retry_after") and job["transient_retries"] == 0:
                    job["transient_retries"] += 1
                    db.update_job(conn, job)
                    return "model"
                self.finish(conn, job, "failed", "provider_error")
                return "stop"
            conn.execute("UPDATE agent_model_calls SET status='processed' WHERE id=?", (call_id,))
            try:
                if response_deadline is None:
                    reply, question, final, repaired = _parse_model_reply(outcome["raw"])
                else:
                    reply, question, final, repaired = response_deadline.run(lambda: _parse_model_reply(outcome["raw"]))
                try:
                    if final is not None:
                        if repaired:
                            update_provenance(conn, call_id, local_json_repair="latex_escape")
                        expanded = model_refs.expand_final(final, model_refs.for_job(conn, identity))
                        if repaired or expanded is not final:
                            final = expanded
                            reply["content"] = db.dump(final.model_dump(mode="json"))
                        check_final(conn, identity, final,
                                    require_verification=job.get("require_verification_for_computed_results", False))
                finally:
                    if response_deadline is not None:
                        response_deadline.check()
            except httpx.TimeoutException:
                # The usage and dispatch telemetry have already been recorded.
                late = {**outcome, "status": "outcome_unknown", "raw": None, "error": error_detail("PROVIDER_TIMEOUT")}
                conn.execute("UPDATE agent_model_calls SET status=?,response=? WHERE id=?",
                             (late["status"], db.dump(late), call_id))
                db.event(conn, identity, "provider_error",
                         code=response_deadline.reason if response_deadline is not None else "PROVIDER_TIMEOUT")
                self.finish(conn, job, "failed", "provider_error")
                return "stop"
            except (ValueError, ValidationError) as exc:
                code = getattr(exc, "code", None) or str(exc)
                if not code.isascii() or not code.replace("_", "").isalnum() or len(code) > 100:
                    code = "INVALID_ASSISTANT_CONTENT"
                details = exc.details if isinstance(exc, db.RefError) else None
                if isinstance(exc, json.JSONDecodeError):
                    details = json_diagnosis(exc)
                return self.contract_failure(conn, job, code, details=details)
            if reply.get("tool_calls"):
                bindings = model_refs.bind_calls(reply["tool_calls"], model_refs.for_job(conn, identity))
                if bindings:
                    reply["ref_bindings"] = bindings
                db.message(conn, identity, call_id, reply)
                if paired_comparison.proposal(reply["tool_calls"]) is not None:
                    job["pending_comparison_sha256"] = db.digest(reply["tool_calls"])
                job.update(pending_batch=call_id, last_contract_error=None, contract_repeats=0)
                db.update_job(conn, job)
                return "tools"
            if question is not None:
                if job.get("review_formulation") and asks_for_formulation_approval(question):
                    return self.contract_failure(conn, job, "FORMULATION_REVIEW_REQUIRED",
                                                 details={"repair_hint": REVIEW_ACTION})
                db.message(conn, identity, call_id, {"role": "assistant", "content": db.dump(question)})
                job.update(status="waiting_user", question=question, last_contract_error=None, contract_repeats=0)
                db.update_job(conn, job)
                db.event(conn, identity, "waiting_user")
                return "stop"
            db.message(conn, identity, call_id, reply)
            self.finish(conn, job, "completed", "final_answer", final)
            return "stop"

    def dispatch_tools(self, identity):
        job = self.get(identity)
        backend = job.get("python_backend", "docker")
        with self.repo.connect() as conn:
            batch = next(row for row in db.messages(conn, identity) if row["id"] == job["pending_batch"])
            bindings = batch.get("ref_bindings", {})
            names = model_refs.for_job(conn, identity) if bindings else {}
        try:
            if not isinstance(bindings, dict) or any(key not in names or names[key] != ref
                                                     for key, ref in bindings.items()):
                raise db.RefError("INVALID_REFERENCE", "پیوند نام کوتاه با رکورد این کار تغییر کرده است.")
            paired = paired_comparison.expand(job, batch["tool_calls"])
        except db.RefError as error:
            # A pair cannot share a turn with another action. Reject the entire
            # native batch before it can mutate the active problem or spend FE.
            with self.repo.transaction() as conn:
                job = db.get_job(conn, identity)
                for item in batch["tool_calls"]:
                    function, key = item["function"], item["id"]
                    result = self.sanitize(rejection(function["name"], None, error.code, error.message_fa, error.details))
                    conn.execute("INSERT OR IGNORE INTO agent_unadmitted VALUES(?,?,?,?)",
                                 (identity, batch["id"], key, db.dump(result)))
                    adaptive_execution.record_unadmitted(conn, job, batch["id"], key, function["name"],
                                                         function["arguments"], error.code)
                    self.tool_message(conn, identity, key, result)
                job["pending_batch"] = None
                job.pop("pending_comparison_sha256", None)
                db.update_job(conn, job)
                return "stop" if self.stop_if_needed(conn, job) else "model"

        def respond(conn, key, result):
            if not paired:
                self.tool_message(conn, identity, key, result)

        clarification = None
        for provider_call in paired or batch["tool_calls"]:
            pair = provider_call["comparison_pair"] if paired else None
            tool = provider_call["function"]["name"]
            call_id = provider_call["id"]
            raw_args = model_refs.expand_arguments(tool, provider_call["function"]["arguments"], bindings)
            approval = approved_call(job, batch["id"], call_id)
            review_error = None
            if approval is not None and tool != "run_solver":
                try:
                    validate_reviewed_call(approval, tool, raw_args)
                except db.RefError as error:
                    review_error = error
            uses_python_runtime = tool == "run_python" or (tool == "verify_solution" and backend == "local_process")
            runtime = (runtime_health(backend, self.repo.data_dir)
                       if uses_python_runtime and review_error is None and not self.stop.is_set() else {})
            binding = runtime.get("runtime_binding")
            with self.repo.transaction() as conn:
                job = db.get_job(conn, identity)
                old = conn.execute("SELECT result FROM agent_invocations WHERE job=? AND message_id=? AND call_id=?",
                                   (identity, batch["id"], call_id)).fetchone()
                old_unadmitted = conn.execute(
                    "SELECT 1 FROM agent_unadmitted WHERE job=? AND message_id=? AND call_id=?",
                    (identity, batch["id"], call_id)).fetchone()
                if old:
                    if old["result"] and not self.has_batch_reply(conn, identity, batch["id"], call_id):
                        respond(conn, call_id, json.loads(old["result"]))
                    continue
                if old_unadmitted:
                    continue
                if pair and pair["position"] == 2:
                    if not adaptive_execution.completed_pair_pilot(conn, identity, batch["id"], pair):
                        # Unknown worker outcomes must stay reconcilable even on cancellation.
                        break
                    if self.stop_if_needed(conn, job):
                        return "stop"
                if tool == "run_solver":
                    try:
                        raw_args = resolve_card_arguments(conn, job, raw_args, self.executor)
                        if approval is not None:
                            validate_reviewed_call(approval, tool, raw_args)
                    except db.RefError as error:
                        review_error = error
                book = adaptive_execution.ledger(conn, job, include_usage=True)
                usage = self.usage(conn, job, book=book)
                budget = job["budget"]
                active = book["free_active_seconds"]
                available = adaptive_execution.tool_budget(book, budget, {"tool": tool})
                allocation_fe = available["solver_objective_evaluations" if tool == "run_solver" else "objective_evaluations"]
                protected = adaptive_execution.protected_actions(conn, job)
                fixed = (adaptive_execution.fixed_method_budget(book, dispatch=True)
                         if job.get("fixed_method_requested") else None)
                reason = None
                if usage["unknown_compute_calls"]:
                    reason = "TOOL_OUTCOME_UNKNOWN"
                elif job["cancel_requested"] or self.stop.is_set():
                    reason = "EXECUTION_STOPPED"
                elif usage["tool_invocations"] >= budget["tool_invocations"] or active <= 0:
                    reason = "BUDGET_EXHAUSTED"
                elif protected and protected.get("error"):
                    reason = protected["error"]
                elif protected and usage["model_calls"] >= budget["model_calls"]:
                    reason = "P7_FINAL_RESPONSE_RESERVED"
                elif not adaptive_execution.fixed_tool_allowed(fixed, tool):
                    reason = "FIXED_METHOD_RESERVE_REQUIRED" if fixed["can_verify"] else "FINAL_RESPONSE_RESERVED"
                elif protected and tool not in COMPUTE and (
                    budget["tool_invocations"] - usage["tool_invocations"] <= protected["tool_slots"]
                    or active <= protected["active_seconds"]
                ):
                    reason = "P7_VERIFICATION_RESERVE_REQUIRED"
                if reason:
                    message = {
                        "FINAL_RESPONSE_RESERVED": "این نوبت برای پاسخ نهایی محفوظ است.",
                        "FIXED_METHOD_RESERVE_REQUIRED": "برای حل باید دو ارسال بعدی برای بررسی و گزارش باقی بماند. "
                                                         "اگر جواب قابل بررسی نداری، نتیجهٔ ناقص بده.",
                    }.get(reason, "این فراخوانی ابزار برای اجرا پذیرفته نشد.")
                    result = rejection(tool, None, reason, message)
                    conn.execute("INSERT INTO agent_unadmitted VALUES(?,?,?,?)",
                                 (identity, batch["id"], call_id, db.dump(result)))
                    adaptive_execution.record_unadmitted(conn, job, batch["id"], call_id, tool, raw_args, reason)
                    respond(conn, call_id, result)
                    continue
                invocation_id = db.new_id()
                reason = review_error.code if review_error is not None else None
                if clarification is not None and tool in COMPUTE:
                    reason = "CLARIFICATION_REQUIRED"
                reserve = 0.0
                executable_verification = False
                compute_args = {}
                profile_binding, profile_reuse = None, None
                if tool == ela.TOOL and reason is None:
                    try:
                        profile_args = ProfileProblem.model_validate(
                            strict_json_loads(raw_args, limit=2 * 1024 * 1024),
                        ).model_dump(mode="json")
                        profile_binding, profile_reuse = ela.prepare_sampling(
                            conn, job, profile_args, self.executor.artifact_path,
                        )
                        if profile_reuse is None:
                            from p_mc_optimizer.catalog.store import CatalogStore
                            catalog_inventory.frozen(conn, identity, CatalogStore(self.repo.path))
                    except ValidationError as exc:
                        review_error = argument_error(tool, exc)
                        reason = review_error.code
                    except ValueError as exc:
                        review_error = exc
                        reason = getattr(exc, "code", "INVALID_TOOL_ARGUMENTS")
                if tool in COMPUTE and profile_reuse is None and reason is None:
                    try:
                        compute_args = strict_json_loads(raw_args, limit=2 * 1024 * 1024)
                        requested = compute_args.get("time_limit_seconds", 30)
                        if type(requested) not in (int, float) or requested <= 0:
                            requested = 30
                        if tool == "verify_solution" and type(compute_args.get("problem_ref")) is str:
                            problem = db.get_ref(conn, identity, compute_args["problem_ref"], {"problem"})
                            executable_verification = is_executable(problem)
                    except (ValueError, AttributeError):
                        requested = 30
                    reserve = min(available["compute_seconds"], requested)
                    exhausted = ("P7_BUDGET_EXHAUSTED" if tool == "run_solver" and
                                 job.get("execution_policy") == "adaptive_v1" and
                                 isinstance(compute_args, dict) and compute_args.get("adaptive_stage")
                                 else "BUDGET_EXHAUSTED")
                    if reserve <= 0:
                        reason = exhausted
                    if budget["objective_evaluations"] is not None:
                        if tool == "run_python" or executable_verification or usage["evaluation_coverage"] == "partial":
                            reason = "BUDGET_POLICY_INCOMPATIBLE"
                        elif allocation_fe <= 0:
                            reason = exhausted
                        elif tool == ela.TOOL and available["objective_evaluations"] < ela.MIN_FE_WITH_SOLVE:
                            review_error = db.RefError(
                                "PROFILE_EVALUATION_BUDGET_REQUIRED",
                                "برای تحلیل، یک حل و بررسی مستقل دست‌کم ۱۰۰۱ ارزیابی باقی‌مانده لازم است.",
                                {"minimum_remaining": ela.MIN_FE_WITH_SOLVE},
                            )
                            reason = review_error.code
                if reason is None and tool == "search_sources" and usage["search_invocations"] >= budget["search_invocations"]:
                    reason = "BUDGET_EXHAUSTED"
                if reason is None and tool == "run_python" and usage["python_invocations"] >= budget["python_invocations"]:
                    reason = "BUDGET_EXHAUSTED"
                reviewed_args = raw_args
                catalog_configuration = None
                profile_association = None
                if (tool == "run_solver" and reason is None and isinstance(compute_args, dict)
                        and (approval and approval.get("catalog_configuration") is not None
                             or is_catalog_solver(compute_args.get("solver_id"))
                             or compute_args.get("config_id") is not None or compute_args.get("profile_ref") is not None)):
                    try:
                        solver_args = RunSolver.model_validate(compute_args).model_dump(mode="json")
                        catalog_configuration = bind_catalog_configuration(
                            solver_args, self.repo.data_dir, connection=conn, job_id=identity,
                            approved=approval.get("catalog_configuration") if approval else None,
                        )
                        profile_association = ela.bind_recommendation(
                            conn, job, solver_args, catalog_configuration, self.executor.artifact_path,
                        )
                    except ValidationError as exc:
                        review_error = argument_error(tool, exc)
                        reason = review_error.code
                    except ValueError as exc:
                        review_error = exc
                        reason = getattr(exc, "code", "INVALID_TOOL_ARGUMENTS")
                if reason is None and job.get("review_formulation") and tool in REVIEW_TOOLS:
                    try:
                        reviewed_args = prepare_review(conn, job, tool, call_id, batch["id"],
                                                       raw_args, self.executor.artifact_path,
                                                       catalog_configuration=catalog_configuration, approval=approval)
                    except ValueError as exc:
                        review_error = exc
                        reason = getattr(exc, "code", "INVALID_TOOL_ARGUMENTS")
                    else:
                        if reviewed_args is None:
                            return "stop"
                if tool == "run_python" and not runtime.get("available") and reason is None:
                    frozen = job.get("runtime_environment")
                    reason = ("RUNTIME_ENVIRONMENT_CHANGED" if frozen and frozen["runtime"]["available"]
                              else "COMPUTE_RUNTIME_UNAVAILABLE")
                ordinal = None
                if tool in {"run_solver", "run_python"} and reason is None:
                    ordinal = job["ordinal"]
                    job["ordinal"] += 1
                arguments = {"raw": raw_args, "runtime_binding": binding}
                if pair:
                    arguments["comparison_pair"] = pair
                if catalog_configuration is not None:
                    arguments["catalog_configuration"] = catalog_configuration
                if profile_association is not None:
                    arguments["profile_association"] = profile_association
                if tool == ela.TOOL and reason is None and profile_reuse is None:
                    job["profile_sampling"] = {**profile_binding, "invocation_id": invocation_id}
                if tool == "run_python":
                    arguments["python_backend"] = backend
                if executable_verification:
                    arguments["executable_verification"] = True
                accepted_review = approval
                if accepted_review is None and job.get("review_formulation") and tool in REVIEW_TOOLS and reason is None:
                    accepted_review = job["review"]["approved"]
                if accepted_review is not None:
                    arguments["formulation_review"] = {key: accepted_review[key] for key in
                                                       ("review_id", "problem_ref", "problem_sha256")}
                conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                             (invocation_id, identity, batch["id"], call_id, tool, db.dump(arguments),
                              "reserved", 0 if reason else reserve, ordinal, None, utc_now()))
                db.update_job(conn, job)
                if reason:
                    details = {"reason_code": runtime.get("reason_code")} if reason == "COMPUTE_RUNTIME_UNAVAILABLE" else {}
                    if review_error is not None:
                        details = getattr(review_error, "details", {})
                        if approval is not None:
                            details = {**details, "review_id": approval["review_id"]}
                    message = getattr(review_error, "message_fa", None)
                    if message is None and getattr(review_error, "code", None) is not None:
                        message = str(review_error)
                    result = self.sanitize(rejection(
                        tool, invocation_id, reason,
                        message or "اجرای ابزار به‌دلیل بودجه یا وضعیت محیط در دسترس نیست.", details,
                    ))
                    conn.execute("UPDATE agent_invocations SET status='rejected',result=? WHERE id=?",
                                 (db.dump(result), invocation_id))
                    if tool in {"run_solver", "run_python", "register_problem"}:
                        recorded_args = compute_args if isinstance(compute_args, dict) else {}
                        record = None
                        ref = recorded_args.get("problem_ref")
                        ref = ref or job.get("active_problem_ref")
                        if ref:
                            try:
                                record = db.get_ref(conn, identity, ref, {"problem"})
                            except db.RefError:
                                pass
                        from .routing import classify_problem
                        classification = classify_problem(record, requirement=(record or {}).get("routing_requirement", "auto"))
                        remaining = {**available, "compute_seconds": reserve}
                        selector_observation.record_decision(conn, job, self.repo.data_dir, self.executor.artifact_path, record,
                                                        classification=classification,
                                                        decision="rejected", proposed={"solver_id": recorded_args.get("solver_id") or tool,
                                                        "config_id": recorded_args.get("config_id")}, invocation_id=invocation_id,
                                                        remaining=remaining, reason_codes=[reason])
                        selector_observation.record_outcome(conn, identity, invocation_id, result)
                    adaptive_execution.settle(conn, job, invocation_id)
                    clarification = clarification or routing_clarification(result)
                    respond(conn, call_id, result)
                    db.event(conn, identity, "tool_finished", tool=tool, invocation_id=invocation_id, status="rejected")
                    continue
                if profile_reuse is not None:
                    result = self.sanitize(ToolResult(
                        invocation_id=invocation_id, tool=tool, status="succeeded", data=profile_reuse,
                        artifact_refs=[profile_reuse["history_artifact_ref"]],
                        usage=ToolUsage(objective_evaluations=0),
                    ).model_dump(mode="json"))
                    conn.execute("UPDATE agent_invocations SET status='succeeded',result=? WHERE id=?",
                                 (db.dump(result), invocation_id))
                    respond(conn, call_id, result)
                    db.event(conn, identity, "tool_finished", tool=tool, invocation_id=invocation_id, status="succeeded")
                    continue
                db.event(conn, identity, "tool_started", tool=tool, invocation_id=invocation_id)
            if reason is None:
                limit = reserve if tool in COMPUTE else min(active, 15 if tool == "read_data" else 30)
                if protected and tool not in COMPUTE:
                    limit = min(limit, max(0.0, active - protected["active_seconds"]))
                call = {"tool": tool, "id": invocation_id, "message_id": batch["id"], "arguments": reviewed_args,
                        "timeout": limit, "ordinal": ordinal, "runtime_binding": binding,
                        "catalog_configuration": catalog_configuration}
                if pair:
                    call["comparison_pair"] = pair
                if profile_association is not None:
                    call["profile_association"] = profile_association
                if allocation_fe is not None:
                    call["fe_remaining"] = allocation_fe
                parsed = None
                try:
                    if self.campaign_tool_guard:
                        parsed = strict_json_loads(raw_args, limit=2 * 1024 * 1024)
                        self.campaign_tool_guard(job, tool, parsed, usage)
                except (ValueError, ApiError) as exc:
                    error = campaign_tool_error(tool, parsed, exc)
                    result = rejection(tool, invocation_id, error.code, error.message_fa, error.details)
                else:
                    result = self.executor.run(job, call,
                                               lambda: self.stop.is_set() or self.get(identity)["cancel_requested"],
                                               lambda: self.reserve_fetch(identity))
            result = self.sanitize(result)
            clarification = clarification or routing_clarification(result)
            with self.repo.transaction() as conn:
                job = db.get_job(conn, identity)
                job["active_seconds"] += result["usage"]["elapsed_seconds"]
                if tool == ela.TOOL and result["status"] == "rejected":
                    ticket = job.get("profile_sampling") or {}
                    if ticket.get("invocation_id") == invocation_id and not ticket["known_started"]:
                        job.pop("profile_sampling")
                conn.execute("""UPDATE agent_invocations SET status=?,result=?,
                             reserved=CASE WHEN ?='outcome_unknown' THEN reserved ELSE 0 END
                             WHERE id=? AND status='reserved'""",
                             (result["status"], db.dump(result), result["status"], invocation_id))
                selector_observation.record_outcome(conn, identity, invocation_id, result)
                adaptive_execution.settle(conn, job, invocation_id)
                respond(conn, call_id, result)
                db.update_job(conn, job)
                db.event(conn, identity, "tool_finished", tool=tool, invocation_id=invocation_id, status=result["status"])
        with self.repo.transaction() as conn:
            job = db.get_job(conn, identity)
            if not paired:
                job["pending_batch"] = None
            if self.usage(conn, job)["unknown_compute_calls"]:
                # Keep a paired request pending until reconciliation, then publish one reply.
                self.finish(conn, job, "interrupted", "tool_outcome_unknown")
                return "stop"
            if paired:
                result = paired_comparison.result(conn, job, batch["id"], paired)
                self.tool_message(conn, identity, paired[0]["id"], self.sanitize(result))
                job.pop("pending_comparison_sha256", None)
                job["pending_batch"] = None
            if self.stop_if_needed(conn, job):
                return "stop"
            if clarification is not None:
                db.message(conn, identity, db.new_id(), {"role": "assistant", "content": db.dump(clarification)})
                job.update(status="waiting_user", question=clarification, last_contract_error=None, contract_repeats=0)
                db.event(conn, identity, "waiting_user", reason="routing_clarification")
                db.update_job(conn, job)
                return "stop"
            db.update_job(conn, job)
        return "model"

    @staticmethod
    def has_batch_reply(conn, job, message_id, call_id):
        records = db.messages(conn, job)
        start = next(i for i, row in enumerate(records) if row["id"] == message_id)
        for row in records[start + 1:]:
            if row["role"] != "tool":
                break
            if row.get("tool_call_id") == call_id:
                return True
        return False

    def tool_message(self, conn, job_id, call_id, result):
        content = db.dump(result)
        if len(content) > TOOL_MESSAGE_CHARACTER_LIMIT and result["tool"] != "read_source":
            reference = self.executor.save_artifact(conn, job_id, content.encode(),
                                                     "tool-result.json", "application/json")
            data = result.get("data") or {}
            primary = {k: data[k] for k in ("run_ref", "problem_ref", "verification_ref", "candidate_refs",
                                           "verification_status", "validation_status", "verification_level", "preferred_index",
                                           "objective_values", "artifact_ref", "revision",
                                           "problem_sha256", "representation", "review_required",
                                           "supported_execution_tools", "reviewed_method_card", "solver_id",
                                           "config_id", "catalog_hash")
                       if k in data}
            file_info = {key: data[key] for key in ("artifact_alias", "filename", "snapshot_sha256") if key in data}
            if file_info and "artifact_ref" in data:
                file_info["source_artifact_ref"] = data["artifact_ref"]
            if result["tool"] == "verify_solution" and data.get("candidates"):
                candidates = data["candidates"]
                indexes = list(range(min(8, len(candidates))))
                preferred = data.get("preferred_index")
                if type(preferred) is int and 0 <= preferred < len(candidates) and preferred not in indexes:
                    indexes[-1] = preferred
                primary["candidate_checks"] = [
                    {key: candidates[i][key] for key in ("candidate_ref", "validation_status", "verification_level",
                                                        "feasible", "objective_values") if key in candidates[i]}
                    | {"error_codes": [row.get("code") for row in candidates[i].get("errors", [])[:4]]}
                    for i in indexes
                ]
            if "passages" in data:
                primary["passages"] = [{k: x[k] for k in ("source_ref", "title", "url", "text") if k in x}
                                       for x in data["passages"][:4]]
                for excerpt in primary["passages"]:
                    if "text" in excerpt:
                        excerpt["text"] = excerpt["text"][:500]
            if result["tool"] == "list_capabilities" and "items" in data:
                primary = {**data, "items": [compact_capability_card(item) for item in data["items"]]}
            shortened = dict(result, data={**primary, **file_info, "artifact_ref": reference, "truncated": True,
                                           "full_size_bytes": len(content.encode())})
            content = db.dump(shortened)
            if len(content) > TOOL_MESSAGE_CHARACTER_LIMIT:
                abbreviated = {"schema_version": result["schema_version"], "tool": result["tool"],
                               "status": result["status"], "invocation_id": result["invocation_id"],
                               "data": {**file_info, "artifact_ref": reference, "truncated": True,
                                        "full_size_bytes": len(db.dump(result).encode())}}
                error = result.get("error")
                if error:
                    details = error.get("details") or {}
                    abbreviated["error"] = {
                        **error, "details": {key: details[key] for key in ("field_path", "expected", "actual_type",
                                                                         "repair_hint", "diagnostic")
                                             if key in details and len(db.dump(details[key])) <= 4000},
                    }
                content = db.dump(abbreviated)
        db.message(conn, job_id, db.new_id(), {"role": "tool", "tool_call_id": call_id, "content": content})

    def reserve_fetch(self, identity):
        with self.repo.transaction() as conn:
            job = db.get_job(conn, identity)
            if job["cancel_requested"] or job["fresh_documents"] >= job["budget"]["fresh_documents"]:
                return False
            job["fresh_documents"] += 1
            db.update_job(conn, job)
            return True

    def public_job(self, identity):
        from .workspace_read import workspace_snapshot

        with self.repo.connect() as conn:
            conn.execute("BEGIN")
            job = db.get_job(conn, identity)
            facts = (job.get("report") or {}).get("facts", {})
            workspace = facts.get("workspace")
            active = job.get("active_problem_ref")
            if not workspace or (active and (active != facts.get("problem_ref")
                                             or active != workspace.get("active_problem_ref"))):
                workspace = workspace_snapshot(conn, job, active_problem_ref=(active or facts.get("problem_ref"))
                                               if facts else None)
            visible = []
            for item in db.messages(conn, identity):
                if item["role"] == "tool" or "tool_calls" in item:
                    continue
                if item["role"] == "user" and item["content"].startswith("بازخورد قرارداد برنامه:"):
                    continue
                visible.append(item)
            return {k: job[k] for k in ("job_id", "execution_engine", "status", "termination_reason",
                    "question", "cancel_requested", "created_at", "budget")} | {
                "messages": visible, "usage": self.usage(conn, job),
                **({"configuration_policy": job["configuration_policy"]} if "configuration_policy" in job else {}),
                **({"adaptive_evaluation_limit": job["adaptive_evaluation_limit"]} if "adaptive_evaluation_limit" in job else {}),
                **({"execution_policy": job["execution_policy"],
                    "fixed_method_requested": job.get("fixed_method_requested", False)} if "execution_policy" in job else {}),
                "python_backend": job.get("python_backend", "docker"),
                "model_execution_mode": job.get("model_execution_mode", "unknown_legacy"),
                "workspace": workspace, "review_formulation": workspace["review_formulation"],
                "review": workspace["review"],
                "refs": [{"ref": x["ref"], "kind": x["kind"], "title": x.get("title", x.get("name"))}
                         for x in db.refs(conn, identity) if x["kind"] not in {"source_document", "catalog_inventory"}]
            }

    def test_connection(self):
        binding = self.gateway.agent_profile()
        identity = db.new_id()
        probe = {"type": "function", "function": {"name": "local_noop", "description": "No-effect capability probe",
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False}}}

        def before_send(request):
            with self.repo.transaction() as conn:
                conn.execute("INSERT INTO agent_model_calls VALUES(?,?,?,?,?,?,?,?)",
                             (identity, None, "agent_connection_test", "reserved", db.dump(request), None,
                              db.dump({"profile": binding, "execution_mode": self.gateway.agent_execution_mode,
                                       "dispatch_started": False, "response_received": False}), utc_now()))

        def record(**changes):
            with self.repo.transaction() as conn:
                update_provenance(conn, identity, **changes)

        outcome = self.gateway.agent_chat(binding, [{"role": "user", "content":
            "Call local_noop with an empty JSON object. Use native tool calling."}], [probe], 256, 30, before_send,
            on_dispatch=lambda: record(dispatch_started=True), on_response=lambda: record(response_received=True))
        outcome.pop("dispatch_deadline", None)
        passed = False
        try:
            calls = assistant_message(outcome["raw"]).get("tool_calls", [])
            passed = len(calls) == 1 and calls[0]["function"]["name"] == "local_noop" and (
                strict_json_loads(calls[0]["function"]["arguments"], limit=1024) == {})
        except ValueError:
            pass
        code = None if passed else (outcome.get("error") or {}).get("error_code", "TOOL_CALLING_UNSUPPORTED")
        metadata = dict(outcome["metadata"], profile=binding, code=code)
        with self.repo.transaction() as conn:
            conn.execute("UPDATE agent_model_calls SET status=?,response=?,metadata=? WHERE id=?",
                         ("passed" if passed else "failed", db.dump(outcome), db.dump(metadata), identity))
        return {"status": "passed" if passed else "failed", "code": code, "usage": outcome["metadata"]["usage"],
                "call_id": identity}
