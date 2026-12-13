"""Resolve job policy and references before invoking the agent tools."""
from hashlib import sha256
from pathlib import Path
from time import monotonic

from pydantic import ValidationError

from p_mc_optimizer.domain.models import strict_json_loads

from . import storage as db
from .capabilities import LIBRARIES, capability_card, environment_snapshot, public_runtime
from .compute import executable_runtime
from .compute.settings import load_compute_settings, runner_for
from .contracts import TOOLS, ToolResult, ToolUsage
from .formulations import register_problem, require_active_problem, require_expression_solver
from .problems import AgentProblem, Tolerances
from .problems.executable import is_executable, validate_solution

COMPUTE = {"run_solver", "run_python", "verify_solution"}
OUTPUT_SUFFIXES = {".json", ".csv", ".tsv", ".txt", ".md", ".png"}


def rejection(tool, identity, code, text, details=None, status="rejected"):
    return ToolResult(invocation_id=identity, tool=tool, status=status,
                      error={"code": code, "message_fa": text, "details": details or {}}).model_dump(mode="json")


def resolve_problem(conn, job, args, provenance, *, expected_ref=None):
    job_id = job["job_id"]
    if args.get("problem_ref"):
        return db.get_ref(conn, job_id, args["problem_ref"], {"problem"})
    inline = args.get("problem")
    if inline is None:
        return None
    default = Tolerances().model_dump(mode="json")
    if "tolerances" in inline and inline["tolerances"] != default:
        raise db.RefError("TOLERANCE_POLICY_MISMATCH", "تلرانس صورت‌بندی باید مطابق سیاست کار باشد.",
                          {"field_path": "problem.tolerances", "expected": default})
    inline = dict(inline, tolerances=default)
    if len(db.dump(inline).encode()) > 2 * 1024 * 1024:
        raise db.RefError("PROBLEM_TOO_LARGE", "صورت‌بندی بیش از دو MiB است.")
    model = AgentProblem.model_validate(inline).model_dump(mode="json")
    model["data_refs"] = [db.resolve_file(conn, job_id, token, f"problem.data_refs.{index}")["ref"]
                          for index, token in enumerate(model["data_refs"])]
    checksum = db.digest(model)
    existing = db.refs(conn, job_id, "problem")
    preferred_ref = expected_ref or job.get("active_problem_ref")
    same = next((row for row in existing if row["ref"] == preferred_ref and row["sha256"] == checksum), None)
    if same is None and preferred_ref is None:
        same = next((row for row in existing if row["sha256"] == checksum), None)
    if expected_ref is not None and (same is None or same["ref"] != expected_ref):
        raise db.RefError("PROBLEM_REVISION_MISMATCH", "Python صورت‌بندی دیگری پیشنهاد کرد.",
                          {"field_path": "proposed_problem", "expected": "null or the same problem revision",
                           "expected_problem_ref": expected_ref})
    if same is not None:
        db.event(conn, job_id, "problem_referenced", problem_ref=same["ref"], provenance=provenance)
        return same
    require_active_problem(job, None)
    payload = {"problem": model, "revision": len(existing) + 1, "provenance": provenance}
    identity = db.add_ref(conn, job_id, "problem", payload, content_digest=checksum)
    db.event(conn, job_id, "problem_saved", problem_ref=identity, revision=payload["revision"])
    return {"ref": identity, **payload}


