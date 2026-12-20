"""Explicit P5 numerical acceptance: real local adapters, offline mock model only.

Run only in the separately authorized acceptance round, with a fresh
P5_EVIDENCE_DIR. The conventional pytest collection does not select this file.
"""

from copy import deepcopy
from hashlib import sha256
import json
import os
from pathlib import Path
import platform

import pytest

from p_mc_optimizer.agent.problems import checkers, numeric, structured_solver
from p_mc_optimizer.agent.report_sections import render_routing_decision

from test_engine import QUADRATIC, PRODUCTION, SECRET, TOKEN, checked, reply, result_of, setup, start, tool
from test_local_workflow import select_local
from test_p5_structured_contracts import ASSIGNMENT, executable_model


FIXTURES = Path(__file__).parents[1] / "fixtures" / "agent_acceptance"
SEED = 1405
LP = "scipy.linprog.highs"
MILP = "scipy.milp.highs"
SLSQP = "scipy.minimize.slsqp"
LIMIT_SECONDS = 30
SLSQP_TOTAL_FE = 500
BUDGET = {"model_calls": 7, "tool_invocations": 6, "active_seconds": 120,
          "compute_seconds": 65, "verification_reserve_seconds": 10,
          "per_tool_seconds": LIMIT_SECONDS, "model_timeout_seconds": 10}
LP_MODEL = {
    "title": "بیشینه‌سازی خطی با محدودیت ظرفیت",
    "variables": [{"name": "x", "type": "real", "lower": 0, "upper": 2},
                  {"name": "y", "type": "real", "lower": 0, "upper": 3}],
    "objectives": [{"name": "f", "sense": "maximize", "expression": "3*x+2*y"}],
    "constraints": [{"name": "capacity", "lhs": "x+y", "relation": "le", "rhs": "4"}],
}


def _saved(directory, name, value):
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    assert SECRET not in value and TOKEN not in value
    with (directory / name).open("x", encoding="utf-8") as stream:
        stream.write(value)


def _directories(tmp_path, name):
    base = Path(os.environ["P5_EVIDENCE_DIR"]).resolve() if "P5_EVIDENCE_DIR" in os.environ else tmp_path
    data, evidence = base / ("internal-" + name), base / "evidence" / name
    if data.exists() or evidence.exists():
        pytest.fail(f"Choose a fresh evidence path; existing acceptance case {name}")
    evidence.mkdir(parents=True, exist_ok=False)
    return data, evidence


