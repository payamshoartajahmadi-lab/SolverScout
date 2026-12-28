"""Offline A4 with real uploaded data, Python execution and independent verification."""

import csv
from hashlib import sha256
import json
from pathlib import Path
from textwrap import dedent
from uuid import uuid4

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.problems import AgentProblem
from p_mc_optimizer.llm import credentials

from test_engine import checked, reply, result_of, setup, start, tool
from test_local_workflow import FIXTURES, finish, saved_report, select_local, verify_call


MODEL_CODE = dedent("""\
    import csv
    import os
    from pathlib import Path
    from runpy import run_path

    from scipy.optimize import linear_sum_assignment

    inputs = Path(os.environ["SOLVERSCOUT_INPUTS"])
    runtime = run_path(str(inputs / "solverscout_runtime.py"))
    assert set(runtime["input_files"]) == {"input_1"}
    with Path(runtime["input_files"]["input_1"]).open(newline="", encoding="utf-8-sig") as file:
        reader = csv.DictReader(file)
        jobs = reader.fieldnames[1:]
        costs = list(reader)
    workers = [row["worker"] for row in costs]
    coefficients = [[int(row[job]) for job in jobs] for row in costs]
    row_ids, col_ids = linear_sum_assignment(coefficients)
    chosen = set(zip(map(int, row_ids), map(int, col_ids)))
    total = sum(coefficients[i][j] for i, j in chosen)
    names = {(i, j): f"x{worker}_{job}" for i, worker in enumerate(workers) for j, job in enumerate(jobs)}
    values = {name: int(index in chosen) for index, name in names.items()}
    terms = [f"{coefficients[i][j]}*{name}" for (i, j), name in names.items()]
    constraints = [
        {"name": f"worker_{worker}", "lhs": "+".join(names[i, j] for j in range(len(jobs))),
         "relation": "eq", "rhs": "1"} for i, worker in enumerate(workers)
    ] + [
        {"name": f"job_{job}", "lhs": "+".join(names[i, j] for i in range(len(workers))),
         "relation": "eq", "rhs": "1"} for j, job in enumerate(jobs)
    ]
    runtime["emit_result"](
        summary="Assignment solved from input_1",
        proposed_problem={
            "title": "تخصیص کارها", "data_refs": ["input_1"],
            "variables": [{"name": name, "type": "binary"} for name in values],
            "objectives": [{"name": "cost", "sense": "minimize", "expression": "+".join(terms)}],
            "constraints": constraints,
        },
        candidates=[{"values": values, "reported_objective_values": [total]}],
        artifacts=[],
    )
""")


class SavedFixtureKeyring:
    def __init__(self):
        self.keys = {}

    def set_password(self, service, ref, value):
        self.keys[service, ref] = value

    def get_password(self, service, ref):
        return self.keys.get((service, ref))


def working_files(body):
    state = body["messages"][-1]
    assert state["role"] == "user"
    return json.loads(state["content"].split("\n", 1)[1])["input_files"]


