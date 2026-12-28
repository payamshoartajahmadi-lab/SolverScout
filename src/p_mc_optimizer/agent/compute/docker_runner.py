"""Execute untrusted Python only in an explicitly prepared local Docker image."""
from __future__ import annotations

import base64
import binascii
import csv
from dataclasses import dataclass
from hashlib import sha256
import io
import json
import math
import os
from pathlib import Path, PurePosixPath
import re
import secrets
import shutil
import stat
from struct import unpack
import subprocess
import tempfile
import threading
from time import monotonic, sleep
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from . import runtime_helper as helper

MIB = 1024 * 1024
MAX_CODE = MIB // 4
MAX_LOG = MIB // 4
MAX_RESULT = 4 * MIB
MAX_ARTIFACT = 5 * MIB
MAX_ARTIFACTS_BYTES = 8 * MIB
MAX_MESSAGE = 16 * MIB
MAX_INPUT = 20 * MIB
MAX_INPUTS_BYTES = 50 * MIB
RUNTIME = Path(__file__).resolve().parents[4] / "runtime" / "agent"
IMAGE_PREFIX = "solverscout-agent-python"
OWNER_LABEL = "io.solverscout.agent.owner"
RUNTIME_LABEL = "io.solverscout.agent.runtime"
LIBRARY_LABEL = "io.solverscout.agent.libraries"
JOB_LABEL = "io.solverscout.agent.job"
INVOCATION_LABEL = "io.solverscout.agent.invocation"
IMAGE_ID = re.compile(r"sha256:[a-f0-9]{64}\Z")
CONTAINER_ID = re.compile(r"[a-f0-9]{64}\Z")
VERSION_LINE = re.compile(r"([a-zA-Z0-9_-]+)==([^\s]+)")
MEDIA = {".json": "application/json", ".csv": "text/csv", ".tsv": "text/tab-separated-values",
         ".txt": "text/plain", ".md": "text/markdown", ".png": "image/png"}
INPUT_ALIAS = re.compile(r"input_[1-9][0-9]*\Z")
READY_LIBRARIES = ("numpy", "scipy", "mealpy", "pandas", "sympy", "pymoo", "ortools", "matplotlib", "openpyxl")
ARCH = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "amd64", "amd64": "amd64"}


class RuntimeUnavailable(RuntimeError):
    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)


FiniteNumber = Annotated[float, Field(allow_inf_nan=False)]


class Candidate(Strict):
    values: dict[str, FiniteNumber] = Field(min_length=1, max_length=2000)
    reported_objective_values: list[FiniteNumber] | None = Field(default=None, max_length=8)


class Claims(Strict):
    optimality: str = Field(default="unknown", max_length=80)
    feasible: bool | None = None


class Result(Strict):
    summary: str = Field(max_length=12000)
    proposed_problem: dict | None = None
    candidates: list[Candidate] = Field(max_length=2000)
    claims: Claims = Field(default_factory=Claims)