def _run_case(tmp_path, monkeypatch, name, *, message, model, solver, family, uploads=(), read_alias=None,
              parameters=None, evaluation_limit=None, time_limit=LIMIT_SECONDS, expected_status="succeeded",
              expected_backend=None, verification_status="verified_feasible", replay=False):
    data_dir, evidence = _directories(tmp_path, name)
    states, calls, dispatches = {}, [], []
    real_execute = numeric.execute

    def observe(operation, problem, args, timeout, *other, **kwargs):
        dispatches.append({"operation": operation, "solver_id": args.get("solver_id"), "timeout": timeout,
                           "seed": args.get("seed"), "evaluation_limit": args.get("evaluation_limit"),
                           "problem": problem})
        return real_execute(operation, problem, args, timeout, *other, **kwargs)

    def provider(body):
        calls.append(body)
        if len(calls) == 1 and read_alias:
            return reply(calls=[tool("read", "read_data", {"artifact_ref": read_alias, "operation": "read"})])
        stage = len(calls) - int(read_alias is not None)
        if stage == 1:
            if read_alias:
                read = result_of(body, "read")
                assert read["status"] == "succeeded", read
                assert read["data"]["artifact_alias"] == read_alias
                states["read"] = read
            return reply(calls=[tool("register", "register_problem", {"problem": model})])
        if stage == 2:
            registered = result_of(body, "register")
            assert registered["status"] == "succeeded", registered
            states["problem_ref"] = registered["data"]["problem_ref"]
            return reply(calls=[tool("capability", "list_capabilities", {"problem_ref": states["problem_ref"], "query": solver})])
        if stage == 3:
            result = result_of(body, "capability")
            assert result["status"] == "succeeded", result
            card = next(row for row in result["data"]["items"] if row["id"] == solver)
            assert card["available"] is True, card
            states["card"] = card
            assert result["data"]["routing"]["family"] == family
            arguments = {"problem_ref": states["problem_ref"], "solver_id": solver, "seed": SEED,
                         "time_limit_seconds": time_limit, "parameters": parameters or {}}
            if evaluation_limit is not None:
                arguments["evaluation_limit"] = evaluation_limit
            return reply(calls=[tool("solve", "run_solver", arguments)])
        if stage == 4:
            solved = result_of(body, "solve")
            assert solved["status"] == expected_status, solved
            run = solved["data"]
            assert run["solver_id"] == solver and run["problem_ref"] == states["problem_ref"], run
            if expected_backend is not None:
                assert run["backend_status"] == expected_backend, run
            states["run_ref"] = run["run_ref"]
            return reply(calls=[tool("verify", "verify_solution", {"problem_ref": states["problem_ref"], "target_ref": states["run_ref"]})])
        assert stage == 5
        checked_result = result_of(body, "verify")
        assert checked_result["status"] == "succeeded", checked_result
        verification = checked_result["data"]
        assert verification["verification_status"] == verification_status, verification
        assert verification["target_ref"] == states["run_ref"]
        states["verification_ref"] = verification["verification_ref"]
        computed = verification_status in {"verified_feasible", "passed"}
        # The answer uses only the actual result returned by the tool. References
        # and expected numeric values are checked outside this mock exchange.
        if computed:
            candidate = verification["candidates"][verification["preferred_index"]]
            value = candidate["objective_values"][0]
            answer = (f"مسیر {solver} با ساختار صورت‌بندی و محدودیت‌های کار سازگار بود. "
                      f"بررسی مستقل همین اجرا مقدار {value:g} و شدنی بودن جواب را ثبت کرد.")
        else:
            answer = f"وضعیت بررسی ثبت‌شده {verification_status} است؛ جواب عددی شدنی برای ارائه وجود ندارد."
        return reply(content={"kind": "final", "answer_type": "computed_result" if computed else "partial_result",
                              "answer_markdown": answer, "problem_ref": states["problem_ref"],
                              "result_refs": [states["run_ref"]], "verification_refs": [states["verification_ref"]]})

    monkeypatch.setattr(numeric, "execute", observe)
    engine, client = setup(data_dir, provider)
    select_local(client)
    upload_rows = [checked(client.post("/agent/artifacts", files={"file": (filename, payload)}), 201)
                   for filename, payload in uploads]
    budget = BUDGET | ({"objective_evaluations": SLSQP_TOTAL_FE} if evaluation_limit is not None else {})
    job = start(client, message, search_allowed=False, base_seed=SEED, budget_overrides=budget,
                upload_refs=[entry["artifact_ref"] for entry in upload_rows])
    route = f"/agent/jobs/{job}"
    assert engine.run_one()
    report = checked(client.get(route + "/report"))
    html = client.get(route + "/report?format=html")
    assert html.status_code == 200
    _saved(evidence, "report.json", report)
    _saved(evidence, "report.html", html.text)
    _saved(evidence, "events.json", checked(client.get(route + "/events")))
    _saved(evidence, "dispatches.json", dispatches)
    _saved(evidence, "uploads.json", upload_rows)
    facts, usage = report["facts"], report["usage"]
    routing = facts["routing_decision"]
    _saved(evidence, "routing_decision.json", routing)
    assert report["status"] == "completed" and report["termination_reason"] == "final_answer", report
    assert facts["identity"]["execution_mode"] == "offline_fixture"
    assert facts["problem"]["ref"] == states["problem_ref"]
    assert [row["operation"] for row in dispatches] == ["run_solver", "verify_solution"]
    assert all(0 < row["timeout"] <= LIMIT_SECONDS for row in dispatches)
    assert dispatches[0]["seed"] == SEED
    assert dispatches[0]["problem"] == dispatches[1]["problem"] == facts["problem"]["problem"]
    assert usage["live_api_attempts"] == usage["search_invocations"] == 0
    assert usage["offline_model_calls"] == usage["model_calls"] == len(calls) == 5 + int(read_alias is not None)
    assert report["final"]["result_refs"] == [states["run_ref"]]
    assert report["final"]["verification_refs"] == [states["verification_ref"]]
    assert routing["schema_version"] == "routing_decision.v1"
    dispatch = next(row for row in routing["decisions"] if row["decision"] == "dispatch")
    assert dispatch["family"] == family and dispatch["proposed"]["solver_id"] == solver
    assert "run_ref" not in dispatch and "objective_values" not in dispatch
    outcomes = [row for row in routing["outcomes"] if row["decision_ref"] == dispatch["ref"]]
    assert all(row["decision_sha256"] == dispatch["sha256"] for row in outcomes)
    executed = next(row for row in outcomes if row["phase"] == "dispatch")
    assert executed["run_ref"] == states["run_ref"]
    if verification_status in {"verified_feasible", "passed"}:
        assert any(row["phase"] == "verification" and row.get("verification_ref") == states["verification_ref"] for row in outcomes)
    assert render_routing_decision(facts) in html.text
    if replay:
        received = len(calls), len(dispatches)
        reopened, reopened_client = setup(data_dir, lambda _: pytest.fail("model invoked during report replay"), init=False)
        reopened.recover()
        replay_report = checked(reopened_client.get(route + "/report"))
        replay_html = reopened_client.get(route + "/report?format=html")
        assert replay_report == report and replay_html.content == html.content
        assert len(calls) == received[0] and len(dispatches) == received[1]
        assert not reopened.run_one()
        from streamlit.testing.v1 import AppTest

        archive = evidence / "report.json"
        page = AppTest.from_string(
            "import json\nfrom pathlib import Path\nfrom p_mc_optimizer.ui.agent_views import answer_view\n"
            f"answer_view(json.loads(Path({str(archive)!r}).read_text(encoding='utf-8')))\n"
        ).run()
        assert not page.exception
        section = render_routing_decision(facts)
        assert section in [element.proto.body for element in page.get("html")]
        _saved(evidence, "reopened-ui-routing.html", section)
        _saved(evidence, "replay.json", {"json_equal": True, "html_byte_equal": True, "before_calls": received,
                                         "after_calls": [len(calls), len(dispatches)],
                                         "html_sha256": sha256(html.content).hexdigest(), "ui_shared_routing_equal": True,
                                         "job_id": job})
    run = next(row for row in facts["records"] if row["ref"] == states["run_ref"])
    verification = next(row for row in facts["records"] if row["ref"] == states["verification_ref"])
    selected = facts["selected"]
    summary = {"job_id": job, "source": "actual local worker; model scripted using httpx.MockTransport",
               "runtime": platform.platform(), "python": platform.python_version(), "identity": facts["identity"],
               "solver": solver, "solver_version": run.get("solver_version"), "effective_parameters": run["parameters"],
               "budget": budget, "usage": usage, "status": run["backend_status"],
               "optimality_status": run["optimality_status"], "verification": verification["verification_status"],
               "problem_ref": states["problem_ref"], "run_ref": states["run_ref"],
               "verification_ref": states["verification_ref"], "inputs": upload_rows,
               "selected": selected}
    _saved(evidence, "summary.json", summary)
    return report, run, verification, evidence


