"""One job-owned ELA sampling reservation for the optional Agent tool."""
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from p_mc_optimizer.catalog.models import CatalogSnapshot
from p_mc_optimizer.catalog.store import CatalogStore
from p_mc_optimizer.domain.models import (
    PREFLIGHT_EVALUATIONS, PROFILE_EVALUATIONS, DomainError, ExecutionRequest,
)
from p_mc_optimizer.execution.supervisor import run_execution
from p_mc_optimizer.problems.registry import freeze_problem
from p_mc_optimizer.profiling.landscape import SCHEMA_VERSION as EXTRACTOR_VERSION
from p_mc_optimizer.selection.policies import derive_seed

from . import catalog_inventory, storage as db
from .formulations import require_active_problem, require_expression_solver
from .problems import AgentProblem
from .problems.mealpy_solver import compatible_problem_input
from .problems.ownership import NumericOwnership

TOOL = "profile_problem"
POLICY = "ela_de_v1"
PROFILE_FE = PREFLIGHT_EVALUATIONS + PROFILE_EVALUATIONS
MIN_FE_WITH_SOLVE = PROFILE_FE + 500 + 1
DE = "mealpy:evolutionary_based.DE:OriginalDE"


def _active_problem(conn, job, problem_ref):
    record = db.get_ref(conn, job["job_id"], problem_ref, {"problem"})
    if not job.get("active_problem_ref"):
        raise db.RefError(
            "ACTIVE_PROBLEM_REQUIRED", "برای تحلیل ابتدا صورت‌بندی فعال این کار را ثبت کن.",
            {"field_path": "problem_ref",
             "repair_hint": "از register_problem استفاده کن و problem_ref برگشتی را به profile_problem بده."},
        )
    require_active_problem(job, record)
    require_expression_solver(record)
    if db.digest(record["problem"]) != record["sha256"]:
        raise db.RefError("PROBLEM_SNAPSHOT_CHANGED", "صورت‌بندی ذخیره‌شده با هش همان نسخه سازگار نیست.")
    revision = freeze_problem(compatible_problem_input(AgentProblem.model_validate(record["problem"])),
                              problem_id=problem_ref, revision_no=record["revision"])
    return record, revision


def _same_revision(profile, record):
    return (profile["problem_ref"], profile["problem_revision"], profile["problem_sha256"]) == (
        record["ref"], record["revision"], record["sha256"],
    )


def current_record(conn, job, problem_ref=None):
    if job.get("configuration_policy") != POLICY:
        return None
    active_ref = job.get("active_problem_ref")
    if not active_ref or problem_ref not in (None, active_ref):
        return None
    problem = db.get_ref(conn, job["job_id"], active_ref, {"problem"})
    for record in db.refs(conn, job["job_id"], "configuration_profile"):
        payload = {key: value for key, value in record.items() if key not in {"ref", "kind", "sha256"}}
        if db.digest(payload) != record["sha256"]:
            raise db.RefError("PROFILE_EVIDENCE_INVALID", "شواهد پروفایل ثبت‌شده تغییر کرده‌اند.")
        if _same_revision(record["brief"], problem):
            return record
    return None


def current_summary(conn, job, problem_ref=None):
    record = current_record(conn, job, problem_ref)
    return record["brief"] if record else None


def prepare_sampling(conn, job, args, verify_file):
    if job.get("configuration_policy") != POLICY:
        raise db.RefError("CONFIGURATION_POLICY_DISABLED", "تحلیل اختیاری برای این کار فعال نیست.")
    if "adaptive_evaluation_limit" in job and job["budget"]["objective_evaluations"] is None:
        raise db.RefError("UNSUPPORTED_PROBLEM_CAPABILITY", "تحلیل خودکار فقط برای مدل غیرخطی سازگار و ثبت‌شده در دسترس است.")
    record, revision = _active_problem(conn, job, args["problem_ref"])
    existing = current_record(conn, job, record["ref"])
    if existing is not None:
        ticket = job.get("profile_sampling") or {}
        _verify_saved(conn, job, revision, existing, ticket, verify_file)
        return {}, {**existing["brief"], "reused": True, "new_objective_evaluations": 0}
    if job.get("profile_sampling") is not None:
        raise db.RefError("PROFILE_SAMPLING_ALREADY_USED",
                          "سهم نمونه‌گیری این کار مصرف یا رزرو شده است. حل مستقیم یا کار تازه را انتخاب کن.")
    return {"problem_ref": record["ref"], "problem_revision": record["revision"],
            "problem_sha256": record["sha256"], "problem_math_hash": revision.problem_math_hash,
            "sampling_seed": derive_seed(job["base_seed"], revision.problem_math_hash, "profile"),
            "extractor_version": EXTRACTOR_VERSION,
            "known_started": 0}, None


