"""P9 offline products. All numerical outcomes, including verification and ELA samples, are fixtures."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from p_mc_optimizer.agent.problems import mealpy_solver, numeric
from p_mc_optimizer.catalog import CatalogStore, adapter, store as storage
from p_mc_optimizer.catalog.configuration import digest
from p_mc_optimizer.persistence import Repository
from p9_product import run_job
from test_p1_config_identity import DE
from test_p2_configuration_profile import PROBLEM, _sample
from test_p7_adaptive_integration import _verified_worker
from test_p8_catalog_admission import _qualify

ABC = "mealpy:swarm_based.ABC:OriginalABC"
BUDGET = dict(model_calls=12, tool_invocations=15, objective_evaluations=6000, compute_seconds=90,
              per_tool_seconds=30, verification_reserve_seconds=10, active_seconds=600, model_timeout_seconds=5)


def mock_job(tmp_path, monkeypatch, route="A", *, tie=False, short=False):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from qualification_fixtures import base_report
    monkeypatch.setattr(storage, "qualify_configuration", base_report)
    stages = _sample(monkeypatch)
    calls = []

    def fixture_worker(request, **_):
        calls.append(request)
        index = len(calls)
        score = 0.5 if index == 1 and route == "A" and not tie else 0.0
        count = request.evaluation_quota - int(short and index == 1)
        return SimpleNamespace(best=SimpleNamespace(x=[score, 1.0], objective_raw=score),
                               execution_status="completed", error=None,
                               termination_reason="evaluation_budget" if count == request.evaluation_quota else "solver_stop",
                               history_complete=True, history_sha256="b" * 64,
                               successful_evaluations=count, started_evaluations=count)

    def verify(operation, problem, args, *_):
        assert operation == "verify_solution"
        return _verified_worker(problem, args, {(0., 1.): 0.})

    monkeypatch.setattr(mealpy_solver, "run_execution", fixture_worker)
    monkeypatch.setattr(numeric, "_execute_child", verify)
    source = tmp_path / "source"
    store = CatalogStore(Repository(source).path)
    store.discover()
    _qualify(store, *(adapter.resolve_configuration(s).config_id for s in (DE, ABC)))
    catalog = store.list_configurations(limit=None)
    cards = {}
    for key, name in (("DE", DE), ("ABC", ABC)):
        row, = [r for r in catalog["items"] if r["implementation_id"] == name]
        cards[key] = dict(solver_id=name, config_id=row["config_id"], catalog_hash=catalog["catalog_hash"],
                          qualification_sha256=digest(row["qualification"]), certificate_hash=None,
                          parameters={p["name"]: p["value"] for p in row["configuration"]["parameters"]},
                          version=row["configuration"]["library_version"], evaluation_accounting="metered",
                          pilot_500_compatible=row["pilot_500_compatible"])
    problem = dict(PROBLEM, title="مدل عددی", deterministic=True, parameters={}, constraints=[])
    kwargs = dict(problem=problem, seed=1405, route=route, cards=cards)
    report = run_job(tmp_path / "case", source, budget=BUDGET, **kwargs)
    assert bool(stages) == (route == "A")
    assert len(calls) <= (3 if route == "A" else 1)
    return report, kwargs


@pytest.mark.parametrize("route,tie,solver", [("A", False, ABC), ("A", True, DE), ("F-DE", False, DE), ("F-ABC", False, ABC)])
def test_mocked_product(tmp_path, monkeypatch, route, tie, solver):
    report, _ = mock_job(tmp_path, monkeypatch, route, tie=tie)
    assert report["termination_reason"] == "final_answer", report["facts"]["steps"]
    assert report["facts"]["selected"]["run"]["solver_id"] == solver
    assert report["usage"]["known_objective_evaluations"] == 6000
    assert report["usage"]["live_api_attempts"] == 0
    assert json.loads((tmp_path / "case/report.json").read_text()) == report
    assert (tmp_path / "case/report.html").stat().st_size
    if route == "A":
        plans = report["facts"]["execution_trace"]["plans"]
        assert [p["phase"] for p in plans] == ["profile", "comparison", "comparison", "main", "verification"]
        assert [p["quota"] for p in plans[1:4]] == [500, 500, 4499]


def test_incomplete_pilot_never_enters_main(tmp_path, monkeypatch):
    report, _ = mock_job(tmp_path, monkeypatch, short=True)
    trace = report["facts"]["execution_trace"]
    assert all(plan["phase"] != "main" for plan in trace["plans"])
    assert report["usage"]["live_api_attempts"] == 0
    assert (tmp_path / "case/report.json").exists()
    assert report["termination_reason"] != "final_answer"
    failure = json.loads((tmp_path / "case/adapter-error.json").read_text())
    assert failure["code"] == "P7_COMPARISON_INCOMPLETE"


def test_changed_authority_is_rejected_before_sampling(tmp_path, monkeypatch):
    _, kwargs = mock_job(tmp_path, monkeypatch, route="F-DE")
    kwargs["cards"]["DE"]["qualification_sha256"] = "0" * 64
    with pytest.raises(ValueError, match="CATALOG_AUTHORIZATION_CHANGED"):
        run_job(tmp_path / "another", tmp_path / "source", **kwargs, budget=BUDGET)
    with pytest.raises(ValueError, match="P9_OUTPUT_ALREADY_EXISTS"):
        run_job(tmp_path / "case", tmp_path / "source", **kwargs, budget=BUDGET)