def _point(report):
    selected = report["facts"]["selected"]
    assert selected is not None
    return selected["candidate"]["values"], selected["check"]["objective_values"][0]


def test_p5_01_linear_exact_and_p5_12_reopen(tmp_path, monkeypatch):
    report, run, _, evidence = _run_case(tmp_path, monkeypatch, "P5-01", message=(
        "تابع 3*x+2*y را بیشینه کن. x و y حقیقی، 0<=x<=2 و 0<=y<=3 و x+y<=4. بدون جست‌وجو."),
        model=LP_MODEL, solver=LP, family="linear", expected_backend="optimal", replay=True)
    point, result = _point(report)
    assert point == pytest.approx({"x": 2, "y": 2}, abs=1e-8)
    assert result == pytest.approx(10, abs=1e-8) and 3*point["x"] + 2*point["y"] == pytest.approx(result)
    assert run["mip_gap"] is run["nodes"] is run["objective_bound"] is None
    assert run["optimality_status"] == "solver_reported_optimal"
    _saved(evidence, "reference-check.json", {"expected_objective": 10, "actual_objective": result,
                                             "upper_bound": 2 + 2*4, "solution": point, "status": "PASS"})


@pytest.mark.parametrize("mixed,name,expected_point,expected_value", [
    (False, "P5-02-integer", {"A": 2, "B": 2}, 160),
    (True, "P5-02-mixed", {"A": 3, "B": 5/3}, 520/3),
])
def test_p5_02_integrality_preserved(tmp_path, monkeypatch, mixed, name, expected_point, expected_value):
    problem = deepcopy(PRODUCTION)
    if mixed:
        problem["variables"][1]["type"] = "real"
    report, run, _, evidence = _run_case(tmp_path, monkeypatch, name, message=(
        f"سود 30*A+50*B را بیشینه کن. A صحیح و B {'حقیقی' if mixed else 'صحیح'}، هر دو نامنفی. 2*A+B<=8 و A+3*B<=8."),
        model=problem, solver=MILP, family="mixed_integer_linear", expected_backend="optimal")
    point, result = _point(report)
    assert point == pytest.approx(expected_point, abs=1e-7)
    assert result == pytest.approx(expected_value, abs=1e-7)
    assert 2*point["A"]+point["B"] <= 8+1e-8 and point["A"]+3*point["B"] <= 8+1e-8
    assert 30*point["A"]+50*point["B"] == pytest.approx(result, abs=1e-7)
    assert [item["type"] for item in report["facts"]["problem"]["problem"]["variables"]] == ["integer", "real" if mixed else "integer"]
    assert run["optimality_status"] == "solver_reported_optimal"
    _saved(evidence, "reference-check.json", {"expected_point": expected_point, "actual_point": point,
                                             "expected_objective": expected_value, "actual_objective": result, "status": "PASS"})


