"""Build the P9 synthetic campaign without invoking a solver, evaluator or provider."""
import hashlib
from importlib.metadata import version
import json
from pathlib import Path
import platform
import sqlite3
import subprocess
import tempfile

from p_mc_optimizer.agent import adaptive_execution as p7, configuration_profile as p2, routing
from p_mc_optimizer.agent.capabilities import capability_card
from p_mc_optimizer.agent.contracts import Budget
from p_mc_optimizer.agent.problems import AgentProblem, mealpy_solver
from p_mc_optimizer.catalog.budget_policy import numeric_runtime_fingerprint
from p_mc_optimizer.catalog.configuration import digest
from p_mc_optimizer.catalog.store import CatalogStore
from p_mc_optimizer.problems.registry import freeze_problem
from p_mc_optimizer.selection.policies import derive_seed

ROOT = Path(__file__).resolve().parents[1]
P8 = ROOT / "docs/product/evidence/p8_catalog"
BASE = "c0a6b5119851585a4a535ebe323f95c7ce7edc10"
KIND = "local_synthetic_functions"
FIXTURE = "simulated_contracts"
ROUTES = ("F-DE", "F-ABC", "A")
SEEDS = (1405, 1406, 1407)
METHODS = {"DE": "mealpy:evolutionary_based.DE:OriginalDE", "ABC": "mealpy:swarm_based.ABC:OriginalABC"}
BUDGET = dict(objective_evaluations=6000, compute_seconds=90, active_seconds=600, model_calls=12,
              tool_invocations=15, per_tool_seconds=30, verification_reserve_seconds=10, model_timeout_seconds=5)
LIMITS = dict(jobs=63, objective_evaluations=378000, solver_runs=105, profiles=21,
              verifications=63, qualification_fe=0, live_api_calls=0)
PROBLEMS = (
    ("Sphere", -5.12, 5.12, "x**2+y**2"),
    ("Rosenbrock", -5., 10., "100*(y-x**2)**2+(1-x)**2"),
    ("Rastrigin", -5.12, 5.12, "20+x**2-10*cos(2*pi*x)+y**2-10*cos(2*pi*y)"),
    ("Ackley", -32.768, 32.768,
     "-20*exp(-0.2*sqrt((x**2+y**2)/2))-exp((cos(2*pi*x)+cos(2*pi*y))/2)+20+e"),
    ("Schwefel 2.26", -500., 500., "2*418.9829-x*sin(sqrt(abs(x)))-y*sin(sqrt(abs(y)))"),
    ("Griewank", -600., 600., "1+(x**2+y**2)/4000-cos(x)*cos(y/sqrt(2))"),
    ("Shifted Rastrigin", -5.12, 5.12,
     "20+(x-1.25)**2-10*cos(2*pi*(x-1.25))+(y+0.75)**2-10*cos(2*pi*(y+0.75))"),
)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def read(path):
    return json.loads(Path(path).read_bytes())


def write(path, data):
    Path(path).write_text(json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n",
                          encoding="utf-8")


def git(*args):
    return subprocess.check_output(["git", *args], cwd=ROOT, text=True).strip()


def code_check(commit):
    # A docs-only follow-up commit can publish a frozen plan without a self-referential SHA.
    require(git("rev-parse", "--verify", commit + "^{commit}") == commit, "UNKNOWN_COMMIT")
    require(git("merge-base", BASE, commit) == BASE, "P8_BASE_CHANGED")
    require(git("merge-base", commit, "HEAD") == commit, "CODE_NOT_IN_CHECKOUT")
    paths = ["src", "tests", "scripts", "pyproject.toml", "requirements*.lock", "docs/product/evidence/p8_catalog"]
    require(not git("diff", "--name-only", commit, "--", *paths)
            and not git("ls-files", "-o", "--exclude-standard", "--", *paths), "CODE_CHANGED")


def formulation(n):
    _, lo, hi, expression = PROBLEMS[n-1]
    return {"title": "مدل عددی", "deterministic": True, "constraints": [], "parameters": {},
            "variables": [{"name": v, "type": "real", "lower": lo, "upper": hi} for v in ("x", "y")],
            "objectives": [{"name": "f", "sense": "minimize", "expression": expression}]}


def environment():
    return {"python": platform.python_version(), "numeric": numeric_runtime_fingerprint(),
            "packages": {name: version(name) for name in
                         ("numpy", "scipy", "mealpy", "pydantic", "fastapi", "httpx", "pytest")},
            "backend": "local_process", "threads": 1}


def inventory(source):
    """Use a throwaway SQLite copy. The P8 campaign is never resumed."""
    public = read(P8 / "numeric-summary.json")
    require(public["p8_14"] == "PASS", "P8_REQUIRED")
    with tempfile.TemporaryDirectory() as work:
        path = Path(work) / "state.sqlite3"
        with sqlite3.connect((source / path.name).resolve().as_uri() + "?mode=ro", uri=True) as db:
            with sqlite3.connect(path) as dest:
                db.backup(dest)
        store = CatalogStore(path)
        snapshot, defaults = store.read_execution_catalog()
        require(snapshot.catalog_hash == public["catalog_hash"], "CATALOG_CHANGED")
        require(len(snapshot.cards) == public["configurations"], "INVENTORY_CHANGED")
        entries = mealpy_solver.capabilities(None, Path(work))
        candidates = [capability_card(c) for c in entries if c.get("config_id") and c["id"] in METHODS.values()]
        cards = {}
        for label, method in METHODS.items():
            items = [c for c in candidates if c["id"] == method and c["available"]]
            require(len(items) == 1, "UNEXPECTED_CONFIGURATION_SET_" + label)
            card = items[0]
            key = card["config_id"]
            require(card["configuration_status"] == "qualified" and card["pilot_500_compatible"] is True
                    and card["is_default"] and defaults[method] == key, "UNQUALIFIED_" + label)
            entry = snapshot.get(method, key)
            require(digest(entry.qualified_report.model_dump(mode="json")) == card["qualification_sha256"],
                    "QUALIFICATION_CHANGED")
            cards[label] = {"solver_id": method, **{k: card[k] for k in (
                "config_id", "catalog_hash", "qualification_sha256", "certificate_hash",
                "parameters", "version", "evaluation_accounting", "pilot_500_compatible")}}
        return cards, candidates, store.qualification_ledger()["revision"]