def _verify_saved(conn, job, revision, saved, ticket, verify_file):
    profile, brief = saved["configuration_profile"], saved["brief"]
    source = profile["source"]
    artifact = db.get_ref(conn, job["job_id"], brief["history_artifact_ref"], {"artifact"})
    seed = derive_seed(job["base_seed"], revision.problem_math_hash, "profile")
    if (ticket.get("profile_ref") != saved["ref"] or ticket.get("problem_math_hash") != revision.problem_math_hash
            or ticket.get("sampling_seed") != seed or ticket.get("extractor_version") != EXTRACTOR_VERSION
            or profile["landscape_features"]["schema_version"] != EXTRACTOR_VERSION
            or (source["job_id"], source["sampling_seed"], source["history_artifact_id"], source["history_sha256"])
            != (job["job_id"], seed, artifact["ref"], artifact["sha256"])
            or (source["problem_ref"], source["problem_revision"], source["problem_sha256"])
            != (ticket["problem_ref"], ticket["problem_revision"], ticket["problem_sha256"])):
        raise db.RefError("PROFILE_EVIDENCE_INVALID", "هویت پروفایل و رزرو صورت‌بندی تطبیق ندارد.")
    verify_file(artifact)


def bind_recommendation(conn, job, args, binding, verify_file):
    profile_ref = args.get("profile_ref")
    if profile_ref is None:
        return None
    if job.get("configuration_policy") != POLICY:
        raise db.RefError("CONFIGURATION_POLICY_DISABLED", "ارجاع پروفایل برای سیاست خاموش مجاز نیست.")
    active = current_record(conn, job, args.get("problem_ref"))
    if not args.get("problem_ref") or active is None or active["ref"] != profile_ref:
        raise db.RefError("PROFILE_REFERENCE_MISMATCH", "ارجاع پروفایل به نسخهٔ فعال این کار تعلق ندارد.",
                          {"field_path": "profile_ref"})
    recorded_problem, revision = _active_problem(conn, job, args["problem_ref"])
    _verify_saved(conn, job, revision, active, job.get("profile_sampling") or {}, verify_file)
    brief = active["brief"]
    if (binding is None or args.get("config_id") is None
            or (args["solver_id"], args["config_id"]) != (brief["implementation_id"], brief["effective_config_id"])):
        raise db.RefError("PROFILE_RECOMMENDATION_MISMATCH",
                          "برای استناد به توصیه، روش و شناسهٔ کامل همان پیکربندی مجاز را صریحاً وارد کن.",
                          {"field_path": "config_id", "solver_id": brief["implementation_id"],
                           "config_id": brief["effective_config_id"]})
    snapshot = CatalogSnapshot.model_validate_json(db.dump(active["catalog"]))
    card = snapshot.get(binding["implementation_id"], binding["config_id"])
    if binding["card"] != card.model_dump(mode="json"):
        raise db.RefError("PROFILE_QUALIFICATION_CHANGED", "مجوز پیکربندیِ توصیه‌شده نسبت به پروفایل تغییر کرده است.")
    from p_mc_optimizer.profiling.configuration import (
        ConfigurationDecision, ConfigurationProfile, validate_configuration_binding,
    )

    profile = ConfigurationProfile.model_validate_json(db.dump(active["configuration_profile"]))
    decision = ConfigurationDecision.model_validate_json(db.dump(active["configuration_decision"]))
    validate_configuration_binding(profile, decision, snapshot, active["defaults"], route="agent",
                                   available_fe=active["available_fe"])
    return {"profile_ref": profile_ref, "problem_ref": recorded_problem["ref"],
            "problem_revision": recorded_problem["revision"], "decision_sha256": decision.sha256}


def recovered_profile(conn, job, invocation_id, verify_file):
    """Recover a completed publication without resampling or counting it twice."""
    ticket = job.get("profile_sampling") or {}
    if ticket.get("invocation_id") != invocation_id or ticket.get("profile_ref") is None:
        return None
    try:
        saved = current_record(conn, job)
        if saved is None:
            return None
        _, revision = _active_problem(conn, job, ticket["problem_ref"])
        _verify_saved(conn, job, revision, saved, ticket, verify_file)
    except (OSError, ValueError):
        return None
    return saved["brief"], ticket["elapsed_seconds"]


def _result(status, started, count, *, data=None, artifacts=None, code=None, message=None):
    error = {"code": code, "message_fa": message, "details": {}, "retryable": False} if code else None
    return status, data, error, {
        "objective_evaluations": count, "compute_seconds": monotonic() - started,
        "evaluation_accounting": "partial" if status == "outcome_unknown" else "metered" if count else "not_applicable",
    }, artifacts or []


