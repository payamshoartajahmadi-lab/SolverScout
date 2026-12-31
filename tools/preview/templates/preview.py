"""Distribution helper for the 2.3.0 beta 3 preview. Product code is under app/."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
APP = ROOT / "app"
ENV = ROOT / ".venv"
PYTHON = ENV / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
# Beta 2 already preferred the Beta 1 database, even if both folders existed.
PREVIOUS = [Path.home() / f"SolverScout-2.3.0-beta.{n}-Data" for n in (1, 2)]
DEFAULT_DATA = next((folder for folder in PREVIOUS if folder.is_dir()),
                    Path.home() / "SolverScout-2.3.0-beta.3-Data")
BUILD = "__RELEASE_SHA_40__"
READY = ENV / ".preview-build"


def run(*args):
    subprocess.run([str(PYTHON), *args], cwd=APP, check=True)


def main():
    parser = argparse.ArgumentParser(description="SolverScout 2.3.0 Beta 3")
    parser.add_argument("command", nargs="?", choices=("start", "stop", "doctor", "prepare-demo"), default="start")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--data-dir", type=Path, default=DEFAULT_DATA,
                        help="Override the local data folder on each invocation.")
    parser.add_argument("--qualification-budget", type=int,
                        help="prepare-demo only, 1 to 100000 evaluations. Default: 100000.")
    args = parser.parse_args()
    if args.qualification_budget is not None and (
        args.command != "prepare-demo" or not 1 <= args.qualification_budget <= 100000
    ):
        parser.error("--qualification-budget requires prepare-demo and a value from 1 to 100000")
    data = args.data_dir.expanduser().resolve()
    settings = ["--data-dir", str(data), "--config", str(ROOT / "preview-ports.json")]
    if args.command == "stop":
        if PYTHON.is_file():
            run("-m", "p_mc_optimizer", "stop", *settings)
        else:
            print("No preview environment in this folder.")
        return
    if sys.version_info[:2] != (3, 12):
        raise SystemExit("Use Python 3.12: python3.12 preview.py or py -3.12 preview.py")
    manifest = json.loads((APP / "MANIFEST.json").read_text(encoding="utf-8"))
    if manifest["commit"] != BUILD:
        raise SystemExit("Unexpected build. Extract a fresh copy of the preview ZIP.")
    for item in manifest["files"]:
        path = APP / item["path"]
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != item["sha256"]:
            raise SystemExit("Missing or modified file: " + item["path"])
    print("SolverScout 2.3.0 Beta 3  |  " + BUILD[:12], flush=True)
    print("Data:", data, flush=True)
    if not (PYTHON.is_file() and READY.is_file() and READY.read_text().strip() == BUILD):
        print("First run: installing locked dependencies in a dedicated environment...", flush=True)
        subprocess.run([sys.executable, "-m", "venv", str(ENV)], check=True)
        run("-m", "pip", "--disable-pip-version-check", "install", "-r", "requirements.lock")
        run("-m", "pip", "--disable-pip-version-check", "install", "--no-deps", "-e", ".")
        run("-m", "pip", "check")
        print("Preparing the local font cache before starting services...", flush=True)
        run("-c", "import matplotlib.font_manager")
        READY.write_text(BUILD, encoding="ascii")
    if args.command == "start" and args.no_browser:
        settings.append("--no-browser")
    if args.command == "prepare-demo":
        if args.qualification_budget is not None:
            settings.extend(["--qualification-budget", str(args.qualification_budget)])
        print("Local catalog qualification only. No official source download requested. "
              "DEMO_SOURCES_NOT_READY (exit 4) concerns the source library. "
              "Check methods, prepared_count and charged_evaluations separately.", flush=True)
    run("-m", "p_mc_optimizer", args.command, *settings)


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        raise SystemExit(error.returncode)