def test_p5_03_local_slsqp(tmp_path, monkeypatch):
    report, run, _, evidence = _run_case(tmp_path, monkeypatch, "P5-03", message=(
        "تابع (x-3)**2+2 را کمینه کن. x حقیقی در [-10,10] و تابع قطعی است. بدون جست‌وجو."),
        model=QUADRATIC, solver=SLSQP, family="smooth_nonlinear", evaluation_limit=SLSQP_TOTAL_FE-1,
        expected_backend="converged")
    point, result = _point(report)
    assert point["x"] == pytest.approx(3, abs=1e-4)
    assert result == pytest.approx(2, abs=1e-8) and run["optimality_status"] == "not_proven"
    assert report["usage"]["known_objective_evaluations"] <= SLSQP_TOTAL_FE
    _saved(evidence, "reference-check.json", {"x": point["x"], "expected_x": 3, "objective": result,
                                             "expected_objective": 2, "optimality": "not_proven", "status": "PASS"})


@pytest.mark.parametrize("alias,name,expected_pairs", [
    ("input_1", "P5-05-original", {"A": "job2", "B": "job1", "C": "job3"}),
    ("input_2", "P5-05-swapped", {"A": "job1", "B": "job2", "C": "job3"}),
])
def test_p5_05_assignment_same_name(tmp_path, monkeypatch, alias, name, expected_pairs):
    original = (FIXTURES / "assignment_costs.csv").read_bytes()
    changed = b"worker,job1,job2,job3\nA,2,9,7\nB,4,6,3\nC,8,5,1\n"
    report, run, verification, evidence = _run_case(tmp_path, monkeypatch, name,
        message=f"CSV {alias} را بخوان. worker شناسهٔ سطر و عنوان ستون شناسهٔ کار است. هزینه به واحد هزینه. تخصیص کامل یک‌به‌یک با هزینه کمینه.",
        model=ASSIGNMENT | {"artifact_ref": alias}, solver=MILP, family="assignment", read_alias=alias,
        uploads=(("assignment_costs.csv", original), ("assignment_costs.csv", changed)), expected_backend="optimal")
    selected = report["facts"]["selected"]
    source = selected["check"]["assignment_verification"]
    pairs = {entry["row_id"]: entry["column_id"] for entry in source["assignments"]}
    assert pairs == expected_pairs and source["objective_values"] == [9]
    assert source["status"] == "verified_feasible" and source["verification_level"] == "registered_assignment"
    assert source["artifact_sha256"] == sha256(original if alias == "input_1" else changed).hexdigest()
    assert verification["verification_level"] == "expression_and_assignment_file"
    assert all(item["type"] == "binary" for item in report["facts"]["problem"]["problem"]["variables"])
    _saved(evidence, "reference-check.json", {"expected_pairs": expected_pairs, "actual_pairs": pairs,
                                             "expected_cost": 9, "actual_cost": source["objective_values"][0], "source_sha256": source["artifact_sha256"],
                                             "other_sha256": sha256(changed if alias == "input_1" else original).hexdigest(), "status": "PASS"})