def _count(repo, job_id):
    with repo.connect() as conn:
        return db.get_job(conn, job_id)["profile_sampling"]["known_started"]


def _record_start(repo, job_id, invocation_id, phase, sequence):
    offset = 0 if phase == "preflight" else PREFLIGHT_EVALUATIONS
    with repo.transaction() as conn:
        job = db.get_job(conn, job_id)
        ticket = job["profile_sampling"]
        if job["cancel_requested"]:
            return False
        if ticket["invocation_id"] != invocation_id or ticket["known_started"] + 1 != offset + sequence:
            raise db.RefError("PROFILE_RESERVATION_CHANGED", "رزرو ارزیابی با تحلیل جاری تطبیق ندارد.")
        ticket["known_started"] += 1
        db.update_job(conn, job)
    return True


def execute(executor, job, call, args, cancelled):
    started = monotonic()
    deadline = started + call["timeout"]
    repo, job_id = executor.repo, job["job_id"]
    ownership = None
    stage_evidence = []
    try:
        with repo.connect() as conn:
            current = db.get_job(conn, job_id)
            _, revision = _active_problem(conn, current, args["problem_ref"])
            ticket = current["profile_sampling"]
            if (ticket["invocation_id"] != call["id"] or ticket["problem_ref"] != args["problem_ref"]
                    or ticket["problem_math_hash"] != revision.problem_math_hash or ticket["known_started"]):
                raise db.RefError("PROFILE_RESERVATION_CHANGED", "رزرو تحلیل با فراخوانی جاری تطبیق ندارد.")
        ownership = NumericOwnership(repo.data_dir, call["id"])
        with TemporaryDirectory(prefix="solverscout-agent-profile-") as directory:
            for phase, quota in (("preflight", PREFLIGHT_EVALUATIONS), ("profile", PROFILE_EVALUATIONS)):
                remaining = deadline - monotonic()
                if cancelled() or remaining <= 0:
                    return _stopped(cancelled, started, _count(repo, job_id))
                request = ExecutionRequest(
                    job_id=job_id, execution_id=db.new_id(), phase=phase, revision=revision,
                    seed=derive_seed(job["base_seed"], revision.problem_math_hash, phase),
                    evaluation_quota=quota, deadline_seconds=remaining,
                )
                history_path = Path(directory) / f"{phase}.jsonl"

                def on_event(event):
                    if event["kind"] == "started":
                        return _record_start(repo, job_id, call["id"], phase, event["sequence"])

                result = run_execution(request, history_path=history_path, cancelled=cancelled, on_event=on_event,
                                       on_identity=lambda data: ownership.child_started(data["identity"]["pid"]))
                evidence = _preserve_stage(executor, job_id, request, result, history_path)
                stage_evidence.append(evidence)
                if result.execution_status != "completed":
                    status = {"unknown_outcome": "outcome_unknown"}.get(result.execution_status, result.execution_status)
                    return _result(status, started, _count(repo, job_id),
                                   data={"stages": stage_evidence}, artifacts=_stage_artifacts(stage_evidence),
                                   code=result.error.error_code if result.error else "PROFILE_STAGE_STOPPED",
                                   message=result.error.message_fa if result.error else "نمونه‌گیری کامل نشد.")
                if not result.history_complete or not result.history_sha256 or result.started_evaluations != quota:
                    return _result("failed", started, _count(repo, job_id), code="PROFILE_HISTORY_INVALID",
                                   message="شواهد مرحلهٔ نمونه‌گیری کامل نیست.")

            return _complete(executor, job, call, ticket, revision, stage_evidence, history_path, started, deadline, cancelled)
    except FileExistsError:
        return _result("outcome_unknown", started, _count(repo, job_id), code="PROFILE_INVOCATION_EXISTS",
                       message="این فراخوانی از پیش صاحب پردازه شده است.")
    except (OSError, ValueError) as error:
        message = str(error) if isinstance(error, DomainError) else "استخراج پروفایل معتبر کامل نشد."
        return _result("failed", started, _count(repo, job_id), code=getattr(error, "code", "PROFILE_FAILED"),
                       message=getattr(error, "message_fa", message))
    except Exception:
        return _result("outcome_unknown", started, _count(repo, job_id), code="PROFILE_OUTCOME_UNKNOWN",
                       message="نتیجهٔ محاسبه قابل تطبیق نیست و ارزیابی‌های ثبت‌شده محفوظ‌اند.")
    finally:
        if ownership is not None:
            ownership.dispatch_ended()


def _stopped(cancelled, started, count):
    if cancelled():
        return _result("cancelled", started, count, code="USER_CANCELLED", message="تحلیل لغو شد.")
    return _result("timed_out", started, count, code="COMPUTE_TIMEOUT", message="مهلت تحلیل پایان یافت.")


