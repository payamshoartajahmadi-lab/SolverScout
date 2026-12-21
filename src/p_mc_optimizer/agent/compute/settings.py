"""The local user chooses the Python runner once per application data directory."""
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Literal

from pydantic import BaseModel, ConfigDict

from p_mc_optimizer.application.errors import ApiError

PythonBackend = Literal["docker", "local_process"]


class ComputeSettings(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    backend: PythonBackend


def load_compute_settings(data_dir: Path) -> ComputeSettings:
    path = data_dir / "agent-compute.json"
    try:
        with path.open("rb") as stream:
            return ComputeSettings.model_validate_json(stream.read(1025))
    except FileNotFoundError:
        # Jobs created before local_process keep their Docker execution policy.
        return ComputeSettings(backend="docker")
    except (OSError, ValueError):
        raise ApiError(409, "INVALID_COMPUTE_SETTINGS", "تنظیمات اجرای Python قابل خواندن نیست.") from None


def save_compute_settings(data_dir: Path, settings: ComputeSettings) -> None:
    data_dir.mkdir(parents=True, exist_ok=True)
    temporary = None
    try:
        with NamedTemporaryFile(dir=data_dir, prefix=".agent-compute-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(settings.model_dump_json().encode("utf-8"))
        temporary.replace(data_dir / "agent-compute.json")
    except OSError:
        raise ApiError(409, "COMPUTE_SETTINGS_WRITE_FAILED", "ذخیرهٔ تنظیمات اجرای Python ممکن نشد.") from None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def runner_for(backend: PythonBackend):
    if backend == "local_process":
        from . import local_runner
        return local_runner
    if backend == "docker":
        from . import docker_runner
        return docker_runner
    raise ValueError("Invalid Python backend")


def runtime_health(backend: PythonBackend, data_dir: Path) -> dict:
    runner = runner_for(backend)
    info = runner.health(data_dir) if backend == "local_process" else runner.health()
    return {**info, "backend": backend}
