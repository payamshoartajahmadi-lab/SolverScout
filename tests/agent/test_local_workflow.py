"""Offline agent workflows using the host's actual numerical and Python processes."""
import json
from pathlib import Path
from textwrap import dedent

import pytest

from test_engine import PRODUCTION, QUADRATIC, SECRET, TOKEN, checked, reply, result_of, setup, start, tool


SETTINGS_URL = "/agent/settings/compute"
FIXTURES = Path(__file__).resolve().parents[1] / "fixtures/agent_acceptance"


@pytest.fixture(autouse=True)
def unavailable_docker(monkeypatch):
    monkeypatch.setattr("p_mc_optimizer.agent.compute.docker_runner.health",
                        lambda: {"available": False, "reason_code": "DOCKER_CLI_UNAVAILABLE"})


def select_local(client):
    checked(client.put(SETTINGS_URL, json={"backend": "local_process"}))
    assert checked(client.get(SETTINGS_URL))["backend"] == "local_process"


def verify_call(run):
    return reply(calls=[tool("verify", "verify_solution", {
        "target_ref": run["run_ref"], "problem_ref": run["problem_ref"],
    })])


def finish(body, run, answer):
    result = result_of(body, "verify")
    assert result["status"] == "succeeded", result
    assert result["data"]["verification_status"] == "verified_feasible", result
    return reply(content={"kind": "final", "answer_type": "computed_result", "answer_markdown": answer,
                          "problem_ref": run["problem_ref"], "result_refs": [run["run_ref"]],
                          "verification_refs": [result["data"]["verification_ref"]], "source_refs": []})


def saved_report(engine, client, job, seen, model_calls, tool_steps):
    report_url = f"/agent/jobs/{job}/report"
    report = checked(client.get(report_url))
    assert report["termination_reason"] == "final_answer", report
    usage = report["usage"]
    assert usage["model_calls"] == len(seen) == model_calls
    assert usage["tool_invocations"] == len(tool_steps)
    assert usage["reserved_compute_seconds"] == 0
    assert usage["compute_seconds"] > 0
    assert [row["tool"] for row in report["facts"]["steps"]] == tool_steps
    assert not engine.run_one()
    assert checked(client.get(report_url)) == report
    assert client.get(report_url + "?format=html").status_code == 200
    assert len(seen) == model_calls
    return report


@pytest.mark.parametrize(
    ("case", "problem", "solver", "located", "objective", "fe", "coverage"),
    [
        ("A1", QUADRATIC, "scipy.minimize.slsqp", {"x": 3}, 2, 6, "complete"),
        ("A3", PRODUCTION, "scipy.milp.highs", {"A": 2, "B": 2}, 160, 1, "partial"),
    ],
)
def test_trusted_solver_runs_in_local_mode(tmp_path, case, problem, solver, located, objective, fe, coverage):
    seen = []

    def model(body):
        seen.append(body)
        if len(seen) == 1:
            return reply(calls=[tool("solve", "run_solver", {"problem": problem, "solver_id": solver})])
        solved = result_of(body, "solve")
        assert solved["status"] == "succeeded", solved
        assert solved["data"]["solver_id"] == solver
        return verify_call(solved["data"]) if len(seen) == 2 else finish(body, solved["data"], f"نتیجهٔ {case}")

    engine, client = setup(tmp_path, model)
    select_local(client)
    job = start(client, (FIXTURES / f"{case}.txt").read_text(encoding="utf-8").strip(), search_allowed=False)
    assert checked(client.get(f"/agent/jobs/{job}"))["python_backend"] == "local_process"
    assert engine.run_one()
    report = saved_report(engine, client, job, seen, 3, ["run_solver", "verify_solution"])
    selected = report["facts"]["selected"]
    assert selected["candidate"]["values"] == pytest.approx(located, abs=1e-4)
    assert selected["check"]["objective_values"] == pytest.approx([objective], abs=1e-8)
    assert report["usage"]["known_objective_evaluations"] == fe
    assert report["usage"]["evaluation_coverage"] == coverage


