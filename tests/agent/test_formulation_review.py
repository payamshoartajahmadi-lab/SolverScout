"""Offline end-to-end checks for the durable formulation review boundary."""
import json

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.llm import credentials

from test_engine import QUADRATIC, checked, reply, result_of, setup, start, tool
from test_local_workflow import select_local

REVISED = QUADRATIC | {"objectives": [{"name": "f", "sense": "minimize", "expression": "(x-5)**2+1"}]}
PYTHON_CANDIDATE = """import json
from pathlib import Path
Path("result.json").write_text(json.dumps({
    "summary": "fixture",
    "candidates": [{"values": {"x": 3}, "reported_objective_values": [2]}],
    "artifacts": [],
}))
"""


def decision(pending, action="approve", comment=None):
    return {key: pending[key] for key in ("review_id", "problem_ref", "problem_sha256")} | {
        "decision": action, "comment": comment,
    }


def current(client, job):
    return checked(client.get(f"/agent/jobs/{job}"))


def assert_waiting(client, job, *, calls, tools):
    state = current(client, job)
    assert state["status"] == "waiting_review" and state["review_formulation"]
    assert state["usage"]["model_calls"] == calls
    assert state["usage"]["tool_invocations"] == tools
    assert state["usage"]["reserved_compute_seconds"] == 0
    assert state["review"]["pending"]
    return state


def test_review_wait_restart_and_exact_batch_once(tmp_path, monkeypatch):
    class KeyringFixture:
        def __init__(self):
            self.values = {}

        def set_password(self, service, ref, key):
            self.values[(service, ref)] = key

        def get_password(self, service, ref):
            return self.values.get((service, ref))

    keyring = KeyringFixture()
    monkeypatch.setattr(credentials, "_keyring_backend", lambda: keyring)
    sends = []
    arguments = {"problem": QUADRATIC | {"data_refs": ["input_1"]}, "solver_id": "scipy.minimize.slsqp"}

    def before(body):
        sends.append(body)
        assert json.loads(body["messages"][-1]["content"].split("\n", 1)[1])["review_formulation"]
        return reply(calls=[tool("read", "read_data", {"artifact_ref": "input_1", "operation": "read"}),
                            tool("pending", "run_solver", arguments)])

    engine, client = setup(tmp_path, before, storage_mode="os_keyring")
    upload = checked(client.post("/agent/artifacts", files={"file": ("sample.csv", b"x\n3\n")}), 201)
    job = start(client, "تابع درجه دو را حل کن.", upload_refs=[upload["artifact_ref"]], review_formulation=True)
    assert engine.run_one()
    waiting = assert_waiting(client, job, calls=1, tools=1)
    pending = waiting["review"]["pending"]
    assert pending["revision"] == 1 and pending["tool_call_id"] == "pending"
    assert pending["files"][0]["snapshot_sha256"] == upload["sha256"]
    assert waiting["usage"]["compute_seconds"] == 0 and not engine.run_one()
    assert client.post(f"/agent/jobs/{job}/messages",
                       json={"client_message_id": "not-a-review", "message": "تایید"}).status_code == 409

    def after(body):
        sends.append(body)
        assert result_of(body, "read")["data"]["rows"] == [["3"]]
        result = result_of(body, "pending")
        assert result["status"] == "succeeded", result
        data = result["data"]
        assert data["problem_ref"] == pending["problem_ref"]
        if len(sends) == 2:
            return reply(calls=[tool("verify", "verify_solution", {
                "target_ref": data["run_ref"], "problem_ref": pending["problem_ref"],
            })])
        verification = result_of(body, "verify")["data"]
        return reply(content={"kind": "final", "answer_type": "computed_result", "answer_markdown": "جواب تأیید شد.",
                              "problem_ref": data["problem_ref"], "result_refs": [data["run_ref"]],
                              "verification_refs": [verification["verification_ref"]]})

    restarted, client = setup(tmp_path, after, init=False)
    restarted.recover()
    assert assert_waiting(client, job, calls=1, tools=1)["review"]["pending"] == pending
    assert not restarted.run_one()
    assert client.post(f"/agent/jobs/{job}/review", json=decision(pending) | {"problem_sha256": "0"*64}).status_code == 409
    for _ in range(2):
        checked(client.post(f"/agent/jobs/{job}/review", json=decision(pending)), 202)
    assert current(client, job)["usage"] == waiting["usage"]
    assert len(sends) == 1 and restarted.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["usage"]["model_calls"] == 3 and report["usage"]["tool_invocations"] == 3
    assert report["facts"]["selected"]["check"]["objective_values"] == [2]
    with restarted.repo.connect() as conn:
        invoked = conn.execute("SELECT arguments FROM agent_invocations WHERE job=? AND tool='run_solver'", (job,)).fetchall()
    assert len(invoked) == 1
    assert json.loads(invoked[0]["arguments"])["formulation_review"] == {
        key: pending[key] for key in ("review_id", "problem_ref", "problem_sha256")
    }
    checked(client.post(f"/agent/jobs/{job}/review", json=decision(pending)), 202)
    assert not restarted.run_one()