def _addon_required():
    if reason := structured_solver.dependency_reason():
        pytest.skip(f"P5 optional real adapter BLOCKED: {reason}")


def test_p5_06_native_tsp(tmp_path, monkeypatch):
    _addon_required()
    path = FIXTURES / "dynamic" / "D04_tsp.json"
    model = executable_model(checkers.ROUTING) | {"data_refs": ["input_1"], "title": "دور فروشندهٔ دوره‌گرد",
        "statement_markdown": "یک خودرو، بازگشت به مبدأ، دقیقاً یک بازدید از هر گره؛ هدف کمینه مجموع هزینه یال جهت‌دار."}
    report, run, verification, evidence = _run_case(tmp_path, monkeypatch, "P5-06", message=(
        "فایل input_1 را بخوان و یک دور فروشندهٔ دوره‌گرد از مبدأ تعیین شده تا همان مبدأ پیدا کن. هزینه یال‌ها جهت‌دار است."),
        model=model, solver=structured_solver.ROUTING_SOLVER, family=checkers.ROUTING,
        uploads=((path.name, path.read_bytes()),), read_alias="input_1", verification_status="passed")
    selected = report["facts"]["selected"]
    route = selected["candidate"]["solution"]["route"]
    assert selected["check"]["objective_values"] == [80] and selected["check"]["verification_level"] == "registered_checker"
    assert verification["evaluator_sha256"] is None and run["optimality_status"] in {"not_proven", "solver_reported_optimal"}
    altered = route.copy()
    altered[2] = altered[1]
    invalid = checkers.evaluate_registered_checker(checkers.ROUTING, {"route": altered}, path)
    assert invalid["checks"]["visits_once"]["satisfied"] is False
    directed_file = evidence / "directed-input.json"
    _saved(evidence, directed_file.name, {"nodes": [8, -1, 55], "depot": 8, "distance_matrix": [[0, 1, 7], [6, 0, 2], [3, 5, 0]]})
    forward = checkers.evaluate_registered_checker(checkers.ROUTING, {"route": [8, -1, 55, 8]}, directed_file)
    reverse = checkers.evaluate_registered_checker(checkers.ROUTING, {"route": [8, 55, -1, 8]}, directed_file)
    assert forward["objective_values"] == {"distance": 6} and reverse["objective_values"] == {"distance": 18}
    _saved(evidence, "reference-check.json", {"expected_distance": 80, "actual_distance": selected["check"]["objective_values"][0],
                                             "route": route, "repeated_node_negative": invalid,
                                             "directed_forward": forward, "directed_reverse": reverse, "status": "PASS"})