class ToolExecutor:
    def __init__(self, repo, library, search_settings, sanitize):
        self.repo = repo
        self.library = library
        self.search_settings = search_settings
        self.sanitize = sanitize

    def capabilities(self, problem=None, *, backend=None, environment=None, include_catalog=True):
        from .problems import numeric

        backend = backend or load_compute_settings(self.repo.data_dir).backend
        environment = environment or environment_snapshot(backend, self.repo.data_dir)
        runtime = public_runtime(environment)
        executable = isinstance(problem, dict) and problem.get("schema_version") == "agent.executable_problem/1"
        items = numeric.capabilities(None if executable else problem, data_dir=self.repo.data_dir,
                                     include_catalog=include_catalog)
        if executable:
            items = [dict(item, available=False, reason_code="UNSUPPORTED_PROBLEM_REPRESENTATION") for item in items]
        for name, (version, available) in self.library_versions(runtime).items():
            items.append({"id": name, "kind": "python_library", "version": version, "available": available,
                          "reason_code": None if available else runtime.get("reason_code") or "DEPENDENCY_UNAVAILABLE",
                          "supports": {"runtime": "local_process" if backend == "local_process" else "linux_container"}})
        items.extend({"id": name, "kind": "tool", "version": "1",
                      "available": runtime["available"] if name == "run_python" else True,
                      "reason_code": runtime.get("reason_code") if name == "run_python" else None,
                      "supports": {"executable_problem": backend == "local_process" and
                                   bool(runtime["libraries"].get("jsonschema"))} if name == "run_python" else {}}
                     for name in TOOLS)
        return {"items": [capability_card(row) for row in items], "runtime": runtime, "problem_limits": {
            "variables": 2000, "constraints": 10000, "objectives": 8, "json_bytes": 2 * 1024 * 1024,
        }}

    @staticmethod
    def library_versions(runtime):
        versions = runtime.get("libraries") or {}
        return {name: (versions.get(name), bool(runtime.get("available") and versions.get(name))) for name in LIBRARIES}

    def run(self, job, invocation, cancelled, reserve_fetch):
        tool, identity = invocation["tool"], invocation["id"]
        start = monotonic()
        try:
            if tool not in TOOLS:
                raise db.RefError("UNKNOWN_TOOL", "نام ابزار در قرارداد عامل وجود ندارد.")
            raw = strict_json_loads(invocation["arguments"], limit=2 * 1024 * 1024 + (4096 if tool == "register_problem" else 0))
            if not isinstance(raw, dict):
                raise db.RefError("INVALID_TOOL_ARGUMENTS", "آرگومان ابزار باید JSON object باشد.")
            arguments = TOOLS[tool][0].model_validate(raw).model_dump(mode="json")
            if tool != "register_problem" and raw.get("problem") is not None:
                arguments["problem"] = raw["problem"]
            return self.dispatch(job, invocation, arguments, cancelled, reserve_fetch)
        except ValidationError as e:
            issues = e.errors(include_input=False, include_url=False)[:8]
            errors = [{"field": list(issue["loc"]), "type": issue["type"]} for issue in issues]
            # Numeric model errors already carry stable, sanitized codes and
            # details such as the exact unresolved parameter names.
            custom = next((error for error in issues if error["type"].isupper()), None)
            if custom is not None:
                result = rejection(tool, identity, custom["type"], custom["msg"],
                                   {"fields": errors, **custom.get("ctx", {})})
            else:
                result = rejection(tool, identity, "INVALID_TOOL_ARGUMENTS", "آرگومان ابزار معتبر نیست.", {"fields": errors})
        except ValueError as e:
            result = rejection(tool, identity, getattr(e, "code", "INVALID_TOOL_ARGUMENTS"),
                               getattr(e, "message_fa", "آرگومان یا دادهٔ ابزار معتبر نیست."),
                               getattr(e, "details", {}), getattr(e, "status", "rejected"))
        except Exception as e:
            code = getattr(e, "code", "TOOL_EXECUTION_ERROR")
            result = rejection(tool, identity, code, getattr(e, "message_fa", "اجرای ابزار با خطا متوقف شد."),
                               getattr(e, "details", {}), getattr(e, "status", "failed"))
        result["usage"]["elapsed_seconds"] = monotonic() - start
        return result

    def dispatch(self, job, invocation, args, cancelled, reserve_fetch):
        tool, identity = invocation["tool"], invocation["id"]
        job_id, limit = job["job_id"], invocation["timeout"]
        start = monotonic()
        status, error, usage, artifacts = "succeeded", None, {}, []
        if tool == "list_capabilities":
            problem = None
            if args["problem_ref"]:
                with self.repo.connect() as conn:
                    problem = db.get_ref(conn, job_id, args["problem_ref"], {"problem"})["problem"]
            data = self.capabilities(problem, backend=job.get("python_backend", "docker"),
                                     environment=job.get("runtime_environment"))
            items = sorted(data["items"], key=lambda row: (not row["available"], row["id"], row.get("config_id") or ""))
            if args["query"]:
                q = args["query"].casefold()
                items = [row for row in items if q in db.dump(row).casefold()]
            cursor = args["cursor"] or "0"
            index, _, fingerprint = cursor.partition(":")
            has_catalog = any(item.get("config_id") is not None for item in items)
            ordering = (db.digest([(row["id"], row.get("config_id"), row["available"], row.get("catalog_hash"))
                                   for row in items]) if has_catalog or fingerprint else "")
            if not index.isascii() or not index.isdecimal() or (fingerprint and fingerprint != ordering):
                raise db.RefError("INVALID_CURSOR", "مکان صفحه معتبر نیست.")
            offset = int(index)
            page = []
            # Keep enriched cards and their cursor in the native tool reply.
            # The generic large-result fallback cannot expose a capability page.
            remaining = 10_000
            for item in items[offset:offset + args["limit"]]:
                size = len(db.dump(item)) + 1
                if page and remaining < size:
                    break
                page.append(item)
                remaining -= size
            end = offset + len(page)
            next_cursor = f"{end}:{ordering}" if has_catalog else str(end)
            data.update(items=page, next_cursor=next_cursor if end < len(items) else None)
        elif tool == "read_source":
            from .source_read import read_source

            data = read_source(self, job, args, limit, cancelled)
        elif tool == "register_problem":
            with self.repo.transaction() as conn:
                current = db.get_job(conn, job_id)
                data = register_problem(conn, current, args["problem"], args["supersedes_ref"],
                                        {"assistant_message_id": invocation["message_id"], "invocation_id": identity,
                                         "origin": "model", "stage": "register_problem"}, self.artifact_path)
        elif tool == "read_data":
            from .data import read_data
            with self.repo.connect() as conn:
                artifact = db.resolve_file(conn, job_id, args["artifact_ref"], "artifact_ref")
            data = read_data(self.artifact_path(artifact), artifact["name"], args, limit, cancelled)
            metadata = db.file_metadata(artifact)
            data.update(artifact_alias=metadata.pop("alias"), **metadata)
        elif tool == "search_sources":
            from .sources import search_sources
            data = search_sources(self.library, self.search_settings, job["source_policy"], args, limit,
                                  cancelled, reserve_fetch, invocation_id=identity)
            status = data.pop("status")
            if status in {"rejected", "failed", "cancelled"}:
                issue = next(iter(data.get("issues", [])), {})
                error = {"code": issue.get("code", "SOURCE_SEARCH_FAILED"),
                         "message_fa": issue.get("message_fa", "جست‌وجوی منابع نتیجه نداد.")}
            with self.repo.transaction() as conn:
                for passage in data.get("passages", []):
                    payload = self.sanitize(dict(passage, invocation_id=identity))
                    passage["source_ref"] = db.add_ref(conn, job_id, "source", payload)
        else:
            frozen = job.get("runtime_environment")
            if tool in COMPUTE and frozen:
                observed = environment_snapshot(job["python_backend"], self.repo.data_dir)
                if observed["fingerprint"] != frozen["fingerprint"]:
                    raise db.RefError("RUNTIME_ENVIRONMENT_CHANGED", "محیط محاسبات از آغاز کار تغییر کرده است.",
                                      {"expected_fingerprint": frozen["fingerprint"],
                                       "actual_fingerprint": observed["fingerprint"]})
            status, data, error, usage, artifacts = self.compute(job, invocation, args, cancelled)
        usage = {"elapsed_seconds": monotonic() - start, **usage}
        return ToolResult(invocation_id=identity, tool=tool, status=status, data=data, error=error,
                          usage=ToolUsage.model_validate(usage), artifact_refs=artifacts).model_dump(mode="json")

    def artifact_path(self, artifact):
        path = db.file_path(self.repo, artifact["storage_name"])
        if path.stat().st_size != artifact["size"] or sha256(path.read_bytes()).hexdigest() != artifact["sha256"]:
            raise db.RefError("ARTIFACT_SNAPSHOT_CHANGED", "محتوای فایل با snapshot ثبت‌شده یکسان نیست.")
        return path

    def save_artifact(self, conn, job, body, name, media_type, title=None):
        storage, checksum = db.save_bytes(self.repo, body, Path(name).suffix.lower())
        return db.add_ref(conn, job, "artifact", {"storage_name": storage, "name": name, "size": len(body),
                          "media_type": media_type, "title": title}, content_digest=checksum)

    def compute(self, job, call, args, cancelled):
        from .problems import numeric

        started = monotonic()
        tool, job_id = call["tool"], job["job_id"]
        provenance = {"assistant_message_id": call["message_id"], "invocation_id": call["id"],
                      "origin": "model"}
        with self.repo.transaction() as conn:
            problem = resolve_problem(conn, job, args, provenance)
            model = problem["problem"] if problem else None
            executable = is_executable(problem)
            if tool == "run_solver":
                require_expression_solver(problem)
            if tool == "run_python" and args["purpose"] == "solve" and not args["problem_ref"]:
                active_ref = job.get("active_problem_ref")
                if active_ref and is_executable(db.get_ref(conn, job_id, active_ref, {"problem"})):
                    raise db.RefError("EXECUTABLE_PROBLEM_REF_REQUIRED", "اجرای مدل اجرایی به problem_ref ثبت‌شده نیاز دارد.",
                                      {"field_path": "problem_ref", "expected": active_ref})
            if tool in {"run_solver", "run_python"} and problem is not None:
                require_active_problem(job, problem)
            if executable and tool in {"run_python", "verify_solution"}:
                if job.get("python_backend") != "local_process":
                    raise db.RefError(
                        "COMPUTE_RUNTIME_UNAVAILABLE", "محیط این نسخه از مدل اجرایی local_process است.",
                        {"expected": "local_process", "actual_type": "string", "field_path": "python_backend"},
                    )
                if call.get("fe_remaining") is not None:
                    raise db.RefError("BUDGET_POLICY_INCOMPATIBLE", "حد سخت FE برای مدل اجرایی قابل تضمین نیست.")
            if tool == "verify_solution":
                target = db.get_ref(conn, job_id, args["target_ref"], {"run", "candidate"})
                if executable and target.get("problem_ref") != problem["ref"]:
                    raise db.RefError(
                        "PROBLEM_REVISION_MISMATCH", "جواب به نسخهٔ اجرایی درخواست‌شده تعلق ندارد.",
                        {"field_path": "target_ref", "expected": "a result bound to problem_ref",
                         "actual_type": "string", "repair_hint": "ارجاع نتیجهٔ همان revision را از run_python بخوانید."},
                    )
                if target.get("problem_ref") is None:
                    data = {
                        "problem_ref": None, "requested_problem_ref": problem["ref"],
                        "target_ref": target["ref"], "candidate_refs": target.get("candidate_refs", [target["ref"]]),
                        "verification_status": "verification_unavailable", "candidates": [],
                        "code": "INDEPENDENT_PROBLEM_UNAVAILABLE",
                    }
                    data["verification_ref"] = db.add_ref(conn, job_id, "verification", data)
                    return "succeeded", data, None, {}, []
                if target.get("problem_ref") != problem["ref"]:
                    raise db.RefError("PROBLEM_REVISION_MISMATCH", "جواب به نسخهٔ دیگری از صورت‌بندی تعلق دارد.")
                if executable:
                    files = executable_runtime.bound_files(conn, job_id, problem)
                    candidates = executable_runtime.verification_candidates(conn, job_id, target, problem)
                else:
                    candidates = [target] if target["kind"] == "candidate" else [
                        db.get_ref(conn, job_id, ref, {"candidate"}) for ref in target["candidate_refs"]]
                    args = {"candidates": [{k: row[k] for k in ("values", "reported_objective_values") if k in row}
                                           for row in candidates],
                            "backend_status": target.get("backend_status"), "trusted": target.get("trusted", False)}
            elif tool == "run_python":
                if executable:
                    files = executable_runtime.bound_files(conn, job_id, problem, args["input_artifact_refs"])
                else:
                    files = {}
                    for index, token in enumerate(args["input_artifact_refs"]):
                        artifact = db.resolve_file(conn, job_id, token, f"input_artifact_refs.{index}")
                        files[artifact["ref"]] = artifact
        if tool != "verify_solution":
            seed = args.get("seed")
            args["seed"] = (job["base_seed"] + call["ordinal"]) % (2**32) if seed is None else seed
        if tool == "run_python":
            return self.python(job, call, args, problem, files, provenance, cancelled, started=started)
        if tool == "verify_solution" and executable:
            status, data, error, usage, artifacts = executable_runtime.verify(
                job, call, problem, candidates, files, self.artifact_path, self.repo.data_dir, cancelled, started,
            )
            data.update(target_ref=target["ref"], invocation_id=call["id"])
            data = self.sanitize(data)
            with self.repo.transaction() as conn:
                data["verification_ref"] = db.add_ref(conn, job_id, "verification", data)
            return status, data, error, usage, artifacts
        if tool == "run_solver":
            hard_fe = call.get("fe_remaining")
            if hard_fe is not None:
                args["evaluation_limit"] = min(args["evaluation_limit"] or hard_fe, hard_fe)
                args["hard_fe"] = True
        elif call.get("fe_remaining") is not None:
            args["evaluation_limit"] = call["fe_remaining"]
        response = numeric.execute(tool, model, args, call["timeout"], cancelled, data_dir=self.repo.data_dir,
                                   invocation_id=call["id"], catalog_binding=call.get("catalog_configuration"))
        data = response.get("data")
        if data is not None:
            data = self.sanitize(data)
            with self.repo.transaction() as conn:
                if tool == "verify_solution":
                    data.update(problem_ref=problem["ref"], target_ref=target["ref"],
                                candidate_refs=[row["ref"] for row in candidates])
                    data["verification_ref"] = db.add_ref(conn, job_id, "verification", data)
                else:
                    data.setdefault("seed", args["seed"])
                    data = self.record_run(conn, job_id, data, problem,
                                           {"invocation_id": call["id"], "trusted": True,
                                            "origin": "registered_solver", "status": response["status"],
                                            "usage": response.get("usage", {}),
                                            "runtime_fingerprint": (job.get("runtime_environment") or {}).get("fingerprint")})
        return response["status"], data, response.get("error"), response.get("usage", {}), []

    def record_run(self, conn, job, data, problem, metadata):
        candidates = data.pop("candidates", [])
        problem_ref = problem["ref"] if problem else None
        record = dict(data, problem_ref=problem_ref, **metadata)
        if candidates:
            record["reported_objective_values"] = candidates[0].get("reported_objective_values")
        run_ref = db.new_id()
        executable = is_executable(problem)
        candidate_refs = []
        for item in candidates:
            linkage = {}
            if executable:
                linkage = {"run_ref": run_ref, "problem_sha256": problem["sha256"],
                           "optimality_evidence": metadata["optimality_evidence"]}
            candidate_refs.append(db.add_ref(conn, job, "candidate", dict(
                item, **linkage, problem_ref=problem_ref, invocation_id=metadata["invocation_id"],
                origin=metadata["origin"], status="unknown" if problem else "custom_unverified")))
        record["candidate_refs"] = candidate_refs
        db.add_ref(conn, job, "run", record, identity=run_ref)
        return dict(record, run_ref=run_ref)

    def python(self, job, call, args, problem, files, provenance, cancelled, *, started):
        backend = job.get("python_backend", "docker")
        location = {"data_dir": self.repo.data_dir} if backend == "local_process" else {}
        executable = is_executable(problem)
        if executable:
            inputs = executable_runtime.runtime_inputs(problem, files, self.artifact_path, mode="solve")
            inputs["absolute_deadline"] = started + min(call["timeout"], 60)
        else:
            inputs = {
                "artifacts": {ref: self.artifact_path(artifact) for ref, artifact in files.items()},
                "artifact_aliases": {artifact["alias"]: ref for ref, artifact in files.items()},
                "problem": problem["problem"] if problem else None,
            }
        response = runner_for(backend).execute(
            code=args["code"], **inputs,
            seed=args["seed"], timeout=call["timeout"], cancelled=cancelled, job_id=job["job_id"],
            invocation_id=call["id"], runtime_binding=call.get("runtime_binding"), **location,
        )
        value = self.sanitize(response.get("result"))
        artifacts = []
        status, error = response["status"], response.get("error")
        elapsed = monotonic() - started if executable else response.get("elapsed_seconds", 0)
        usage = {"compute_seconds": elapsed, "cleanup_seconds": response.get("cleanup_seconds", 0),
                 "evaluation_accounting": response.get(
                     "evaluation_accounting", "unmetered" if status != "rejected" else "not_applicable"
                 )}
        if executable:
            observations = response.get("evaluation_observations", {})
            evaluator_seconds = min(elapsed, observations.get("evaluator_seconds", 0))
            usage.update(solve_seconds=elapsed - evaluator_seconds,
                         evaluator_seconds=evaluator_seconds if observations else None,
                         observed_evaluator_calls=observations.get("observed_evaluator_calls"))
            if observations:
                usage["evaluation_accounting"] = "partial"
            if value is not None:
                raw = response["result"]
                if raw["candidates"] != value["candidates"]:
                    return "failed", None, {
                        "code": "INVALID_STRUCTURED_SOLUTION", "message_fa": "جواب شامل دادهٔ حساس است.",
                        "details": {"field_path": ["candidates"], "expected": "solution without sensitive data",
                                    "actual_type": "array", "repair_hint": "دادهٔ حساس را از ساختار جواب حذف کنید."},
                    }, usage, artifacts
                for item in value["candidates"]:
                    validate_solution(item["solution"], problem["problem"]["solution_schema"])
                if status != "succeeded" and error and error["code"] != "PYTHON_PARTIAL":
                    value["candidates"] = []
        if value is None and not response.get("artifacts"):
            return status, None, error, usage, artifacts
        runtime = job.get("runtime_environment") or {}
        solve_provenance = {
            "solve_code_sha256": sha256(args["code"].encode("utf-8")).hexdigest(),
            "helper_version": (runtime.get("helper") or {}).get("version"),
            "runtime_fingerprint": runtime.get("fingerprint"),
        }
        with self.repo.transaction() as conn:
            for item in response.get("artifacts", []):
                safe_name = Path(item["path"]).name
                if Path(safe_name).suffix.lower() in OUTPUT_SUFFIXES:
                    artifacts.append(self.save_artifact(conn, job["job_id"], item["content"], safe_name,
                                                        item["media_type"], self.sanitize(item.get("title"))))
            value = value or {}
            supplied = value.pop("proposed_problem", None)
            if supplied is not None:
                try:
                    problem = resolve_problem(conn, job, {"problem": supplied}, dict(provenance, stage="post_python"),
                                              expected_ref=problem["ref"] if problem else None)
                except ValidationError as exc:
                    issues = exc.errors(include_input=False, include_url=False)[:8]
                    status = "failed" if problem else "partial"
                    error = {"code": "INVALID_PROPOSED_PROBLEM",
                             "message_fa": "صورت‌بندی Python معتبر نیست. فیلدهای مشخص‌شده را اصلاح کنید.",
                             "details": {"fields": [
                                 {"field_path": ".".join(map(str, ("proposed_problem", *issue["loc"]))),
                                  "expected": issue["msg"], "type": issue["type"]} for issue in issues]}}
                    value["candidates"] = []
                except ValueError as exc:
                    status = "failed" if problem else "partial"
                    details = dict(getattr(exc, "details", {}))
                    field_path = details.get("field_path", "proposed_problem")
                    if field_path.startswith("problem."):
                        field_path = "proposed_" + field_path
                    error = {"code": getattr(exc, "code", "INVALID_PROPOSED_PROBLEM"),
                             "message_fa": getattr(exc, "message_fa", "صورت‌بندی Python معتبر نیست."),
                             "details": dict(details, field_path=field_path)}
                    value["candidates"] = []
            value.pop("claims", None)
            if artifacts:
                value["output_files"] = [db.file_metadata(item) for item in db.file_refs(conn, job["job_id"])
                                         if item["ref"] in artifacts]
            structured_metadata = {}
            if executable:
                optimal = (value.get("solver_metadata") or {}).get("status", "").casefold() == "optimal"
                structured_metadata = {
                    "problem_sha256": problem["sha256"], "evaluator_seed": problem["evaluator_seed"],
                    "optimality_evidence": "generated_program_report" if optimal else "none",
                }
            data = self.record_run(conn, job["job_id"], value, problem,
                                   {"invocation_id": call["id"], "trusted": False, "origin": "generated_code",
                                    "solver_id": "python.generated", "image_id": response.get("image_id"),
                                    "backend": backend,
                                    "status": status, "usage": usage, "suggested_seed": args["seed"],
                                    "input_files": [db.file_metadata(artifact) for artifact in files.values()],
                                    "artifact_refs": artifacts, **solve_provenance, **structured_metadata})
        return status, data, error, usage, artifacts