def assignment_script(artifact_ref):
    return dedent("""\
        import csv
        import itertools
        import json
        import os
        from pathlib import Path

        inputs = Path(os.environ["SOLVERSCOUT_INPUTS"])
        work = Path(os.environ["SOLVERSCOUT_WORK"])
        context_file = Path(os.environ["SOLVERSCOUT_CONTEXT"])
        assert context_file == inputs / "context.json"
        context = json.loads(context_file.read_text(encoding="utf-8"))
        assert context["problem"] is None
        assert isinstance(context["seed"], int)
        artifact_ref = {artifact_ref!r}
        artifact = Path(context["artifacts"][artifact_ref])
        if not artifact.is_absolute():
            artifact = inputs / artifact
        assert artifact.is_relative_to(inputs / "artifacts")
        with artifact.open(newline="", encoding="utf-8") as file:
            table = csv.DictReader(file)
            jobs = table.fieldnames[1:]
            rows = list(table)
        workers = [row["worker"] for row in rows]
        choices = list(itertools.product(workers, jobs))
        def cost(assignment):
            return sum(int(row[job]) for row, job in zip(rows, assignment))
        assignment = min(itertools.permutations(jobs), key=cost)
        selected = set(zip(workers, assignment))
        values = {{f"x{{worker}}_{{job}}": int((worker, job) in selected) for worker, job in choices}}
        constraints = [
            {{"name": f"worker_{{worker}}", "lhs": "+".join(f"x{{worker}}_{{job}}" for job in jobs),
             "relation": "eq", "rhs": "1"}} for worker in workers
        ] + [
            {{"name": f"job_{{job}}", "lhs": "+".join(f"x{{worker}}_{{job}}" for worker in workers),
             "relation": "eq", "rhs": "1"}} for job in jobs
        ]
        terms = [
            f"{{int(row[job])}}*x{{row['worker']}}_{{job}}" for row in rows for job in jobs
        ]
        problem = {{
            "title": "تخصیص کارها", "data_refs": [artifact_ref],
            "variables": [{{"name": name, "type": "binary"}} for name in values],
            "objectives": [{{"name": "cost", "sense": "minimize", "expression": "+".join(terms)}}],
            "constraints": constraints,
        }}
        fixture_secrets = tuple(map("".join, {fixture_parts!r}))
        clean_env = all(key not in os.environ for key in ("OPENAI_API_KEY", "PMC_INTERNAL_TOKEN"))
        clean_env = clean_env and all(secret not in value for secret in fixture_secrets for value in os.environ.values())
        clean_input = all(
            secret.encode() not in path.read_bytes()
            for secret in fixture_secrets for path in (artifact, context_file, inputs / "main.py")
        )
        assert clean_env and clean_input
        (work / "assignment.json").write_text(json.dumps({{
            "assignment": dict(zip(workers, assignment)), "cost": cost(assignment),
            "sanitized_child_environment": clean_env, "sanitized_input_files": clean_input,
        }}), encoding="utf-8")
        (work / "result.json").write_text(json.dumps({{
            "summary": "assignment fixture calculated", "proposed_problem": problem,
            "candidates": [{{"values": values, "reported_objective_values": [cost(assignment)]}}],
            "claims": {{}},
            "artifacts": [{{"path": "assignment.json", "media_type": "application/json", "title": "Assignment"}}],
        }}, ensure_ascii=False), encoding="utf-8")
    """).format(artifact_ref=artifact_ref, fixture_parts=((SECRET[:12], SECRET[12:]), (TOKEN[:12], TOKEN[12:])))


