"""Resolve job policy and references before invoking the six public tools."""
from pathlib import Path
from time import monotonic

from pydantic import ValidationError

from p_mc_optimizer.domain.models import strict_json_loads

from . import storage as db
from .compute.settings import load_compute_settings, runner_for, runtime_health
from .contracts import TOOLS, ToolResult, ToolUsage
from .problems import AgentProblem, Tolerances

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
    same = next((row for row in existing if row["sha256"] == checksum), None)
    if expected_ref is not None and (same is None or same["ref"] != expected_ref):
        raise db.RefError("PROBLEM_REVISION_MISMATCH", "Python صورت‌بندی دیگری پیشنهاد کرد.",
                          {"field_path": "proposed_problem", "expected": "null or the same problem revision",
                           "expected_problem_ref": expected_ref})
    if same is not None:
        db.event(conn, job_id, "problem_referenced", problem_ref=same["ref"], provenance=provenance)
        return same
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

    def capabilities(self, problem=None, *, backend=None):
        from .problems import numeric

        backend = backend or load_compute_settings(self.repo.data_dir).backend
        runtime = runtime_health(backend, self.repo.data_dir)
        items = numeric.capabilities(problem, data_dir=self.repo.data_dir)
        for name, (version, available) in self.library_versions(runtime).items():
            items.append({"id": name, "kind": "python_library", "version": version, "available": available,
                          "reason_code": None if available else runtime.get("reason_code") or "DEPENDENCY_UNAVAILABLE",
                          "supports": {"runtime": "local_process" if backend == "local_process" else "linux_container"}})
        items.extend({"id": name, "kind": "tool", "version": "1",
                      "available": runtime["available"] if name == "run_python" else True,
                      "reason_code": runtime.get("reason_code") if name == "run_python" else None,
                      "supports": {}} for name in TOOLS)
        return {"items": items, "runtime": runtime, "problem_limits": {
            "variables": 2000, "constraints": 10000, "objectives": 8, "json_bytes": 2 * 1024 * 1024,
        }}

    @staticmethod
    def library_versions(runtime):
        versions = runtime.get("libraries") or {}
        names = ("numpy", "scipy", "mealpy", "pandas", "sympy", "pymoo", "ortools", "matplotlib", "openpyxl")
        return {name: (versions.get(name), bool(runtime.get("available") and versions.get(name))) for name in names}

    def run(self, job, invocation, cancelled, reserve_fetch):
        tool, identity = invocation["tool"], invocation["id"]
        start = monotonic()
        try:
            if tool not in TOOLS:
                raise db.RefError("UNKNOWN_TOOL", "نام ابزار در قرارداد عامل وجود ندارد.")
            raw = strict_json_loads(invocation["arguments"], limit=2 * 1024 * 1024)
            if not isinstance(raw, dict):
                raise db.RefError("INVALID_TOOL_ARGUMENTS", "آرگومان ابزار باید JSON object باشد.")
            arguments = TOOLS[tool][0].model_validate(raw).model_dump(mode="json")
            if raw.get("problem") is not None:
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
            data = self.capabilities(problem, backend=job.get("python_backend", "docker"))
            items = sorted(data["items"], key=lambda row: (not row["available"], row["id"]))
            if args["query"]:
                q = args["query"].casefold()
                items = [row for row in items if q in db.dump(row).casefold()]
            cursor = args["cursor"] or "0"
            if not cursor.isascii() or not cursor.isdecimal():
                raise db.RefError("INVALID_CURSOR", "مکان صفحه معتبر نیست.")
            offset = int(cursor)
            end = offset + args["limit"]
            data.update(items=items[offset:end], next_cursor=str(end) if end < len(items) else None)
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
            status, data, error, usage, artifacts = self.compute(job, invocation, args, cancelled)
        usage = {"elapsed_seconds": monotonic() - start, **usage}
        return ToolResult(invocation_id=identity, tool=tool, status=status, data=data, error=error,
                          usage=ToolUsage.model_validate(usage), artifact_refs=artifacts).model_dump(mode="json")

    def artifact_path(self, artifact):
        from hashlib import sha256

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

        tool, job_id = call["tool"], job["job_id"]
        provenance = {"assistant_message_id": call["message_id"], "invocation_id": call["id"],
                      "origin": "model"}
        with self.repo.transaction() as conn:
            problem = resolve_problem(conn, job, args, provenance)
            model = problem["problem"] if problem else None
            if tool == "verify_solution":
                target = db.get_ref(conn, job_id, args["target_ref"], {"run", "candidate"})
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
                candidates = [target] if target["kind"] == "candidate" else [
                    db.get_ref(conn, job_id, ref, {"candidate"}) for ref in target["candidate_refs"]]
                args = {"candidates": [{k: row[k] for k in ("values", "reported_objective_values") if k in row}
                                       for row in candidates],
                        "backend_status": target.get("backend_status"), "trusted": target.get("trusted", False)}
            elif tool == "run_python":
                files = {}
                for index, token in enumerate(args["input_artifact_refs"]):
                    artifact = db.resolve_file(conn, job_id, token, f"input_artifact_refs.{index}")
                    files[artifact["ref"]] = artifact
        if tool != "verify_solution":
            seed = args.get("seed")
            args["seed"] = (job["base_seed"] + call["ordinal"]) % (2**32) if seed is None else seed
        if tool == "run_python":
            return self.python(job, call, args, problem, files, provenance, cancelled)
        if tool == "run_solver":
            hard_fe = call.get("fe_remaining")
            if hard_fe is not None:
                args["evaluation_limit"] = min(args["evaluation_limit"] or hard_fe, hard_fe)
                args["hard_fe"] = True
        elif call.get("fe_remaining") is not None:
            args["evaluation_limit"] = call["fe_remaining"]
        response = numeric.execute(tool, model, args, call["timeout"], cancelled, data_dir=self.repo.data_dir,
                                   invocation_id=call["id"])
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
                                            "usage": response.get("usage", {})})
        return response["status"], data, response.get("error"), response.get("usage", {}), []

    def record_run(self, conn, job, data, problem, metadata):
        candidates = data.pop("candidates", [])
        problem_ref = problem["ref"] if problem else None
        record = dict(data, problem_ref=problem_ref, **metadata)
        if candidates:
            record["reported_objective_values"] = candidates[0].get("reported_objective_values")
        candidate_refs = []
        for item in candidates:
            candidate_refs.append(db.add_ref(conn, job, "candidate", dict(
                item, problem_ref=problem_ref, invocation_id=metadata["invocation_id"],
                origin=metadata["origin"], status="unknown" if problem else "custom_unverified")))
        record["candidate_refs"] = candidate_refs
        run_ref = db.add_ref(conn, job, "run", record)
        return dict(record, run_ref=run_ref)

    def python(self, job, call, args, problem, files, provenance, cancelled):
        backend = job.get("python_backend", "docker")
        location = {"data_dir": self.repo.data_dir} if backend == "local_process" else {}
        response = runner_for(backend).execute(
            code=args["code"], artifacts={ref: self.artifact_path(artifact) for ref, artifact in files.items()},
            artifact_aliases={artifact["alias"]: ref for ref, artifact in files.items()},
            problem=problem["problem"] if problem else None,
            seed=args["seed"], timeout=call["timeout"], cancelled=cancelled, job_id=job["job_id"],
            invocation_id=call["id"], runtime_binding=call.get("runtime_binding"), **location,
        )
        value = self.sanitize(response.get("result"))
        artifacts = []
        status, error = response["status"], response.get("error")
        elapsed = response.get("elapsed_seconds", 0)
        usage = {"compute_seconds": elapsed, "cleanup_seconds": response.get("cleanup_seconds", 0),
                 "evaluation_accounting": response.get(
                     "evaluation_accounting", "unmetered" if status != "rejected" else "not_applicable"
                 )}
        if value is None and not response.get("artifacts"):
            return status, None, error, usage, artifacts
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
            data = self.record_run(conn, job["job_id"], value, problem,
                                   {"invocation_id": call["id"], "trusted": False, "origin": "generated_code",
                                    "solver_id": "python.generated", "image_id": response.get("image_id"),
                                    "backend": backend,
                                    "status": status, "usage": usage, "suggested_seed": args["seed"],
                                    "input_files": [db.file_metadata(artifact) for artifact in files.values()],
                                    "artifact_refs": artifacts})
        return status, data, error, usage, artifacts
