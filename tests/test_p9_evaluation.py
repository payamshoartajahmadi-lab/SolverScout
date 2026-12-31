"""P9 control plane and reporting tests. Never call a live provider or a numerical worker."""
from copy import deepcopy
import json
from pathlib import Path
import socket
from types import SimpleNamespace

import pytest

from p_mc_optimizer.agent.problems import numeric, scipy_solver, structured_solver
from p_mc_optimizer.agent.problems.expressions import Expression
from scripts import p9_plan as p, p9_analysis as analysis, p9_evaluation as cli
from scripts.p9_ledger import Ledger, adjudicate, allocation, inputs, usage


def forbidden(*args, **kwargs):
    pytest.fail("unexpected worker, network, or numerical evaluation")


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(socket, "create_connection", forbidden)
    monkeypatch.setattr(socket.socket, "connect", forbidden)
    monkeypatch.setattr(Expression, "evaluate", forbidden)


def synthetic(monkeypatch):
    labels = {"DE": {"catalog_hash": "d"*64, "config_id": "DE30"}, "ABC": {"config_id": "ABC"}}
    def fake_problems(*_):
        return {f"T{i:02d}": dict(model=p.formulation(i), model_hash=p.digest(p.formulation(i)),
                        math_hash=p.digest(i)) for i in range(1, 8)}
    monkeypatch.setattr(p, "code_check", lambda sha: p.require(sha == "a"*40, "CODE_CHANGED"))
    monkeypatch.setattr(p, "inventory", lambda *_: (deepcopy(labels), [], 1))
    monkeypatch.setattr(p, "preflight", fake_problems)
    return p.build(None, "f"*64, "a"*40)


def test_p9_01_preview_and_no_execution(monkeypatch, tmp_path):
    plan = synthetic(monkeypatch)
    monkeypatch.setattr(cli, "dispatch", forbidden)
    stamp = cli.preview(None, "f"*64, "a"*40, tmp_path)
    assert p.read(tmp_path / "plan.json") == plan
    assert len({r["row_id"] for r in plan["rows"]}) == 63
    assert {k: sum(allocation(r)[k] for r in plan["rows"]) for k in p.LIMITS} == p.LIMITS
    assert [r["route"] for r in plan["rows"][:9]] == [
        "F-DE", "F-ABC", "A", "F-ABC", "A", "F-DE", "A", "F-DE", "F-ABC"]
    assert cli.replay(tmp_path / "plan.json", stamp, tmp_path, tmp_path / "out") == p.digest(
        p.read(tmp_path / "analysis-hashes.json"))
    summary = p.read(tmp_path / "summary.json")
    assert summary["counts"] == {"NOT_RUN": 63} and summary["known_fe"] == 0
    assert not (tmp_path / "usage.jsonl").read_bytes() and summary["p9_10"] == "NOT_RUN"


def test_p9_02_recomputed_plan_or_approval_drift(tmp_path, monkeypatch):
    plan = synthetic(monkeypatch)
    for mutate in (lambda s: s["cards"]["DE"].update(config_id="DE40"),
                   lambda s: s.update(code_sha="b"*40), lambda s: s.update(catalog_hash="a"*64),
                   lambda s: s["per_job"].update(compute_seconds=91), lambda s: s["environment"].clear(),
                   lambda s: s["policy"].update(selector="active")):
        wrong = deepcopy(plan)
        mutate(wrong["spec"])
        wrong.update(spec_sha256=p.digest(wrong["spec"]), rows=p.schedule(wrong["spec"]))
        with pytest.raises(ValueError):
            p.verify_plan(wrong, None)
    file = tmp_path / "plan.json"
    p.write(file, plan)
    for digest, cap in [("bad", 378000), (p.sha(file), 378001)]:
        with pytest.raises(ValueError, match="APPROVAL_MISMATCH"):
            cli.authorize(file, digest, cap, tmp_path, tmp_path, tmp_path)
    with pytest.raises(ValueError, match="REFERENCE_EXPOSED"):
        cli.authorize(file, p.sha(file), 378000, tmp_path, tmp_path / "oracle", tmp_path)


def test_p9_03_worker_allowlist_and_equal_inputs(monkeypatch, tmp_path):
    plan = synthetic(monkeypatch)
    received = []
    def capture(cmd, **kw):
        assert kw["shell"] is False and "PRIVATE_TOKEN" not in kw["env"]
        data = json.loads(kw["input"])
        assert set(data) == {"problem", "seed", "route", "cards", "budget", "source", "folder"}
        assert not any(v in str(data) for v in ("reference", "T01", "Sphere", "report.json", "oracle"))
        received.append(data["problem"])
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(cli.subprocess, "run", capture)
    monkeypatch.setenv("PRIVATE_TOKEN", "dummy")
    for row in plan["rows"]:
        folder = tmp_path / p.digest(row)
        folder.mkdir()
        cli.dispatch(plan["spec"], row, tmp_path / "source", folder)
    assert len(received) == 63
    for i in range(0, 63, 3):
        assert received[i] == received[i+1] == received[i+2]