def test_a4_upload_local_python_and_independent_verification(tmp_path, monkeypatch):
    seen = []
    monkeypatch.setenv("OPENAI_API_KEY", SECRET)
    monkeypatch.setenv("PMC_INTERNAL_TOKEN", TOKEN)

    def model(body):
        seen.append(body)
        if len(seen) == 1:
            return reply(calls=[tool("read", "read_data", {"artifact_ref": ref, "operation": "read"})])
        read = result_of(body, "read")
        assert read["status"] == "succeeded", read
        assert read["data"]["rows"][0] == ["A", "9", "2", "7"]
        if len(seen) == 2:
            return reply(calls=[tool("python", "run_python", {
                "code": assignment_script(ref), "purpose": "solve", "input_artifact_refs": [ref],
            })])
        generated = result_of(body, "python")
        assert generated["status"] == "succeeded", generated
        assert generated["usage"]["objective_evaluations"] is None
        assert generated["usage"]["evaluation_accounting"] == "unmetered"
        run = generated["data"]
        assert run["origin"] == "generated_code" and run["trusted"] is False
        return verify_call(run) if len(seen) == 3 else finish(body, run, "تخصیص بهینه با هزینهٔ ۹")

    engine, client = setup(tmp_path, model)
    assert checked(client.get(SETTINGS_URL))["backend"] == "docker"
    select_local(client)
    assignment = FIXTURES / "assignment_costs.csv"
    raw = assignment.read_bytes()
    ref = checked(client.post("/agent/artifacts", files={"file": (assignment.name, raw)}), 201)["artifact_ref"]
    job = start(client, (FIXTURES / "A4.txt").read_text(encoding="utf-8").strip(), upload_refs=[ref], search_allowed=False)
    assert checked(client.get(f"/agent/jobs/{job}"))["python_backend"] == "local_process"
    assert engine.run_one()
    report = saved_report(engine, client, job, seen, 4, ["read_data", "run_python", "verify_solution"])
    usage = report["usage"]
    assert usage["known_objective_evaluations"] == 1
    assert usage["evaluation_coverage"] == "partial"
    assert usage["unmetered_compute_calls"] == 1
    selected = report["facts"]["selected"]
    assert selected["check"]["objective_values"] == [9]
    assert {key for key, value in selected["candidate"]["values"].items() if value == 1} == {
        "xA_job2", "xB_job1", "xC_job3",
    }
    artifacts = list((tmp_path / "artifacts/agent-v1").glob("*.json"))
    assert [json.loads(path.read_text(encoding="utf-8")) for path in artifacts] == [{
        "assignment": {"A": "job2", "B": "job1", "C": "job3"}, "cost": 9,
        "sanitized_child_environment": True, "sanitized_input_files": True,
    }]
    assert SECRET not in json.dumps(report) and TOKEN not in json.dumps(report)
    checked(client.put(SETTINGS_URL, json={"backend": "docker"}))
    assert checked(client.get(f"/agent/jobs/{job}"))["python_backend"] == "local_process"
    assert checked(client.get(f"/agent/jobs/{job}/report")) == report
    assert len(seen) == 4


def test_local_python_rejected_under_hard_evaluation_budget(tmp_path):
    seen = []

    def model(body):
        seen.append(body)
        if len(seen) == 1:
            return reply(calls=[tool("python", "run_python", {
                "code": "raise AssertionError('Python must not start')", "purpose": "solve",
            })])
        python = result_of(body, "python")
        assert python["status"] == "rejected"
        assert python["error"]["code"] == "BUDGET_POLICY_INCOMPATIBLE"
        return reply(content={"kind": "final", "answer_type": "partial_result",
                              "answer_markdown": "بودجهٔ ارزیابی قطعی با اجرای Python سازگار نیست."})

    engine, client = setup(tmp_path, model)
    select_local(client)
    job = start(client, "حل با سقف قطعی ارزیابی", budget_overrides={"objective_evaluations": 2})
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer"
    assert report["usage"]["model_calls"] == len(seen) == 2
    assert report["usage"]["tool_invocations"] == 1
    assert report["usage"]["compute_seconds"] == 0
    assert report["usage"]["known_objective_evaluations"] == 0
    assert report["usage"]["evaluation_coverage"] == "not_applicable"