def test_revision_reroutes_without_executing_old_batch(tmp_path, monkeypatch):
    calls = []

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("missing", "run_python", {"code": "raise AssertionError()", "purpose": "prepare_data"})])
        if len(calls) == 2:
            error = result_of(body, "missing")["error"]
            assert error["code"] == "FORMULATION_REQUIRED_FOR_REVIEW"
            assert error["details"]["expected"] == ["problem", "problem_ref"]
            return reply(calls=[tool("old-python", "run_python", {
                "problem": QUADRATIC, "code": "raise AssertionError()", "purpose": "plot",
            }), tool("old-solver", "run_solver", {"problem": QUADRATIC, "solver_id": "scipy.minimize.slsqp"})])
        assert result_of(body, "old-python")["error"]["code"] == "FORMULATION_REVISION_REQUESTED"
        assert result_of(body, "old-solver")["error"]["code"] == "FORMULATION_REVISION_REQUESTED"
        assert any(row["content"] == "مرکز تابع را ۵ بگذار." for row in body["messages"])
        return reply(calls=[tool("revised", "run_python", {"problem": REVISED, "code": PYTHON_CANDIDATE, "purpose": "analyze"})])

    engine, client = setup(tmp_path, model)
    select_local(client)
    executed = []
    monkeypatch.setattr(engine.executor, "run", lambda *args: executed.append(args))
    job = start(client, "صورت‌بندی را بازبینی کن.", review_formulation=True)
    assert engine.run_one()
    pending = assert_waiting(client, job, calls=2, tools=1)["review"]["pending"]
    for _ in range(2):
        checked(client.post(f"/agent/jobs/{job}/review",
                            json=decision(pending, "revise", "مرکز تابع را ۵ بگذار.")), 202)
    assert engine.run_one()
    state = assert_waiting(client, job, calls=3, tools=1)
    assert state["review"]["pending"]["revision"] == 2
    assert state["review"]["pending"]["problem_sha256"] != pending["problem_sha256"]
    assert not executed
    assert client.post(f"/agent/jobs/{job}/review", json=decision(pending)).status_code == 409
    checked(client.post(f"/agent/jobs/{job}/cancel"), 202)
    assert client.post(f"/agent/jobs/{job}/review", json=decision(state["review"]["pending"])).status_code == 409
    assert current(client, job)["status"] == "cancelled" and not engine.run_one()


def test_new_revision_requires_approval_and_python_cannot_replace_it(tmp_path):
    calls = []

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("first", "run_python", {
                "problem": QUADRATIC, "code": PYTHON_CANDIDATE, "purpose": "analyze",
            })])
        if len(calls) == 2:
            assert result_of(body, "first")["status"] == "succeeded"
            changed = PYTHON_CANDIDATE.replace('"summary": "fixture",', '"summary": "fixture",\n'
                                               f'    "proposed_problem": {QUADRATIC!r},')
            return reply(calls=[tool("next", "run_python", {"problem": REVISED, "code": changed, "purpose": "solve"})])
        mismatch = result_of(body, "next")
        assert mismatch["status"] == "failed"
        assert mismatch["error"]["code"] == "PROBLEM_REVISION_MISMATCH"
        assert mismatch["data"]["candidate_refs"] == []
        return reply(content={"kind": "final", "answer_type": "partial_result", "answer_markdown": "Python مدل را تغییر داد."})

    engine, client = setup(tmp_path, model)
    select_local(client)
    job = start(client, "دو مدل پشت سر هم.", review_formulation=True)
    assert engine.run_one()
    first = assert_waiting(client, job, calls=1, tools=0)["review"]["pending"]
    checked(client.post(f"/agent/jobs/{job}/review", json=decision(first)), 202)
    assert engine.run_one()
    pause = assert_waiting(client, job, calls=2, tools=1)
    second = pause["review"]["pending"]
    assert second["revision"] == 2
    checked(client.post(f"/agent/jobs/{job}/review", json=decision(first)), 202)
    assert not engine.run_one()
    checked(client.post(f"/agent/jobs/{job}/review", json=decision(second)), 202)
    assert engine.run_one()
    assert current(client, job)["usage"]["tool_invocations"] == 2
    with engine.repo.connect() as conn:
        versions = db.refs(conn, job, "problem")
    assert [version["ref"] for version in versions] == [first["problem_ref"], second["problem_ref"]]


def test_altered_upload_cannot_continue_approved_dispatch(tmp_path):
    calls = []

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("bound", "run_solver", {
                "problem": QUADRATIC | {"data_refs": ["input_1"]}, "solver_id": "scipy.minimize.slsqp",
            })])
        error = result_of(body, "bound")
        assert error["status"] == "rejected" and error["error"]["code"] == "ARTIFACT_SNAPSHOT_CHANGED"
        return reply(content={"kind": "final", "answer_type": "partial_result", "answer_markdown": "فایل تغییر کرده است."})

    engine, client = setup(tmp_path, model)
    upload = checked(client.post("/agent/artifacts", files={"file": ("sample.csv", b"x\n3\n")}), 201)
    job = start(client, "مدل متصل به فایل", upload_refs=[upload["artifact_ref"]], review_formulation=True)
    assert engine.run_one()
    pending = assert_waiting(client, job, calls=1, tools=0)["review"]["pending"]
    with engine.repo.connect() as conn:
        artifact = db.get_ref(conn, job, upload["artifact_ref"], {"artifact"})
    engine.executor.artifact_path(artifact).write_bytes(b"x\n4\n")
    checked(client.post(f"/agent/jobs/{job}/review", json=decision(pending)), 202)
    assert engine.run_one()
    assert current(client, job)["usage"]["compute_seconds"] == 0
