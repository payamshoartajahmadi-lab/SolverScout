"""Exercise executable registration, frozen identities and native review admission."""

import json

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.problems.executable import (
    EXECUTABLE_SCHEMA_VERSION, executable_problem_sha256, validate_solution, ExecutableValidationError,
)

from test_engine import QUADRATIC, checked, reply, result_of, setup, start, tool
from test_formulation_review import current, decision
from test_local_workflow import select_local


SOLUTION_SCHEMA = {"type": "object", "properties": {"quantity": {"type": "integer"}},
                   "required": ["quantity"], "additionalProperties": False}
EVALUATE = ("def evaluate(solution, ctx):\n"
            "    return {'objective_values': {'cost': (solution['quantity'] - 2)**2}, 'checks': {}}\n")
SOLVE = """import os, runpy
from pathlib import Path
rt = runpy.run_path(str(Path(os.environ['SOLVERSCOUT_INPUTS']) / 'solverscout_runtime.py'))
names = range(5)
best = min(names, key=lambda q: rt['evaluate']({'quantity': q})['objective_values']['cost'])
solution = {'quantity': best}
rt['emit_result'](summary='offline solve', structured_candidates=[{'solution': solution,
    'reported_objective_values': [rt['evaluate'](solution)['objective_values']['cost']]}])
"""


def formulation(**changes):
    return {"schema_version": EXECUTABLE_SCHEMA_VERSION, "title": "مقدار سفارش",
            "statement_markdown": "هزینهٔ درجه‌دو را نسبت به تعداد صحیح سفارش کمینه کن.",
            "solution_schema": SOLUTION_SCHEMA, "objectives": [{"name": "cost", "label_fa": "هزینه", "sense": "minimize"}],
            "checks": [], "deterministic": True,
            "evaluator": {"language": "python", "entrypoint": "evaluate", "code": EVALUATE}} | changes


def invoke(engine, job, name, args, *, identity=None):
    invocation = {"id": identity or db.new_id(), "message_id": db.new_id(), "tool": name,
                  "arguments": args if isinstance(args, str) else db.dump(args), "timeout": 10.0, "ordinal": 0}
    return engine.executor.run(engine.get(job), invocation, lambda: False, lambda: False)


def register(engine, job, model, supersedes=None, *, identity=None):
    return invoke(engine, job, "register_problem", {"problem": model, "supersedes_ref": supersedes}, identity=identity)


def unpack(result):
    assert result["status"] == "succeeded", result
    return result["data"]