class ExportArtifact(Strict):
    path: str = Field(min_length=1, max_length=240)
    media_type: str = Field(max_length=64)
    title: str = Field(max_length=256)
    content_b64: str = Field(max_length=4 * ((MAX_ARTIFACT + 2) // 3))


class Export(Strict):
    protocol: Literal["agent.python_export/1"]
    returncode: int
    result: dict | None
    artifacts: list[ExportArtifact] = Field(max_length=8)
    errors: list[Literal["INVALID_RESULT_FILE", "ARTIFACT_REJECTED", "EXPORT_LIMIT_OR_INVALID_JSON"]] = Field(max_length=8)
    stdout_b64: str = Field(max_length=4 * ((MAX_LOG + 2) // 3))
    stderr_b64: str = Field(max_length=4 * ((MAX_LOG + 2) // 3))
    stdout_truncated: bool
    stderr_truncated: bool


class ExportContractError(ValueError):
    def __init__(self, details: dict):
        self.details = details
        super().__init__("Python export violates the result contract")


class InputSnapshotChanged(ValueError):
    """The file bytes copied to staging differ from the frozen snapshot."""


def _validation_details(exc: ValidationError) -> dict:
    entry = exc.errors(include_url=False, include_context=False)[0]
    kind = entry["type"]
    path = entry["loc"]
    actual = helper.type_name(entry.get("input"))
    expected, reason = {
        "missing": ("required field", "missing_field"),
        "extra_forbidden": ("supported result field", "unexpected_field"),
        "dict_type": ("object", "type_mismatch"),
        "model_type": ("object", "type_mismatch"),
        "list_type": ("array", "type_mismatch"),
        "string_type": ("string", "type_mismatch"),
        "float_type": ("finite number", "type_mismatch"),
        "finite_number": ("finite number", "invalid_value"),
        "bool_type": ("boolean", "type_mismatch"),
        "int_type": ("integer", "type_mismatch"),
        "too_long": ("size within contract limits", "size_limit"),
        "too_short": ("size within contract limits", "size_limit"),
        "string_too_long": ("size within contract limits", "size_limit"),
        "string_too_short": ("size within contract limits", "size_limit"),
        "json_invalid": ("valid export protocol", "invalid_export"),
    }.get(kind, ("valid export protocol", "invalid_export"))
    if kind == "missing":
        actual = "missing"
    return helper.issue(path or ("result.json",), expected, actual, reason)


def _helper_details(raw, allowed_aliases, executable=None) -> dict:
    """Only fixed-vocabulary metadata may cross from a child error."""
    required = {"field_path", "expected", "actual_type", "issue"}
    if (type(raw) is dict and required <= raw.keys() <= required | {"error_code"}
            and all(type(raw[key]) is str for key in ("expected", "actual_type", "issue"))
            and raw["expected"] in helper.EXPECTED and raw["actual_type"] in helper.VALID_TYPES
            and raw["issue"] in helper.ISSUES and type(raw["field_path"]) is list):
        details = helper.issue(raw["field_path"], raw["expected"], raw["actual_type"], raw["issue"])
        if executable:
            names = (helper.schema_field_names(executable["solution_schema"])
                     | set(executable["checks"]) | set(executable["objective_names"]))
            details["field_path"] = helper.field_path(raw["field_path"], names)
            code = raw.get("error_code")
            if type(code) is str and code in helper.EXECUTABLE_ERRORS:
                details["error_code"] = code
        if details["issue"] == "unknown_alias":
            details["allowed_aliases"] = sorted(alias for alias in allowed_aliases if INPUT_ALIAS.fullmatch(alias))
        return details
    return helper.issue(("result.json",), "valid result.json", "other", "invalid_result_file")


def missing_result_details(returncode=0, *, definite=False) -> dict:
    details = helper.issue(("result.json",), "valid result.json", "missing" if definite else "other",
                           "missing_result_file" if definite else "invalid_result_file")
    if returncode:
        details["child_exit_code"] = returncode
    return details


@dataclass
class Completed:
    stdout: bytes
    stderr: bytes
    returncode: int | None
    stop: str | None = None


def _docker_env() -> dict[str, str]:
    # No provider keys, proxies, or Docker client configuration from the app environment.
    include = {"PATH", "HOME", "USERPROFILE", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR",
               "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "LANG", "LC_ALL"}
    return {key: value for key, value in os.environ.items() if key.upper() in include}


def _command(argv: list[str], timeout: float, cancelled=lambda: False,
             stdout_cap=MAX_LOG, stderr_cap=MAX_LOG, build=False) -> Completed:
    """Bound output in memory and terminate the CLI if its caller stops waiting."""
    if timeout <= 0:
        return Completed(b"", b"", None, "timed_out")
    if cancelled():
        return Completed(b"", b"", None, "cancelled")
    env = _docker_env()
    if build:
        env["DOCKER_BUILDKIT"] = "1"
    try:
        process = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.PIPE, env=env, shell=False)
    except OSError:
        return Completed(b"", b"", None, "cli_unavailable")
    buffer = [bytearray(), bytearray()]
    overflow = threading.Event()

    def read(pipe, output, cap):
        try:
            while True:
                chunk = pipe.read1(65536)
                if not chunk:
                    break
                free = cap - len(output)
                output.extend(chunk[:free])
                if len(chunk) > free:
                    overflow.set()
        except OSError:
            return
        finally:
            pipe.close()

    threads = [threading.Thread(target=read, args=(pipe, output, cap), daemon=True)
               for pipe, output, cap in zip((process.stdout, process.stderr), buffer, (stdout_cap, stderr_cap))]
    for thread in threads:
        thread.start()
    deadline = monotonic() + timeout
    stop = None
    while process.poll() is None:
        if cancelled():
            stop = "cancelled"
        elif monotonic() >= deadline:
            stop = "timed_out"
        elif overflow.is_set() and not build:
            stop = "output_limit"
        if stop:
            try:
                process.kill()
            except ProcessLookupError:
                pass
            break
        sleep(min(0.025, max(0.001, deadline - monotonic())))
    try:
        process.wait(timeout=0.2)
    except subprocess.TimeoutExpired:
        stop = stop or "timed_out"
    for thread in threads:
        thread.join(timeout=max(0.0, min(0.1, deadline - monotonic())))
    if any(thread.is_alive() for thread in threads):
        stop = stop or "output_incomplete"
    if overflow.is_set() and not build:
        stop = stop or "output_limit"
    return Completed(bytes(buffer[0]), bytes(buffer[1]), process.returncode, stop)


def _decoded(result: Completed, reason: str):
    if result.stop or result.returncode != 0:
        raise RuntimeUnavailable(reason)
    try:
        return json.loads(result.stdout)
    except (ValueError, UnicodeError, RecursionError):
        raise RuntimeUnavailable(reason) from None


@dataclass(frozen=True)
class Driver:
    cli: str
    endpoint: str

    def args(self, config: Path, *arguments: str) -> list[str]:
        # An empty --config prevents automatic injection of proxy settings into containers.
        return [self.cli, "--config", str(config), "--host", self.endpoint, *arguments]


def _driver(deadline: float, cancelled=lambda: False) -> Driver:
    cli = shutil.which("docker")
    if cli is None:
        raise RuntimeUnavailable("DOCKER_CLI_UNAVAILABLE")
    endpoint = os.environ.get("DOCKER_HOST")
    context = os.environ.get("DOCKER_CONTEXT")
    if context or not endpoint:
        arguments = [cli, "context", "inspect"]
        if context:
            arguments.append(context)
        arguments.extend(["--format", "{{json .Endpoints.docker.Host}}"])
        endpoint = _decoded(_command(arguments, min(2.0, deadline - monotonic()), cancelled),
                            "DOCKER_CONTEXT_UNAVAILABLE")
    if not isinstance(endpoint, str):
        raise RuntimeUnavailable("DOCKER_CONTEXT_UNAVAILABLE")
    if not (endpoint.startswith("unix:///") or endpoint.startswith("npipe:////./pipe/")):
        raise RuntimeUnavailable("LOCAL_DOCKER_REQUIRED")
    return Driver(cli, endpoint)


def _server(driver: Driver, config: Path, deadline: float, cancelled=lambda: False) -> dict:
    # Docker Go templates use CPUCfsQuota, whereas daemon JSON calls it CpuCfsQuota.
    fields = ("ID", "OSType", "Architecture", "SecurityOptions", "MemoryLimit", "SwapLimit",
              "PidsLimit", "CPUCfsQuota")
    template = "{" + ",".join(json.dumps(key) + ":{{json ." + key + "}}" for key in fields) + "}"
    info = _decoded(_command(driver.args(config, "info", "--format", template),
                             min(3.0, deadline - monotonic()), cancelled), "DOCKER_DAEMON_UNAVAILABLE")
    arch = ARCH.get(info.get("Architecture"))
    if info.get("OSType") != "linux" or not arch:
        raise RuntimeUnavailable("LINUX_DOCKER_REQUIRED")
    if not all(info.get(key) is True for key in ("MemoryLimit", "SwapLimit", "PidsLimit", "CPUCfsQuota")):
        raise RuntimeUnavailable("DOCKER_RESOURCE_CONTROLS_UNAVAILABLE")
    if "name=seccomp,profile=builtin" not in (info.get("SecurityOptions") or []):
        raise RuntimeUnavailable("DOCKER_SECCOMP_UNAVAILABLE")
    if not info.get("ID"):
        raise RuntimeUnavailable("DOCKER_DAEMON_ID_UNAVAILABLE")
    binding = sha256((driver.endpoint + "\0" + info["ID"]).encode()).hexdigest()
    return {"architecture": "linux/" + arch, "runtime_binding": binding, "arch": arch}


def _image_definition(arch: str) -> tuple[str, dict[str, str]]:
    parts = ["Dockerfile", "supervisor.py", f"requirements-linux-{arch}.lock"]
    try:
        contents = [((RUNTIME / part).read_bytes()) for part in parts]
        versions = dict(VERSION_LINE.findall(contents[-1].decode("utf-8")))
        libraries = {name: versions[name] for name in READY_LIBRARIES}
    except (OSError, KeyError, UnicodeError):
        raise RuntimeUnavailable("RUNTIME_BUILD_FILES_UNAVAILABLE") from None
    return sha256(b"\0".join(contents)).hexdigest(), libraries


def _image(driver: Driver, config: Path, server: dict, deadline: float, cancelled=lambda: False) -> dict:
    arch = server["arch"]
    fingerprint, libraries = _image_definition(arch)
    inspected = _decoded(_command(driver.args(config, "image", "inspect", f"{IMAGE_PREFIX}:{arch}",
                                               "--format", "{{json .}}"),
                                   min(2.0, deadline - monotonic()), cancelled), "AGENT_IMAGE_UNAVAILABLE")
    image_id = inspected.get("Id")
    image_config = inspected.get("Config") or {}
    labels = image_config.get("Labels") or {}
    try:
        observed = json.loads(labels.get(LIBRARY_LABEL, "null"))
    except (ValueError, TypeError):
        observed = None
    if (inspected.get("Architecture") != arch or inspected.get("Os") != "linux"
            or not isinstance(image_id, str) or not IMAGE_ID.fullmatch(image_id) or image_config.get("Volumes")
            or labels.get(RUNTIME_LABEL) != fingerprint or observed != libraries):
        raise RuntimeUnavailable("AGENT_IMAGE_MISMATCH")
    python_version = next((item.partition("=")[2] for item in config.get("Env") or ()
                           if item.startswith("PYTHON_VERSION=")), None)
    return {"image_id": image_id, "libraries": observed, "image_fingerprint": fingerprint,
            "interpreter": "/usr/local/bin/python", "python_version": python_version,
            "repository_digests": sorted(inspected.get("RepoDigests") or [])}


def health() -> dict:
    started = monotonic()
    report = {"available": False, "reason_code": None, "image_id": None,
              "architecture": None, "libraries": {}, "runtime_binding": None}
    try:
        with tempfile.TemporaryDirectory(prefix="ss-docker-config-") as config:
            deadline = started + 6
            driver = _driver(deadline)
            server = _server(driver, Path(config), deadline)
            report.update(architecture=server["architecture"], runtime_binding=server["runtime_binding"])
            report.update(_image(driver, Path(config), server, deadline), available=True)
    except RuntimeUnavailable as exc:
        report["reason_code"] = exc.reason
    except OSError:
        report["reason_code"] = "DOCKER_LOCAL_STORAGE_UNAVAILABLE"
    return report


def prepare() -> dict:
    """Build the pinned image explicitly with a network-enabled setup step."""
    try:
        with tempfile.TemporaryDirectory(prefix="ss-docker-config-") as config_dir:
            config = Path(config_dir)
            deadline = monotonic() + 6
            driver = _driver(deadline)
            server = _server(driver, config, deadline)
            arch = server["arch"]
            fingerprint, versions = _image_definition(arch)
            # Discover the user-installed Buildx binary without loading proxy
            # settings, credentials, or a selected remote builder.
            installed_plugins = Path.home() / ".docker" / "cli-plugins"
            (config / "config.json").write_text(json.dumps({
                "cliPluginsExtraDirs": [str(installed_plugins)],
            }), encoding="utf-8")
            result = _command(driver.args(
                config, "build", "--builder=default", "--platform", server["architecture"],
                "--tag", f"{IMAGE_PREFIX}:{arch}",
                "--build-arg", f"RUNTIME_FINGERPRINT={fingerprint}",
                "--build-arg", "LIBRARIES_JSON=" + json.dumps(versions, separators=(",", ":")),
                str(RUNTIME)), 1800, stdout_cap=MIB, stderr_cap=MIB, build=True)
            if result.stop or result.returncode != 0:
                raise RuntimeUnavailable("AGENT_IMAGE_BUILD_FAILED")
    except RuntimeUnavailable as exc:
        return {"available": False, "reason_code": exc.reason}
    except OSError:
        return {"available": False, "reason_code": "DOCKER_LOCAL_STORAGE_UNAVAILABLE"}
    return health()


def _ownership(job_id: str, invocation_id: str) -> tuple[str, dict[str, str]]:
    # IDs come from the caller's durable ledger. Hash them for Docker names and labels.
    owner = {OWNER_LABEL: IMAGE_PREFIX, JOB_LABEL: sha256(job_id.encode()).hexdigest(),
             INVOCATION_LABEL: sha256(invocation_id.encode()).hexdigest()}
    return "solverscout-agent-" + sha256((job_id + "\0" + invocation_id).encode()).hexdigest()[:40], owner


def _mount(path: Path) -> str:
    output = io.StringIO()
    csv.writer(output, lineterminator="").writerow(
        ("type=bind", f"source={path.resolve()}", "target=/inputs", "readonly"))
    return output.getvalue()


def _create_args(name: str, labels: dict[str, str], inputs: Path, image_id: str) -> list[str]:
    args = ["container", "create", "--name", name, "--pull=never",
            "--user", "10001:10001", "--network", "none", "--read-only",
            "--cap-drop", "ALL", "--security-opt", "no-new-privileges=true",
            "--cpus", "2", "--memory", "2g", "--memory-swap", "2g", "--pids-limit", "128",
            "--tmpfs", "/work:rw,nosuid,nodev,noexec,size=256m,uid=10001,gid=10001,mode=0700",
            "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=64m,uid=10001,gid=10001,mode=0700",
            "--shm-size", "1m", "--ipc", "none", "--log-driver", "none",
            "--mount", _mount(inputs), "--workdir", "/work",
            "--entrypoint", "/usr/local/bin/python"]
    for key, value in labels.items():
        args.extend(["--label", f"{key}={value}"])
    return args + [image_id, "-I", "-B", "/opt/solverscout/supervisor.py"]


def _stage_inputs(directory: Path, code: bytes, artifacts: dict[str, Path], problem, seed, *,
                  local_paths=False, artifact_aliases=None, artifact_hashes=None,
                  executable=None, evaluator_code=None, checker_code=None) -> None:
    aliases = {} if artifact_aliases is None else artifact_aliases
    if type(aliases) is not dict or any(type(alias) is not str or not INPUT_ALIAS.fullmatch(alias)
                                      or type(ref) is not str or ref not in artifacts
                                      for alias, ref in aliases.items()):
        raise ValueError("Invalid input alias mapping")
    directory.mkdir(mode=0o755)
    data_dir = directory / "artifacts"
    data_dir.mkdir(mode=0o755)
    script = directory / "main.py"
    script.write_bytes(code)
    script.chmod(0o444)
    staged_helper = directory / "solverscout_runtime.py"
    shutil.copyfile(Path(helper.__file__), staged_helper)
    staged_helper.chmod(0o444)
    paths = {}
    remaining = MAX_INPUTS_BYTES
    for ref, path in artifacts.items():
        path = Path(path)
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or info.st_size > min(MAX_INPUT, remaining):
            raise ValueError("invalid input file")
        suffix = path.suffix.lower()
        suffix = suffix if re.fullmatch(r"\.[a-z0-9]{1,12}", suffix) else ""
        filename = sha256(ref.encode()).hexdigest() + suffix
        with path.open("rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode):
                raise ValueError("invalid input file")
            body = stream.read(min(MAX_INPUT, remaining) + 1)
        if len(body) > min(MAX_INPUT, remaining):
            raise ValueError("input limit exceeded")
        if artifact_hashes is not None and sha256(body).hexdigest() != artifact_hashes[ref]:
            raise InputSnapshotChanged()
        remaining -= len(body)
        target = data_dir / filename
        target.write_bytes(body)
        target.chmod(0o444)
        paths[ref] = str(target.resolve()) if local_paths else "/inputs/artifacts/" + filename
    payload = {"problem": problem, "artifacts": paths, "seed": seed,
               "input_files": {alias: paths[ref] for alias, ref in aliases.items()}}
    if executable is not None:
        payload["executable"] = executable
    for name, source in (("evaluator.py", evaluator_code), ("registered_checker.py", checker_code)):
        if source is not None:
            target = directory / name
            target.write_bytes(source)
            target.chmod(0o444)
    context = directory / "context.json"
    context.write_bytes(helper.json_body(payload))
    context.chmod(0o444)


def _inspect_owned(driver: Driver, config: Path, name: str, labels: dict[str, str],
                   deadline: float) -> dict | None:
    inspected = _command(driver.args(config, "container", "inspect", name, "--format", "{{json .}}"),
                         deadline - monotonic())
    if not inspected.stop and inspected.returncode != 0:
        # Resolve absence using a successful daemon query. A failed inspect alone is ambiguous.
        listing = _command(driver.args(config, "container", "ls", "--all", "--quiet",
                                       "--filter", "name=^/" + name + "$"), deadline - monotonic())
        if not listing.stop and listing.returncode == 0 and not listing.stdout.strip():
            return None
    state = _decoded(inspected, "DOCKER_OUTCOME_UNKNOWN")
    found_labels = (state.get("Config") or {}).get("Labels") or {}
    ident = state.get("Id")
    if (not isinstance(ident, str) or not CONTAINER_ID.fullmatch(ident)
            or state.get("Name") != "/" + name
            or not all(found_labels.get(key) == value for key, value in labels.items())):
        raise RuntimeUnavailable("CONTAINER_OWNERSHIP_MISMATCH")
    return state


def _remove_owned(driver: Driver, config: Path, name: str, labels: dict[str, str],
                  deadline: float) -> dict | None:
    inspected = _inspect_owned(driver, config, name, labels, deadline)
    if inspected is not None:
        result = _command(driver.args(config, "container", "rm", "--force", inspected["Id"]),
                          deadline - monotonic())
        if result.stop or result.returncode != 0:
            raise RuntimeUnavailable("DOCKER_OUTCOME_UNKNOWN")
    return inspected


def _error(code: str, reason: str | None = None) -> dict:
    messages = {
        "COMPUTE_RUNTIME_UNAVAILABLE": "محیط Docker محلی آماده نیست.",
        "PYTHON_INPUT_REJECTED": "کد یا فایل ورودی شرایط اجرا را ندارد.",
        "PYTHON_LAUNCH_FAILED": "کانتینر Python راه‌اندازی نشد.",
        "PYTHON_TIMEOUT": "مهلت اجرای کانتینر به پایان رسید.",
        "PYTHON_CANCELLED": "اجرای کانتینر لغو شد.",
        "PYTHON_OUTPUT_LIMIT": "خروجی کانتینر از سقف مجاز عبور کرد.",
        "PYTHON_EXPORT_INVALID": "خروجی Python با قرارداد فایل نتیجه سازگار نیست.",
        "PYTHON_PARTIAL": "بخشی از خروجی Python قابل ارائه است.",
        "PYTHON_CHILD_FAILED": "کد Python با خطا خاتمه یافت.",
        "PYTHON_OUT_OF_MEMORY": "کانتینر از سقف حافظه عبور کرد.",
        "TOOL_OUTCOME_UNKNOWN": "توقف قطعی کانتینر هنوز احراز نشده است.",
    }
    return {"code": code, "message_fa": messages[code],
            "details": ({"reason_code": reason} if reason else {}), "retryable": False}


def _response(started: float, status: str, error=None, cleanup=0.0, **fields) -> dict:
    return {"status": status, "result": None, "artifacts": [], "stdout": "", "stderr": "",
            "stdout_truncated": False, "stderr_truncated": False, "error": error,
            "cleanup_seconds": cleanup, "elapsed_seconds": monotonic() - started, "image_id": None,
            "objective_evaluations": None, "evaluation_accounting": "unmetered",
            **fields}


def _decode_content(value: str, cap: int) -> bytes:
    content = base64.b64decode(value, validate=True)
    if len(content) > cap:
        raise ValueError("export limit")
    return content


def _validate_png(data: bytes) -> None:
    if len(data) < 33 or data[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR":
        raise ValueError("invalid PNG header")
    width, height = unpack(">II", data[16:24])
    if not width or not height or width * height > 16_777_216:
        raise ValueError("PNG dimensions exceed display limit")


def _decode_export(data: bytes, allowed_aliases=(), *, executable=None) -> dict:
    try:
        export = Export.model_validate_json(data)
    except ValidationError as exc:
        raise ExportContractError(_validation_details(exc)) from None
    materialized = None
    if export.result is not None:
        if set(export.result) == {helper.ERROR_FIELD}:
            details = _helper_details(export.result[helper.ERROR_FIELD], allowed_aliases, executable)
            if export.returncode:
                details["child_exit_code"] = export.returncode
            raise ExportContractError(details)
        if executable is not None:
            if executable["mode"] == "solve":
                details = helper.structured_result_issue(export.result, executable, artifacts=False)
            else:
                fields = {"schema_version", "evaluation"}
                if export.result.keys() != fields or export.result["schema_version"] != helper.VERIFICATION_RESULT:
                    details = helper.issue(("schema_version",), helper.VERIFICATION_RESULT, "object")
                else:
                    details = helper.evaluation_issue(export.result["evaluation"], executable)
            if details:
                raise ExportContractError(details)
            materialized = export.result
        else:
            try:
                materialized = Result.model_validate(export.result).model_dump()
            except ValidationError as exc:
                details = _validation_details(exc)
                if export.returncode:
                    details["child_exit_code"] = export.returncode
                raise ExportContractError(details) from None
    if materialized is not None:
        if len(json.dumps(materialized, allow_nan=False, ensure_ascii=False).encode("utf-8")) > MAX_RESULT:
            raise ValueError("result limit")
    files, seen, remaining = [], set(), MAX_ARTIFACTS_BYTES
    for artifact in export.artifacts:
        path = PurePosixPath(artifact.path)
        if (path.is_absolute() or len(path.parts) == 0 or ".." in path.parts or "\\" in artifact.path
                or path.as_posix() in seen or MEDIA.get(path.suffix.lower()) != artifact.media_type):
            raise ValueError("unsafe artifact metadata")
        seen.add(path.as_posix())
        body = _decode_content(artifact.content_b64, min(remaining, MAX_ARTIFACT))
        if artifact.media_type == "image/png":
            _validate_png(body)
        else:
            body.decode("utf-8")
        files.append({"path": artifact.path, "media_type": artifact.media_type,
                      "title": artifact.title, "content": body})
        remaining -= len(body)
    return {"result": materialized, "artifacts": files, "stdout": _decode_content(
                export.stdout_b64, MAX_LOG).decode("utf-8", errors="replace"),
            "stderr": _decode_content(export.stderr_b64, MAX_LOG).decode("utf-8", errors="replace"),
            "stdout_truncated": export.stdout_truncated, "stderr_truncated": export.stderr_truncated,
            "returncode": export.returncode, "export_errors": export.errors}


def execute(*, code: str, artifacts: dict[str, Path], problem: dict | None, seed: int,
            timeout: float, cancelled, job_id: str, invocation_id: str,
            runtime_binding: str | None = None, artifact_aliases: dict[str, str] | None = None) -> dict:
    started = monotonic()
    try:
        encoded = code.encode("utf-8")
        if not encoded or len(encoded) > MAX_CODE or not math.isfinite(timeout) or timeout <= 0:
            raise ValueError("invalid execution input")
    except (ValueError, UnicodeError):
        return _response(started, "rejected", _error("PYTHON_INPUT_REJECTED"))
    deadline = started + min(timeout, 60)
    name, labels = _ownership(job_id, invocation_id)
    try:
        with tempfile.TemporaryDirectory(prefix="ss-agent-") as invocation:
            temp = Path(invocation)
            config, inputs = temp / "config", temp / "inputs"
            config.mkdir(mode=0o700)
            try:
                driver = _driver(deadline, cancelled)
                server = _server(driver, config, deadline, cancelled)
                if runtime_binding is not None and runtime_binding != server["runtime_binding"]:
                    raise RuntimeUnavailable("DOCKER_DAEMON_CHANGED")
                image = _image(driver, config, server, deadline, cancelled)
                _stage_inputs(inputs, encoded, artifacts, problem, seed, artifact_aliases=artifact_aliases)
            except (ValueError, UnicodeError, OSError):
                return _response(started, "rejected", _error("PYTHON_INPUT_REJECTED"))
            # Never attach to an existing container on the invocation's name.
            # The nonce proves ownership of this create attempt before cleanup.
            attempt_label = "io.solverscout.agent.attempt"
            create_labels = {**labels, attempt_label: secrets.token_hex(16)}
            create = _command(driver.args(config, *_create_args(name, create_labels, inputs, image["image_id"])),
                              deadline - monotonic(), cancelled)
            launch_status = "PYTHON_LAUNCH_FAILED"
            run = create
            container_id = create.stdout.decode("ascii", errors="replace").strip()
            if not create.stop and create.returncode == 0 and CONTAINER_ID.fullmatch(container_id):
                run = _command(driver.args(config, "container", "start", "--attach", container_id),
                               deadline - monotonic(), cancelled, stdout_cap=MAX_MESSAGE)
                launch_status = "PYTHON_EXPORT_INVALID"
            cleanup_started = monotonic()
            runtime_fields = {"image_id": image["image_id"], "image_fingerprint": image["image_fingerprint"],
                              "architecture": server["architecture"]}
            try:
                state = _remove_owned(driver, config, name, create_labels, cleanup_started + 2)
            except RuntimeUnavailable as exc:
                return _response(started, "outcome_unknown", _error("TOOL_OUTCOME_UNKNOWN", exc.reason),
                                 monotonic() - cleanup_started, **runtime_fields)
            cleanup = monotonic() - cleanup_started
            return _finish(started, run, state, launch_status, cleanup, runtime_fields, artifact_aliases or ())
    except RuntimeUnavailable as exc:
        if cancelled():
            return _response(started, "cancelled", _error("PYTHON_CANCELLED"))
        if monotonic() >= deadline:
            return _response(started, "timed_out", _error("PYTHON_TIMEOUT"))
        return _response(started, "rejected", _error("COMPUTE_RUNTIME_UNAVAILABLE", exc.reason))
    except OSError:
        return _response(started, "rejected", _error("COMPUTE_RUNTIME_UNAVAILABLE",
                                                    "DOCKER_LOCAL_STORAGE_UNAVAILABLE"))


def _finish(started, run, state, launch_status, cleanup, runtime_fields, allowed_aliases=()):
    if run.stop in {"cancelled", "timed_out", "output_limit"}:
        code = {"cancelled": "PYTHON_CANCELLED", "timed_out": "PYTHON_TIMEOUT",
                "output_limit": "PYTHON_OUTPUT_LIMIT"}[run.stop]
        status = "failed" if run.stop == "output_limit" else run.stop
        return _response(started, status, _error(code), cleanup, **runtime_fields)
    if state is not None and (state.get("State") or {}).get("OOMKilled"):
        return _response(started, "failed", _error("PYTHON_OUT_OF_MEMORY"), cleanup, **runtime_fields)
    if launch_status == "PYTHON_LAUNCH_FAILED" or run.stop or run.returncode != 0:
        return _response(started, "failed", _error(launch_status), cleanup, **runtime_fields)
    try:
        export = _decode_export(run.stdout, allowed_aliases)
    except (ValueError, TypeError, UnicodeError, binascii.Error, RecursionError) as exc:
        error = _error("PYTHON_EXPORT_INVALID")
        error["details"] = exc.details if isinstance(exc, ExportContractError) else (
            helper.issue(("result.json",), "valid export protocol", "other", "invalid_export"))
        return _response(started, "failed", error, cleanup, **runtime_fields)
    code = None
    if export["returncode"] != 0:
        code = "PYTHON_CHILD_FAILED"
    elif export["result"] is None:
        code = "PYTHON_EXPORT_INVALID"
    elif export["export_errors"] or export["stdout_truncated"] or export["stderr_truncated"]:
        code = "PYTHON_PARTIAL"
    status = ("succeeded" if code is None else "partial" if export["result"] is not None else "failed")
    error = _error(code) if code else None
    if code == "PYTHON_CHILD_FAILED":
        error["details"] = {"child_exit_code": export["returncode"]}
        export["stderr"] = ""
    if code in {"PYTHON_EXPORT_INVALID", "PYTHON_CHILD_FAILED"} and export["result"] is None:
        error["details"] = missing_result_details(export["returncode"])
    return _response(started, status, error, cleanup, **runtime_fields, **export)


def reconcile(*, job_id: str, invocation_id: str, runtime_binding: str | None = None) -> dict:
    """Stop an owned undecided container on its original daemon before any replay."""
    if not runtime_binding:
        return {"status": "outcome_unknown", "error": _error("TOOL_OUTCOME_UNKNOWN", "DOCKER_BINDING_MISSING")}
    try:
        with tempfile.TemporaryDirectory(prefix="ss-docker-reconcile-") as config_dir:
            config = Path(config_dir)
            deadline = monotonic() + 8
            driver = _driver(deadline)
            server = _server(driver, config, deadline)
            if runtime_binding != server["runtime_binding"]:
                raise RuntimeUnavailable("DOCKER_DAEMON_CHANGED")
            name, labels = _ownership(job_id, invocation_id)
            state = _remove_owned(driver, config, name, labels, min(deadline, monotonic() + 2))
    except (RuntimeUnavailable, OSError) as exc:
        reason = exc.reason if isinstance(exc, RuntimeUnavailable) else "DOCKER_LOCAL_STORAGE_UNAVAILABLE"
        return {"status": "outcome_unknown", "error": _error("TOOL_OUTCOME_UNKNOWN", reason)}
    return {"status": "reconciled", "container_found": state is not None,
            "result_recovered": False, "error": None}
