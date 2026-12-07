"""Enrich existing capability entries and fingerprint the exact runtime policy."""
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import platform
import sys

from .compute import runtime_helper
from .compute.docker_runner import READY_LIBRARIES
from .compute.settings import runtime_health
from .storage import digest

LIBRARIES = (*READY_LIBRARIES, "jsonschema", "pypdf")


def _installed_libraries():
    versions = {}
    for name in LIBRARIES:
        try:
            versions[name] = version(name)
        except PackageNotFoundError:
            continue
    return versions


def environment_snapshot(backend, data_dir):
    runtime = runtime_health(backend, data_dir)
    host_libraries = _installed_libraries()
    if backend == "local_process":
        runtime["libraries"] = host_libraries
    host = {
        "interpreter": str(Path(sys.executable).resolve()),
        "environment_prefix": str(Path(sys.prefix).resolve()),
        "python_version": platform.python_version(),
        "libraries": host_libraries,
    }
    helper = {"version": runtime_helper.RUNTIME_HELPER_VERSION,
              "sha256": sha256(Path(runtime_helper.__file__).read_bytes()).hexdigest()}
    return {"fingerprint": digest({"host": host, "runtime": runtime, "helper": helper}),
            "host": host, "runtime": runtime, "helper": helper}


def public_runtime(snapshot):
    return {**snapshot["runtime"], "fingerprint": snapshot["fingerprint"],
            "helper_version": snapshot["helper"]["version"]}


def capability_card(row):
    supports = row.get("supports", {})
    fields = {
        "installed_version": row.get("version"),
        "problem_families": [],
        "decision_types": supports.get("variables", []),
        "objective_support": supports.get("objectives"),
        "constraint_support": supports.get("constraints"),
        "limitations": [],
        "example_id": None,
        "documentation_source_ids": [],
        "verification_support": [],
        "evaluation_accounting": supports.get("evaluation_accounting"),
        "keywords": [],
    }
    identity, kind = row["id"], row["kind"]
    if kind == "registered_solver":
        fields["verification_support"] = ["expression"]
        if identity == "scipy.milp.highs":
            fields.update(problem_families=["linear", "mixed_integer_linear"],
                          limitations=["linear objective and constraints"], example_id="D02",
                          documentation_source_ids=["scipy_docs"], keywords=["صحیح", "خطی", "مقید", "MILP"])
        elif identity == "scipy.linprog.highs":
            fields.update(problem_families=["linear"], limitations=["continuous linear programs"],
                          documentation_source_ids=["scipy_docs"], keywords=["خطی", "پیوسته", "linear programming"])
        elif identity == "scipy.minimize.slsqp":
            fields.update(problem_families=["smooth_nonlinear"], limitations=["continuous differentiable problems"],
                          documentation_source_ids=["scipy_docs"], keywords=["نامقید", "غیرخطی", "پیوسته", "SLSQP"])
        else:
            fields.update(problem_families=["bounded_continuous"], limitations=["finite bounds", "no constraints"],
                          documentation_source_ids=["mealpy_docs"], keywords=["متاهیوریستیک", "کراندار", "metaheuristic"])
    elif kind == "python_library":
        keywords = {
            "scipy": ["خطی", "غیرخطی", "صحیح", "solver", "optimization"],
            "numpy": ["آرایه", "عددی", "array", "numerical"],
            "pandas": ["جدول", "داده", "table", "CSV"],
            "ortools": ["مسیر", "زمان‌بندی", "routing", "scheduling"],
            "jsonschema": ["ساخت‌یافته", "اعتبارسنجی", "structured", "schema"],
            "pypdf": ["سند", "متن", "document", "PDF"],
            "mealpy": ["متاهیوریستیک", "metaheuristic"],
            "pymoo": ["بهینه‌سازی", "optimization"],
        }
        source_ids = {"scipy": "scipy_docs", "mealpy": "mealpy_docs",
                      "pymoo": "pymoo_docs", "ortools": "ortools_docs"}
        fields["keywords"] = keywords.get(identity, [])
        if identity in source_ids:
            fields["documentation_source_ids"] = [source_ids[identity]]
        if identity == "ortools":
            fields.update(problem_families=["routing", "scheduling"], decision_types=["integer", "structured_json"],
                          limitations=["optional dependency", "library result requires separate verification"],
                          example_id="examples/agent/ortools_smoke.py")
    elif identity == "run_python" and supports.get("executable_problem"):
        fields.update(decision_types=["numeric", "structured_json"], objective_support=1,
                      constraint_support=["numeric", "predicate"], example_id="D06",
                      verification_support=["expression", "generated_evaluator", "registered_checker"],
                      evaluation_accounting="code_dependent", keywords=["محاسبه", "اجرایی", "Python"])
    elif identity == "run_python":
        fields.update(decision_types=["numeric"], example_id="D03",
                      limitations=["structured executable problem requires local_process"],
                      verification_support=["expression"], evaluation_accounting="code_dependent",
                      keywords=["محاسبه", "Python"])
    elif identity == "read_source":
        fields.update(example_id="D04", limitations=["saved snapshots only", "PDF without OCR"],
                      keywords=["منبع", "سند", "متن", "source", "PDF"])
    elif identity == "read_data":
        fields.update(example_id="D03", keywords=["فایل", "داده", "input", "CSV"])
    return {**row, **fields}