def test_a4_aliases_with_duplicate_filenames_restore_and_solve(tmp_path, monkeypatch):
    keyring = SavedFixtureKeyring()
    monkeypatch.setattr(credentials, "_keyring_backend", lambda: keyring)
    seen = []
    uploaded = []
    expected = []
    args = {"operation": "read"}
    assignment = FIXTURES / "assignment_costs.csv"
    # The second upload has the same displayed filename and different contents.
    contents = [assignment.read_bytes(), b"worker,job1,job2,job3\nA,190,20,70\nB,60,40,30\nC,50,80,10\n"]

    def before_restart(body):
        seen.append(body)
        assert working_files(body) == expected
        if len(seen) == 1:
            return reply(calls=[
                tool("wrong_alias", "read_data", args | {"artifact_ref": "input_9"}),
                tool("foreign_ref", "read_data", args | {"artifact_ref": other_ref}),
                tool("read_assignment", "read_data", args | {"artifact_ref": "input_1"}),
                tool("read_same_name_by_uuid", "read_data", args | {"artifact_ref": uploaded[1]}),
            ])
        wrong = result_of(body, "wrong_alias")
        assert wrong["status"] == "rejected"
        assert wrong["error"]["code"] == "INVALID_REFERENCE"
        details = wrong["error"]["details"]
        assert details["field_path"] == "artifact_ref"
        assert details["expected"]
        assert details["allowed_aliases"] == ["input_1", "input_2"]
        foreign = result_of(body, "foreign_ref")
        assert foreign["status"] == "rejected" and foreign["data"] is None
        assert foreign["error"]["code"] == "INVALID_REFERENCE"
        assert foreign["error"]["details"]["allowed_aliases"] == details["allowed_aliases"]
        for call, column, index in (("read_assignment", "9", 0), ("read_same_name_by_uuid", "190", 1)):
            read = result_of(body, call)
            assert read["status"] == "succeeded", read
            data = read["data"]
            assert data["rows"][0][1] == column
            assert data["artifact_alias"] == expected[index]["alias"]
            for field in ("artifact_ref", "filename", "snapshot_sha256"):
                assert data[field] == expected[index][field]
        return reply(content={"kind": "ask_user", "message_fa": "کدام فایل را حل کنم؟",
                              "questions": [{"id": "assignment_input", "text_fa": "فایل اول یا دوم؟"}]})

    engine, client = setup(tmp_path, before_restart, storage_mode="os_keyring")
    select_local(client)
    other_ref = checked(client.post("/agent/artifacts", files={"file": (assignment.name, contents[1])}),
                        201)["artifact_ref"]
    other_job = start(client, "کار دیگر", upload_refs=[other_ref], search_allowed=False)
    checked(client.post(f"/agent/jobs/{other_job}/cancel"), 202)
    for index, raw in enumerate(contents, 1):
        ref = checked(client.post("/agent/artifacts", files={"file": (assignment.name, raw)}), 201)["artifact_ref"]
        uploaded.append(ref)
        expected.append({"alias": f"input_{index}", "filename": assignment.name, "artifact_ref": ref,
                         "snapshot_sha256": sha256(raw).hexdigest(), "size_bytes": len(raw)})
    assert len(set(uploaded)) == len({row["snapshot_sha256"] for row in expected}) == 2
    job = start(client, (FIXTURES / "A4.txt").read_text(encoding="utf-8").strip(),
                upload_refs=uploaded, search_allowed=False)
    assert engine.run_one()
    waiting = checked(client.get(f"/agent/jobs/{job}"))
    assert waiting["status"] == "waiting_user" and waiting["usage"]["compute_seconds"] == 0
    assert len(seen) == 2
    client.close()

    def after_restart(body):
        seen.append(body)
        assert working_files(body) == expected
        assert result_of(body, "read_assignment")["data"]["artifact_alias"] == "input_1"
        if len(seen) == 3:
            return reply(calls=[tool("solve_by_alias", "run_python", {
                "code": MODEL_CODE, "purpose": "solve", "input_artifact_refs": ["input_1"],
            })])
        solved = result_of(body, "solve_by_alias")
        assert solved["status"] == "succeeded", solved
        assert solved["usage"]["objective_evaluations"] is None
        assert solved["usage"]["evaluation_accounting"] == "unmetered"
        run = solved["data"]
        assert run["origin"] == "generated_code" and run["trusted"] is False
        return verify_call(run) if len(seen) == 4 else finish(body, run, "تخصیص با هزینهٔ ۹")

    engine, client = setup(tmp_path, after_restart, init=False)
    engine.recover()
    assert checked(client.get(f"/agent/jobs/{job}"))["usage"] == waiting["usage"]
    checked(client.post(f"/agent/jobs/{job}/messages",
                        json={"message": "فایل اول", "client_message_id": str(uuid4())}), 202)
    assert engine.run_one()
    report = saved_report(engine, client, job, seen, 5,
                          ["read_data", "read_data", "read_data", "read_data", "run_python", "verify_solution"])
    selected = report["facts"]["selected"]
    assert selected["check"]["objective_values"] == pytest.approx([9])
    assert {name for name, value in selected["candidate"]["values"].items() if value == 1} == {
        "xA_job2", "xB_job1", "xC_job3",
    }
    problem = report["facts"]["problem"]["problem"]
    assert problem["data_refs"] == [uploaded[0]]
    assert len(problem["constraints"]) == 6 and all(item["type"] == "binary" for item in problem["variables"])
    with assignment.open(newline="", encoding="utf-8-sig") as file:
        expected_coefficients = {f"x{row['worker']}_{name}": int(value) for row in csv.DictReader(file)
                                 for name, value in row.items() if name != "worker"}
    assert AgentProblem.model_validate(problem).objective_expressions[0].affine() == (0, expected_coefficients)
    assert report["usage"]["known_objective_evaluations"] == 1
    assert report["usage"]["evaluation_coverage"] == "partial"
    workspace = report["facts"]["workspace"]
    assert workspace["review_formulation"] is False
    recorded, = workspace["formulations"]
    assert recorded["origin"] == "post_python" and recorded["registered_at"]
    assert recorded["ref"] == selected["candidate"]["problem_ref"]
    assert workspace["submitted"]["files"] == expected
    html = client.get(f"/agent/jobs/{job}/report?format=html").text
    assert "صورت‌بندی ثبت‌شده پس از اجرای Python" in html
    assert "همین نسخه پیش از اجرا تأیید شد" not in html

    # Replay the stored solve batch from the same job. A fresh call would fail
    # immediately, even though its alias and generated code are still present.
    def unexpected_execution(*args, **kwargs):
        pytest.fail("A settled Python invocation was dispatched again")

    monkeypatch.setattr(engine.executor, "run", unexpected_execution)
    with engine.repo.transaction() as conn:
        original = conn.execute("SELECT message_id,result FROM agent_invocations WHERE job=? AND call_id=?",
                                (job, "solve_by_alias")).fetchone()
        state = db.get_job(conn, job)
        state["pending_batch"] = original["message_id"]
        db.update_job(conn, state)
    assert engine.dispatch_tools(job) == "model"
    assert checked(client.get(f"/agent/jobs/{job}/report")) == report
    assert checked(client.get(f"/agent/jobs/{job}"))["usage"] == report["usage"]
    with engine.repo.connect() as conn:
        retained = conn.execute("SELECT result FROM agent_invocations WHERE job=? AND call_id=?",
                                (job, "solve_by_alias")).fetchall()
    assert [row["result"] for row in retained] == [original["result"]]
    client.close()
