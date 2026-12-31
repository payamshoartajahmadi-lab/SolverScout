"""Wrap a clean checkout's core package with the offline Persian preview and launcher.

From a clean repo with its dependencies installed, run
    python tools/preview/build.py /path/to/output
Choose an output directory outside the repository.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
sys.path.insert(0, str(ROOT / "src"))

from p_mc_optimizer.release import build_zip

NAME = "SolverScout-2.3.0-beta.3"
TEMPLATES = (
    "preview.py", "preview-ports.json", "START_HERE_FA.html", "FEEDBACK_FA.txt",
    "samples/01-linear.txt", "samples/02-integer.txt", "samples/03-assignment.txt",
    "samples/04-smooth.txt", "samples/05-adaptive.txt", "samples/assignment_costs.csv",
)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def build(output: Path) -> Path:
    output = output.resolve()
    require(not output.is_relative_to(ROOT), "Use an external directory")
    require(not subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT), "Dirty checkout")
    commit = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    files = {}
    with ZipFile(build_zip(ROOT, output / "checks" / "core")) as app:
        manifest = json.loads(app.read("MANIFEST.json"))
        require(manifest["commit"] == commit and manifest["version"] == "2.3.0b3", "Wrong build")
        for item in manifest["files"]:
            name = item["path"]
            data = app.read(name)
            require(item["size"] == len(data) and sha(data) == item["sha256"], name)
            files["app/" + name] = data
        require(len(files) + 1 == len(app.namelist()), "Unexpected package members")
        files["app/MANIFEST.json"] = app.read("MANIFEST.json")
    for name in TEMPLATES:
        data = (HERE / "templates" / name).read_bytes()
        for width in (40, 12, 7):
            data = data.replace(f"__RELEASE_SHA_{width}__".encode(), commit[:width].encode())
        require(b"__RELEASE_SHA" not in data, name)
        files[name] = data
    compile(files["preview.py"], "preview.py", "exec")
    require(commit.encode() in files["preview.py"], "Missing preview version pin")
    for name, source in json.loads((HERE / "reports.json").read_bytes()).items():
        path = (ROOT / source).resolve()
        require(path.is_relative_to(ROOT / "docs/product/evidence"), "Invalid report path")
        files["reports/" + name] = path.read_bytes()
    for href in re.findall('href="([^"]+)"', files["START_HERE_FA.html"].decode()):
        require(href.startswith(("#", "http://127.0.0.1:")) or href in files, href)
    for name in files:
        path = PurePosixPath(name)
        require(str(path) == name and not path.is_absolute() and "\\" not in name and ":" not in name
                and not {"..", ".git", ".venv", "__pycache__", ".env"} & set(path.parts)
                and path.suffix.lower() not in {".sqlite", ".sqlite3", ".db", ".key", ".pem", ".pyc"}, name)
    files["SHA256SUMS"] = "".join(f"{sha(files[k])}  {k}\n" for k in sorted(files)).encode()
    dest = output / (NAME + ".zip")
    with ZipFile(dest, "w") as archive:
        for name, data in sorted(files.items()):
            info = ZipInfo(NAME + "/" + name, (2026, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = (0o100755 if name.endswith(".sh") else 0o100644) << 16
            archive.writestr(info, data, compress_type=ZIP_DEFLATED, compresslevel=8)
    with ZipFile(dest) as archive:
        require(archive.testzip() is None and len(archive.namelist()) == len(files), "Bad ZIP")
    dest.with_suffix(".zip.sha256").write_bytes(f"{sha(dest.read_bytes())}  {dest.name}\n".encode())
    return dest


if __name__ == "__main__":
    print(build(Path(sys.argv[1])))