@pytest.mark.parametrize("kind,family,expected", [("real", "linear", scipy_solver.LP),
                     ("integer", "mixed_integer_linear", scipy_solver.MILP), ("csv", "assignment", scipy_solver.MILP)])
def test_p9_04_ordinary_product_routes(kind, family, expected):
    if kind == "csv":
        csv = p.ROOT / "tests/fixtures/agent_acceptance/assignment_costs.csv"
        model, binding = structured_solver.build_assignment_problem(csv, "input_ref", {
            "schema_version": structured_solver.ASSIGNMENT_SCHEMA, "title": "تخصیص", "artifact_ref": "input_1",
            "row_id_column": "worker", "row_entity": "worker", "column_entity": "job", "cost_unit": "unit",
            "sense": "minimize", "one_to_one": True})
        problem = {"problem": model, "assignment_binding": binding}
    else:
        integer = kind == "integer"
        problem = dict(variables=[dict(name=v, type=kind, lower=0, upper=8) for v in ("x", "y")],
             objectives=[dict(name="profit", sense="maximize", expression="30*x+50*y" if integer else "3*x+2*y")],
             constraints=[dict(name=f"cap{i}", lhs=expr, relation="le", rhs="8" if integer else "4")
                          for i, expr in enumerate(("2*x+y", "x+3*y") if integer else ("x+y",))])
    cards = [p.capability_card(c) for c in numeric.capabilities(include_catalog=False)]
    cards.extend(dict(id=method, kind="registered_solver", version=p.mealpy_solver.MEALPY_VERSION,
                      configuration_status="qualified", config_id=p.digest(method), catalog_hash="a"*64,
                      certificate_hash="b"*64, available=True, evaluation_accounting="metered")
                 for method in p.METHODS.values())
    positive = p.routing.route_capabilities(p.formulation(1), cards)
    assert set(p.METHODS.values()) <= {r["solver_id"] for r in positive["eligible"]}
    route = p.routing.route_capabilities(problem, cards)
    assert route["family"] == family and route["recommended"]["solver_id"] == expected
    assert not any(c["solver_id"] in p.METHODS.values() for c in route["eligible"])
    assert problem not in [p.formulation(i) for i in range(1, 8)]


def test_p9_06_interruption_is_never_an_empty_budget(monkeypatch, tmp_path):
    plan = synthetic(monkeypatch)
    (tmp_path / "usage.jsonl").touch()
    def load():
        return Ledger(plan, "freeze", tmp_path)
    first, second = plan["rows"][:2]
    book = load()
    book.reserve(first, "one")
    book = load()
    assert book.spent["objective_evaluations"] == 6000
    assert book.display()[first["row_id"]]["known_fe"] is None
    assert analysis.tables(plan, book.display())[2]["unknown_cost_rows"] == 1
    with pytest.raises(ValueError):
        book.reserve(second, "one")
    with pytest.raises(ValueError):
        book.append("resume", decision="never allow unsettled consumption")
    book.append("settle", row_id=first["row_id"], result=dict(status="FAIL", reason="solver_stop",
                known_fe=700, job_id="only", checkout="one"))
    book = load()
    assert analysis.tables(plan, book.display())[2]["known_fe"] == 700
    with pytest.raises(ValueError):
        book.reserve(first, "one")
    book.append("resume", decision="resume after crash with known settlement")
    book.reserve(second, "one")
    assert load().spent["objective_evaluations"] == 12000
    with pytest.raises(ValueError):
        Ledger(plan, "altered", tmp_path)
    book.path.write_bytes(book.path.read_bytes()[:-3])
    with pytest.raises(ValueError, match="TRUNCATED"):
        load()


def test_p9_08_paired_fixture():
    metric = {"negative_gap_tolerance": 1e-10}
    rows = [dict(adaptive_gap=analysis.gap(a, 0, metric), fixed_gap=analysis.gap(f, 0, metric) if f else None)
            for a, f in zip([1, 2, 3, 5], [2, 2, 1, None])]
    assert analysis.compare(rows, 1e-8) == dict(planned=4, complete=3, median_delta=0, win=1, tie=1, loss=1, incomplete=1)
    assert [r["delta"] for r in rows] == [-1, 0, 2, None]
    assert analysis.gap(-1e-11, 0, metric) == -1e-11 and analysis.gap(4, 2, metric) == 1
    with pytest.raises(ValueError, match="REFERENCE_INCONSISTENT"):
        analysis.gap(-1e-7, 0, metric)
    assert analysis.compare([dict(adaptive_gap=1e-8, fixed_gap=0)], 1e-8)["tie"] == 1