def test_canonical_bindings_no_code_execution_and_replay(tmp_path):
    engine, client = setup(tmp_path, lambda _: pytest.fail("registration must not use the model"))
    upload_refs = [checked(client.post("/agent/artifacts", files={"file": ("data.csv", body)}), 201)["artifact_ref"]
                   for body in (b"x\n3\n", b"x\n4\n")]
    job = start(client, "ثبت مدل.", upload_refs=upload_refs)
    other_job = start(client, "کار دیگر.")
    with engine.repo.transaction() as conn:
        source = db.add_ref(conn, job, "source", {"document_sha256": "a" * 64, "passage_sha256": "b" * 64})
        foreign = db.add_ref(conn, other_job, "source", {"document_sha256": "c" * 64, "passage_sha256": "d" * 64})

    marker = tmp_path / "evaluated"
    code = f"from pathlib import Path\nPath({str(marker)!r}).touch()\n" + EVALUATE
    evaluator = {"language": "python", "entrypoint": "evaluate", "code": code.replace("\n", "\r\n")}
    request = formulation(evaluator=evaluator, data_refs=["input_2", "input_1"], source_refs=[source])
    invocation_id = db.new_id()
    result = register(engine, job, request, identity=invocation_id)
    assert result["usage"]["objective_evaluations"] is None and result["usage"]["compute_seconds"] == 0
    first = unpack(result)
    same = unpack(register(engine, job, request | {
        "data_refs": upload_refs, "evaluator": evaluator | {"code": code},
    }))
    assert first == same and not marker.exists()
    assert first["supported_execution_tools"] == ["run_python", "verify_solution"]
    assert {row["alias"] for row in first["input_bindings"]} == {"input_1", "input_2"}
    assert len({row["snapshot_sha256"] for row in first["input_bindings"]}) == 2
    assert [row["filename"] for row in first["input_bindings"]] == ["data.csv", "data.csv"]
    with engine.repo.connect() as conn:
        row = db.get_ref(conn, job, first["problem_ref"], {"problem"})
    assert row["problem"]["evaluator"]["code"] == code
    assert row["evaluator_seed"] == 1405 and set(row["tolerances"].values()) == {1e-8}
    assert row["source_bindings"][0]["document_sha256"] == "a" * 64
    assert row["sha256"] == first["problem_sha256"] == executable_problem_sha256(row)

    changed = request | {"data_refs": ["input_2"]}
    assert register(engine, job, changed)["error"]["code"] == "MODEL_REVISION_CONFLICT"
    second = unpack(register(engine, job, changed, first["problem_ref"]))
    assert second["problem_sha256"] != first["problem_sha256"] and second["revision"] == 2
    replay = unpack(register(engine, job, request, identity=invocation_id))
    assert replay == first and engine.get(job)["active_problem_ref"] == second["problem_ref"]
    restored = unpack(register(engine, job, request, second["problem_ref"]))
    assert restored["revision"] == 3 and restored["problem_sha256"] == first["problem_sha256"]
    assert restored["problem_ref"] != first["problem_ref"] and not marker.exists()

    assert register(engine, job, request | {"source_refs": [foreign]}, restored["problem_ref"])["error"]["code"] == "INVALID_REFERENCE"
    foreign_data = register(engine, other_job, formulation(data_refs=[upload_refs[0]]))
    assert foreign_data["error"]["details"]["field_path"] == "problem.data_refs.0"
    bad_solver = invoke(engine, job, "run_solver", {"solver_id": "scipy.minimize.slsqp", "problem_ref": restored["problem_ref"]})
    assert bad_solver["error"]["code"] == "UNSUPPORTED_PROBLEM_REPRESENTATION"
    python_without_ref = invoke(engine, job, "run_python", {"purpose": "solve", "code": "raise AssertionError()"})
    assert python_without_ref["error"]["code"] == "EXECUTABLE_PROBLEM_REF_REQUIRED"


def test_executable_contract_and_expression_union(tmp_path):
    engine, client = setup(tmp_path, lambda _: pytest.fail("registration must not use the model"))
    job = start(client, "بررسی قرارداد.")
    model = formulation()
    cases = [
        ({"deterministic": False}, "EXECUTABLE_STOCHASTIC_NOT_IMPLEMENTED"),
        ({"objectives": model["objectives"] * 2}, "EXECUTABLE_MULTIOBJECTIVE_NOT_IMPLEMENTED"),
        ({"evaluator": model["evaluator"] | {"code": "async " + EVALUATE}}, "INVALID_EVALUATOR_ENTRYPOINT"),
        ({"evaluator": model["evaluator"] | {"code": EVALUATE.replace("ctx)", "ctx=None)")}}, "INVALID_EVALUATOR_ENTRYPOINT"),
        ({"evaluator": model["evaluator"] | {"code": "def evaluate(solution,ctx)"}}, "INVALID_EVALUATOR_SYNTAX"),
        ({"solution_schema": SOLUTION_SCHEMA | {"$ref": "https://example.test/schema"}}, "INVALID_SOLUTION_SCHEMA"),
        ({"solution_schema": SOLUTION_SCHEMA | {"additionalProperties": True}}, "INVALID_SOLUTION_SCHEMA"),
        ({"solution_schema": SOLUTION_SCHEMA | {"properties": {"quantity": {"type": "string"}}}}, "INVALID_SOLUTION_SCHEMA"),
        ({"solution_schema": SOLUTION_SCHEMA | {"properties": {"quantity": {"type": "array", "items": {"type": "number"}}}}},
         "INVALID_SOLUTION_SCHEMA"),
        ({"verification": {"checker_id": "routing.tsp_cycle.v1"}}, "INVALID_CHECKER_BINDING"),
        ({"verification": {"checker_id": "routing.tsp_cycle.v1", "input_alias": "input_9"}}, "INVALID_CHECKER_BINDING"),
    ]
    for changes, code in cases:
        result = register(engine, job, model | changes)
        assert result["status"] == "rejected" and result["error"]["code"] == code, result
        assert result["error"]["details"]["field_path"].startswith("problem.")
    duplicate_src = db.dump({"problem": model}).replace('"deterministic":true', '"deterministic":true,"deterministic":true')
    assert invoke(engine, job, "register_problem", duplicate_src)["status"] == "rejected"
    for solution in ({"quantity": "2"}, {"quantity": True}, {"quantity": float("nan")}, {"quantity": 2, "surplus": 4}):
        with pytest.raises(ExecutableValidationError):
            validate_solution(solution, SOLUTION_SCHEMA)
    validate_solution({"quantity": 2}, SOLUTION_SCHEMA)
    first = unpack(register(engine, job, QUADRATIC))
    assert first["representation"] == "expression" and "run_solver" in first["supported_execution_tools"]