def test_p5_07_native_job_shop(tmp_path, monkeypatch):
    _addon_required()
    path = FIXTURES / "dynamic" / "D05_job_shop.csv"
    model = executable_model(checkers.SCHEDULING) | {"data_refs": ["input_1"], "title": "زمان‌بندی کارگاهی",
        "statement_markdown": "از دادهٔ تقدم عملیات، ماشین و مدت استفاده کن؛ پایان آخر کمینه و هم‌پوشانی روی ماشین ممنوع."}
    report, run, verification, evidence = _run_case(tmp_path, monkeypatch, "P5-07", message=(
        "CSV input_1 را بخوان. عملیات هر کار با ترتیب داده روی ماشین مشخص و مدت صحیح انجام شود. آخرین پایان را کمینه کن."),
        model=model, solver=structured_solver.SCHEDULING_SOLVER, family=checkers.SCHEDULING,
        uploads=((path.name, path.read_bytes()),), read_alias="input_1", verification_status="passed", expected_backend="optimal")
    selected = report["facts"]["selected"]
    tasks = selected["candidate"]["solution"]["tasks"]
    assert selected["check"]["objective_values"] == [5] and selected["check"]["verification_level"] == "registered_checker"
    assert verification["evaluator_sha256"] is None and run["optimality_status"] == "solver_reported_optimal"
    incomplete = checkers.evaluate_registered_checker(checkers.SCHEDULING, {"tasks": tasks[:-1]}, path)
    altered = deepcopy(tasks)
    first, second = next((a, b) for a in altered for b in altered if a is not b and a["machine"] == b["machine"])
    second["end"] = first["start"] + second["end"] - second["start"]
    second["start"] = first["start"]
    overlap = checkers.evaluate_registered_checker(checkers.SCHEDULING, {"tasks": altered}, path)
    assert incomplete["checks"]["all_operations"]["satisfied"] is False
    assert overlap["checks"]["machine_no_overlap"]["satisfied"] is False
    _saved(evidence, "reference-check.json", {"expected_makespan": 5, "actual_makespan": selected["check"]["objective_values"][0],
                                             "tasks": tasks, "incomplete_negative": incomplete, "overlap_negative": overlap, "status": "PASS"})


@pytest.mark.parametrize("kind,message,problem,status,backend,verified,timeout", [
    ("infeasible", "x حقیقی، x>=1 و x<=0. x را کمینه کن.", {"title": "ناسازگار", "variables": [{"name": "x", "type": "real"}],
      "objectives": [{"name": "f", "sense": "minimize", "expression": "x"}],
      "constraints": [{"name": "left", "lhs": "x", "relation": "ge", "rhs": "1"},
                      {"name": "right", "lhs": "x", "relation": "le", "rhs": "0"}]},
     "succeeded", "infeasible", "solver_reported_infeasible", LIMIT_SECONDS),
    ("unbounded", "x حقیقی با شرط x>=0؛ x را بیشینه کن.", {"title": "نامحدود", "variables": [{"name": "x", "type": "real", "lower": 0}],
      "objectives": [{"name": "f", "sense": "maximize", "expression": "x"}]},
     "succeeded", "unbounded", "solver_reported_unbounded", LIMIT_SECONDS),
    ("timeout", "مدل خطی را با مهلت ۰٫۰۱ ثانیه حل کن.", LP_MODEL,
     "timed_out", "unknown", "no_feasible_found", 0.01),
])
def test_p5_10_distinct_solver_statuses(tmp_path, monkeypatch, kind, message, problem, status, backend, verified, timeout):
    report, run, verification, evidence = _run_case(tmp_path, monkeypatch, "P5-10-" + kind,
        message=message, model=problem, solver=LP, family="linear", expected_status=status,
        expected_backend=backend, verification_status=verified, time_limit=timeout)
    assert report["facts"]["selected"] is None and run["candidate_refs"] == []
    assert verification["verification_status"] == verified and run["backend_status"] == backend
    _saved(evidence, "reference-check.json", {"expected_status": status, "actual_status": run["status"],
                                             "expected_backend": backend, "actual_backend": run["backend_status"],
                                             "verification": verified, "status": "PASS"})