def test_p9_09_never_pool_real_and_simulated(monkeypatch):
    plan = synthetic(monkeypatch)
    rowid = plan["rows"][0]["row_id"]
    assert plan["spec"]["policy"]["selector"] == "off_or_observe"
    for data in (dict(status="PASS", data_kind=p.FIXTURE, gap=0), dict(status="FAIL", gap=0)):
        with pytest.raises(ValueError):
            analysis.tables(plan, {rowid: data})
    plan["spec"]["data_kind"] = "observed_research"
    with pytest.raises(ValueError, match="UNSUPPORTED_DATA"):
        analysis.tables(plan, {})


def test_p9_06_07_11_saved_report_only(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parent / "agent"))
    from test_p9_product import mock_job
    report, kw = mock_job(tmp_path, monkeypatch, route="F-DE")
    plan = synthetic(monkeypatch)
    ref = tmp_path / "private"
    p.write(ref, dict(schema="p9.references.v1", entries={
        k: dict(point=[0, 0], value=0) for k in plan["spec"]["problems"]}))
    spec = plan["spec"]
    spec.update(cards=kw["cards"], data_kind=p.FIXTURE, reference_sha256=p.sha(ref))
    spec["problems"]["T01"].update(model=kw["problem"], model_hash=p.digest(kw["problem"]))
    plan.update(spec_sha256=p.digest(spec), rows=p.schedule(spec))
    plan_path = tmp_path / "plan.json"
    p.write(plan_path, plan)
    row = plan["rows"][0]
    assert inputs(spec, row) == kw
    stamp = p.sha(plan_path)
    (tmp_path / "usage.jsonl").touch()
    book = Ledger(plan, stamp, tmp_path)
    checkout = report["facts"]["identity"]["code_sha"]
    book.reserve(row, checkout)
    folder = book.folder(row)
    (tmp_path / "case").rename(folder)
    result = adjudicate(spec, row, folder, ref, checkout, 5)
    assert result["status"] == "PASS" and result["gap"] == 0
    book.append("settle", row_id=row["row_id"], result=result)
    original = analysis.export(plan, book.display(), tmp_path)
    monkeypatch.setattr(cli, "dispatch", forbidden)
    monkeypatch.setattr(cli, "worker", forbidden)
    assert cli.replay(plan_path, stamp, tmp_path, tmp_path / "copy", ref) == original
    assert p.read(tmp_path / "copy/summary.json")["p9_10"] == "NOT_RUN"
    for key, value in (("reserved_compute_seconds", 1), ("evaluation_coverage", "unknown"),
                       ("live_api_attempts", 1), ("known_objective_evaluations", 6001), ("active_seconds", 601)):
        changed = deepcopy(report)
        changed["usage"][key] = value
        with pytest.raises(ValueError):
            usage(changed, row, spec["per_job"])
    decision = report["facts"]["selector_decision"]["decisions"][0]
    decision["applied"] = True
    p.write(folder / "report.json", report)
    with pytest.raises(ValueError, match="SELECTOR_ACTIVE"):
        adjudicate(spec, row, folder, ref, checkout, 5)
    decision["applied"] = False
    report["facts"]["selected"]["verification_ref"] = "wrong"
    p.write(folder / "report.json", report)
    assert adjudicate(spec, row, folder, ref, checkout, 5)["status"] == "FAIL"
    with pytest.raises(ValueError, match="REPORT_CHANGED"):
        book.audit(ref)


def test_p9_06_dispatch_guard_on_worker_loss(tmp_path, monkeypatch):
    plan = synthetic(monkeypatch)
    plan_path = tmp_path / "plan.json"
    oracle = tmp_path / "analyst"
    oracle.write_bytes(b"fixture")
    plan["spec"]["reference_sha256"] = p.sha(oracle)
    plan.update(spec_sha256=p.digest(plan["spec"]), rows=p.schedule(plan["spec"]))
    p.write(plan_path, plan)
    stamp = p.sha(plan_path)
    root = tmp_path / "p9-campaigns" / stamp
    def checkout(*args):
        return "a"*40 if args[-1] == "HEAD" else str(tmp_path)
    monkeypatch.setattr(cli, "git", checkout)
    calls = []
    def interrupted(spec, row, source, folder):
        calls.append(row["ordinal"])
        raise RuntimeError("interrupted")
    monkeypatch.setattr(cli, "dispatch", interrupted)
    args = (plan_path, stamp, 378000, tmp_path / "source", oracle)
    with pytest.raises(RuntimeError, match="interrupted"):
        cli.run(*args, None)
    summary = p.read(root / "summary.json")
    assert summary["counts"] == {"BLOCKED": 1, "NOT_RUN": 62} and summary["unknown_cost_rows"] == 1
    with pytest.raises(FileExistsError):
        cli.run(*args, None)
    with pytest.raises(ValueError, match="UNSETTLED"):
        cli.run(*args, "resume")
    assert calls == [1]