def test_review_gates_each_purpose_and_reuses_approval_for_solve_changes(tmp_path, monkeypatch):
    sends, dispatched = [], []

    def model(body):
        sends.append(body)
        turn = len(sends)
        if turn == 1:
            return reply(calls=[tool("register", "register_problem", {"problem": formulation()})])
        registered = unpack(result_of(sends[1], "register"))
        ref = registered["problem_ref"]
        args = {"purpose": "solve", "problem_ref": ref, "code": SOLVE}
        if turn == 2:
            assert registered["review_required"] is True
            assert json.loads(body["messages"][-1]["content"].split("\n", 1)[1])["latest_problem"]["ref"] == ref
            return reply(calls=[tool("before", "run_python", {"purpose": "prepare_data", "code": "raise AssertionError()"}),
                                tool("solve", "run_python", args)])
        if turn == 3:
            assert result_of(body, "before")["error"]["code"] == "FORMULATION_REQUIRED_FOR_REVIEW"
            assert unpack(result_of(body, "solve"))["problem_ref"] == ref
            return reply(calls=[tool("repair", "run_python", args | {"code": SOLVE + "\n# method edit only"})])
        if turn == 4:
            assert unpack(result_of(body, "repair"))["problem_ref"] == ref
            revised = formulation(evaluator=formulation()["evaluator"] | {"code": EVALUATE.replace("- 2", "- 3")})
            return reply(calls=[tool("revision", "register_problem", {"problem": revised, "supersedes_ref": ref})])
        if turn == 5:
            new = unpack(result_of(body, "revision"))
            assert new["revision"] == 2 and new["problem_sha256"] != registered["problem_sha256"]
            return reply(calls=[tool("changed", "run_python", args | {"problem_ref": new["problem_ref"]})])
        assert unpack(result_of(body, "changed"))["problem_ref"] != ref
        return reply(content={"kind": "final", "answer_type": "partial_result", "answer_markdown": "ثبت و بازبینی انجام شد."})

    engine, client = setup(tmp_path, model)
    select_local(client)
    original_run = engine.executor.run

    def track(job, invocation, cancelled, reserve_fetch):
        if invocation["tool"] == "run_python":
            dispatched.append(len(sends))
        return original_run(job, invocation, cancelled, reserve_fetch)

    monkeypatch.setattr(engine.executor, "run", track)
    job = start(client, "مدل اجرایی را بررسی و اجرا کن.", review_formulation=True)
    assert engine.run_one()
    waiting = current(client, job)
    assert waiting["status"] == "waiting_review" and not dispatched
    pending = waiting["review"]["pending"]
    assert pending["tool_call_id"] == "solve" and len(sends) == 2
    assert client.post(f"/agent/jobs/{job}/review", json=decision(pending) | {"revision": 2}).status_code == 409
    for _ in range(2):
        checked(client.post(f"/agent/jobs/{job}/review", json=decision(pending) | {"revision": 1}), 202)
    assert engine.run_one() and dispatched == [2, 3]
    updated = current(client, job)
    assert updated["status"] == "waiting_review" and updated["review"]["approved"] is None
    assert updated["review"]["history"][0]["revision"] == 1 and len(sends) == 5
    newer = updated["review"]["pending"]
    assert newer["revision"] == 2 and newer["tool_call_id"] == "changed"
    checked(client.post(f"/agent/jobs/{job}/review", json=decision(pending)), 202)
    assert not engine.run_one()
    checked(client.post(f"/agent/jobs/{job}/review", json=decision(newer) | {"revision": 2}), 202)
    assert engine.run_one() and dispatched == [2, 3, 5]
    assert current(client, job)["status"] == "completed"