def preflight(cards, items):
    """Compile and route all input expressions. No profile samples are collected here."""
    Budget.model_validate(BUDGET)
    require(p2.PROFILE_FE == 500 and 500+2*500+4499+1 == 5999+1 == BUDGET["objective_evaluations"],
            "FE_SPLIT_CHANGED")
    problems = {}
    for i, (name, _, _, _) in enumerate(PROBLEMS, 1):
        key = f"T{i:02d}"
        raw = formulation(i)
        model = AgentProblem.model_validate(raw)
        revision = freeze_problem(mealpy_solver.compatible_problem_input(model))
        route = routing.route_capabilities(raw, items, hard_fe=6000, remaining_seconds=90)
        facts = route["evidence"]
        require(facts["bounded_catalog_compatible"] and facts["variable_type_counts"] == {"real": 2}
                and facts["deterministic"] and not facts["constraint_count"], "P7_SCOPE_" + key)
        for card in cards.values():
            chosen = routing.dispatch_option(route, card["solver_id"], card["config_id"], allow_default=False)
            require(chosen["evaluation_accounting"] == "metered" and p7._minimum(chosen) <= 500
                    and chosen["pilot_500_compatible"] and chosen["catalog_hash"] == card["catalog_hash"],
                    "PILOT_INCOMPATIBLE_" + key)
        problems[key] = {"name": name, "family": "Rastrigin" if i == 7 else name, "model": raw,
                         "model_hash": digest(raw), "math_hash": revision.problem_math_hash,
                         "routing_family": route["family"]}
    return problems


def schedule(spec):
    key = digest(spec)
    rows = []
    for i, (task, problem) in enumerate(sorted(spec["problems"].items())):
        for j, seed in enumerate(spec["base_seeds"]):
            offset = (i+j) % 3
            for route in ROUTES[offset:] + ROUTES[:offset]:
                stages = {"main": seed}
                if route == "A":
                    stages.update({k: derive_seed(seed, problem["math_hash"], k) for k in ("preflight", "profile")})
                    stages.update(pilot_1=seed, pilot_2=seed)
                rows.append(dict(row_id=digest([key, task, seed, route]), task=task, seed=seed, route=route,
                                 stage_seeds=stages, model_hash=problem["model_hash"], ordinal=len(rows)+1))
    return rows


def build(source, reference_hash, commit):
    code_check(commit)
    require(len(reference_hash) == 64 and all(c in "0123456789abcdef" for c in reference_hash), "REFERENCE_DIGEST")
    cards, items, ledger_revision = inventory(source)
    problems = preflight(cards, items)
    spec = dict(schema="p9.plan.v1", data_kind=KIND, p8_base=BASE, code_sha=commit, environment=environment(),
                reference_sha256=reference_hash, catalog_hash=cards["DE"]["catalog_hash"],
                p8_ledger_revision=ledger_revision, cards=cards, problems=problems, base_seeds=list(SEEDS),
                policy={"routing": routing.POLICY_VERSION, "configuration_A": p2.POLICY,
                        "execution_A": p7.POLICY["policy_id"], "adaptive_sha256": p7.POLICY_SHA256,
                        "selector": "off_or_observe", "selector_sha256": p7.SELECTOR_SHA256,
                        "p4_observed": "BLOCKED", "provider": "scripted_mock", "refinement": False,
                        "winner": ["verified_full_pilot_reported_value", "solver_id", "config_id"],
                        "de_population_options": [30, 40], "de_authorized": [cards["DE"]["config_id"]],
                        "unqualified_proposal": "P2 retains authorized default; report proposal and effective ID"},
                stages={"F-DE": {"main": 5999, "check": 1}, "F-ABC": {"main": 5999, "check": 1},
                        "A": {"preflight": 8, "profile": 492, "DE": 500, "ABC": 500, "main": 4499, "check": 1}},
                stage_seconds={"profile_including_preflight": 30, "per_pilot": 10, "main": 30},
                per_job=BUDGET, limits=LIMITS, dispatch_order="cyclic by task + seed index, F-DE F-ABC A",
                metric={"formula": "(f_verified-f_ref)/max(1,abs(f_ref))", "delta": "A-F",
                        "tie_abs": 1e-8, "negative_gap_tolerance": 1e-10,
                        "aggregation": "per-task median per fixed comparator; incomplete pairs retained"},
                failure={"known_cost": "terminal, no repeat", "unknown_cost": "stop, never reuse reservation",
                         "drift_or_limit_or_reference_error": "stop", "carryover": False})
    rows = schedule(spec)
    require(len({r["row_id"] for r in rows}) == LIMITS["jobs"] and
            len(rows)*BUDGET["objective_evaluations"] == LIMITS["objective_evaluations"], "SCHEDULE_MISMATCH")
    return {"spec": spec, "spec_sha256": digest(spec), "rows": rows}


def verify_plan(plan, source):
    spec = plan["spec"]
    require(plan == build(source, spec["reference_sha256"], spec["code_sha"]), "FROZEN_PLAN_CHANGED")