def _stage_artifacts(stages):
    return [stage["history_artifact_ref"] for stage in stages if stage["history_artifact_ref"]]


def _preserve_stage(executor, job_id, request, result, path):
    existing = path if path.is_file() else path.with_suffix(".jsonl.part")
    history_id = None
    if existing.is_file():
        with executor.repo.transaction() as conn:
            history_id = executor.save_artifact(
                conn, job_id, existing.read_bytes(), f"{request.phase}-samples.jsonl",
                "application/x-ndjson", title="نمونه‌های تحلیل مسئله",
            )
    return {"phase": request.phase, "execution_id": request.execution_id, "seed": request.seed,
            "history_sha256": result.history_sha256, "history_artifact_ref": history_id,
            "history_complete": result.history_complete, "known_started": result.started_evaluations}


def _complete(executor, job, call, ticket, revision, stages, history_path, started, deadline, cancelled):
    from p_mc_optimizer.profiling.configuration import (
        ProfileSource, build_configuration_profile, propose_configurations,
    )

    job_id = job["job_id"]
    if cancelled() or monotonic() >= deadline:
        return _stopped(cancelled, started, _count(executor.repo, job_id))
    repo = executor.repo
    with repo.connect() as conn:
        conn.execute("BEGIN")
        catalog, defaults = catalog_inventory.profile_catalog(conn, job_id, CatalogStore(repo.path))
    sample = stages[-1]
    history_id = sample["history_artifact_ref"]
    identity = db.new_id()
    source = ProfileSource(
        job_id=job_id, execution_id=sample["execution_id"], history_artifact_id=history_id,
        history_sha256=sample["history_sha256"], sampling_seed=sample["seed"], expected_count=PROFILE_EVALUATIONS,
        problem_ref=ticket["problem_ref"], problem_revision=ticket["problem_revision"],
        problem_sha256=ticket["problem_sha256"],
    )
    profile = build_configuration_profile(revision, history_path, source, profile_ref=identity)
    count = _count(repo, job_id)
    available = call.get("fe_remaining")
    available = available - count if available is not None else None
    decision = propose_configurations(profile, catalog, defaults, route="agent", available_fe=available)
    if cancelled() or monotonic() >= deadline:
        return _stopped(cancelled, started, count)
    profile_json, decision_json = profile.model_dump(mode="json"), decision.model_dump(mode="json")
    brief = _summary(identity, ticket, profile_json, decision_json, history_id, count)
    payload = {"configuration_profile": profile_json, "configuration_decision": decision_json,
               "brief": brief, "catalog": catalog.model_dump(mode="json"), "defaults": defaults,
               "available_fe": available, "sample_stages": stages}
    with repo.transaction() as conn:
        current = db.get_job(conn, job_id)
        if current["cancel_requested"]:
            return _result("cancelled", started, count, code="USER_CANCELLED", message="تحلیل لغو شد.")
        if monotonic() >= deadline:
            return _result("timed_out", started, count, code="COMPUTE_TIMEOUT", message="مهلت تحلیل پایان یافت.")
        db.add_ref(conn, job_id, "configuration_profile", payload, identity=identity)
        current["profile_sampling"].update(profile_ref=identity, elapsed_seconds=monotonic() - started)
        db.update_job(conn, current)
        db.event(conn, job_id, "configuration_profile_saved", profile_ref=identity, problem_ref=ticket["problem_ref"],
                 known_objective_evaluations=count)
    return _result("succeeded", started, count, data=brief, artifacts=_stage_artifacts(stages))


def _summary(identity, ticket, profile, decision, history_id, count):
    features = profile["landscape_features"]
    recommendation = next((item for item in decision["recommendations"] if item["implementation_id"] == DE), {})
    return {
        "profile_ref": identity, "problem_ref": ticket["problem_ref"], "problem_revision": ticket["problem_revision"],
        "problem_sha256": ticket["problem_sha256"], "sample_count": features["sample_count"],
        "status": "available" if features["valid"] else "unavailable",
        "limitations": sorted(set(features["feature_status"].values()) - {"available", "ok"}),
        "interaction_strength": features["interaction_strength"],
        "quadratic_model_r2": features["quadratic_model_r2"], "interpretation": profile["landscape_interpretation"],
        "implementation_id": DE, "proposed_config_id": recommendation.get("proposed_config_id"),
        "effective_config_id": recommendation.get("effective_config_id"),
        "reason": recommendation.get("reason", "DEFAULT_CONFIGURATION_UNAVAILABLE"),
        "history_artifact_ref": history_id, "history_sha256": profile["source"]["history_sha256"],
        "historical_objective_evaluations": count, "new_objective_evaluations": count, "reused": False,
    }
