"""Enrich existing capability entries and fingerprint the exact runtime policy."""
from hashlib import sha256
from importlib import import_module
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import platform
import sys

from .compute import runtime_helper
from .compute.docker_runner import READY_LIBRARIES
from .compute.settings import runtime_health
from .storage import digest

LIBRARIES = (*READY_LIBRARIES, "jsonschema", "pypdf")


def registered_dependency_reason(card, environment=None):
    """Check the registered adapter against its pinned, importable host dependency."""
    from .problems import mealpy_solver, scipy_solver

    identity = card["id"]
    if identity in scipy_solver.PARAMETERS:
        library, expected = "scipy", "1.16.3"
        api = (("scipy.optimize", {scipy_solver.LP: "linprog", scipy_solver.MILP: "milp",
                                   scipy_solver.SLSQP: "minimize"}[identity]),)
    elif mealpy_solver.recognizes(identity):
        library, expected = "mealpy", mealpy_solver.MEALPY_VERSION
        api = (("mealpy", "FloatVar"),)
    elif identity == "ortools.routing.tsp_cycle":
        library, expected = "ortools", "9.10.4067"
        api = (("ortools.constraint_solver.pywrapcp", "RoutingModel"),
               ("ortools.constraint_solver.pywrapcp", "RoutingIndexManager"))
    elif identity == "ortools.cp_sat.job_shop":
        library, expected = "ortools", "9.10.4067"
        api = (("ortools.sat.python.cp_model", "CpModel"), ("ortools.sat.python.cp_model", "CpSolver"))
    else:
        return "SOLVER_NOT_REGISTERED"
    try:
        installed = version(library)
    except PackageNotFoundError:
        return "DEPENDENCY_UNAVAILABLE"
    if installed != expected or card.get("version") != installed:
        return "SOLVER_VERSION_MISMATCH"
    frozen = (environment or {}).get("host", {}).get("libraries")
    if frozen is not None and frozen.get(library) != installed:
        return "RUNTIME_ENVIRONMENT_CHANGED"
    try:
        for module, attribute in api:
            if not callable(getattr(import_module(module), attribute, None)):
                return "DEPENDENCY_UNHEALTHY"
    except (ImportError, OSError, RuntimeError, AttributeError, ValueError):
        return "DEPENDENCY_UNHEALTHY"
    return None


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
        elif identity == "ortools.routing.tsp_cycle":
            fields.update(problem_families=["routing.tsp_cycle.v1"], decision_types=["structured_json"],
                          limitations=["one vehicle; closed directed tour; nonnegative integer costs"],
                          verification_support=["registered_checker"], documentation_source_ids=["ortools_docs"],
                          keywords=["مسیر", "دور", "TSP", "routing"])
        elif identity == "ortools.cp_sat.job_shop":
            fields.update(problem_families=["scheduling.job_shop.v1"], decision_types=["structured_json"],
                          limitations=["integer durations; fixed machines; makespan objective"],
                          verification_support=["registered_checker"], documentation_source_ids=["ortools_docs"],
                          keywords=["زمان‌بندی", "ماشین", "job shop", "CP-SAT"])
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
