"""Offline model-wire fixtures exercising actual API, SQLite and numeric workers."""
import json
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from p_mc_optimizer.api import create_app
from p_mc_optimizer.agent import storage as db

TOKEN = "agent-test-only-instance-secret"
SECRET = "agent-test-only-provider-secret"
HEADERS = {"X-PMC-Internal-Token": TOKEN, "X-PMC-Agent-Session": "test-session-with-unique-upload-ownership"}
PROFILE = {"preset": "custom_openai_compatible", "base_url": "https://provider.example.test/v1",
           "model": "offline-tool-fixture", "protocol": "chat_completions_v1", "response_mode": "json_schema",
           "token_limit_field": "max_completion_tokens", "max_output_tokens": 4096,
           "connection_test_max_output_tokens": 256, "request_timeout_seconds": 5}
QUADRATIC = {"title": "تک متغیره", "variables": [{"name": "x", "type": "real", "lower": -10, "upper": 10}],
             "objectives": [{"name": "f", "sense": "minimize", "expression": "(x-3)**2+2"}]}
PRODUCTION = {"title": "تولید", "variables": [{"name": v, "type": "integer", "lower": 0} for v in ("A", "B")],
              "objectives": [{"name": "profit", "sense": "maximize", "expression": "30*A+50*B"}],
              "constraints": [{"name": "r1", "lhs": "2*A+B", "relation": "le", "rhs": "8"},
                              {"name": "r2", "lhs": "A+3*B", "relation": "le", "rhs": "8"}]}


def reply(*, content=None, calls=None):
    message = {"role": "assistant", "content": None if content is None else json.dumps(content, ensure_ascii=False)}
    if calls is not None:
        message["tool_calls"] = calls
    return httpx.Response(200, json={"choices": [{"message": message, "finish_reason": "tool_calls" if calls else "stop"}],
                                    "usage": {"prompt_tokens": 40, "completion_tokens": 15}})


def tool(identity, name, arguments):
    return {"id": identity, "type": "function", "function": {"name": name, "arguments": json.dumps(arguments)}}


def checked(response, status=200):
    assert response.status_code == status, response.text
    return response.json()


def setup(path, model, *, init=True, storage_mode="session"):
    def send(request):
        assert request.headers["Authorization"] == f"Bearer {SECRET}"
        body = json.loads(request.content)
        assert SECRET not in request.content.decode() and TOKEN not in request.content.decode()
        assert "response_format" not in body
        return model(body)
    app = create_app(path, TOKEN, transport=httpx.MockTransport(send), agent_autostart=False)
    client = TestClient(app, headers=HEADERS)
    if init:
        binding = checked(client.put("/settings/llm/profile", json={**PROFILE, "expected_revision": None}))
        checked(client.put("/settings/llm/credential", json={
            "profile_id": binding["profile"]["profile_id"], "profile_revision": binding["profile"]["revision"],
            "expected_credential_generation": binding["credential_status"]["credential_generation"],
            "api_key": SECRET, "storage_mode": storage_mode, "target_job_id": None,
        }))
    return app.state.agent, client


def result_of(body, identity):
    row = next(x for x in reversed(body["messages"]) if x["role"] == "tool" and x["tool_call_id"] == identity)
    return json.loads(row["content"])


def start(client, message, **kwargs):
    return checked(client.post("/agent/jobs", json={"message": message, **kwargs}), 202)["job_id"]


def test_a1_same_agent_actual_solve_verify_and_saved_report(tmp_path):
    calls = []
    def model(body):
        calls.append(body)
        assert {entry["function"]["name"] for entry in body["tools"]} == {
            "list_capabilities", "search_sources", "read_source", "read_data", "register_problem",
            "run_solver", "run_python", "verify_solution",
        }
        if len(calls) == 1:
            return reply(calls=[tool("s", "run_solver", {"problem": QUADRATIC, "solver_id": "scipy.minimize.slsqp"})])
        solved = result_of(body, "s")
        assert solved["status"] == "succeeded", solved
        data = solved["data"]
        if len(calls) == 2:
            return reply(calls=[tool("v", "verify_solution", {"target_ref": data["run_ref"],
                                                             "problem_ref": data["problem_ref"]})])
        verification = result_of(body, "v")
        assert verification["data"]["verification_status"] == "verified_feasible", verification
        return reply(content={"kind": "final", "answer_type": "computed_result",
                              "answer_markdown": "کمینه به دست آمد.", "problem_ref": data["problem_ref"],
                              "result_refs": [data["run_ref"]],
                              "verification_refs": [verification["data"]["verification_ref"]], "source_refs": []})
    engine, client = setup(tmp_path, model)
    job = start(client, "تابع (x-3)**2+2 را کمینه کن. از جست‌وجوی منابع استفاده نکن.")
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["termination_reason"] == "final_answer", report
    assert [row["tool"] for row in report["facts"]["steps"]] == ["run_solver", "verify_solution"]
    selected = report["facts"]["selected"]
    assert abs(selected["candidate"]["values"]["x"] - 3) <= 1e-4
    assert abs(selected["check"]["objective_values"][0] - 2) <= 1e-8
    assert report["usage"]["known_objective_evaluations"] == 6
    html = client.get(f"/agent/jobs/{job}/report?format=html")
    assert html.status_code == 200 and "گزارش ذخیره‌شده" in html.text
    assert len(calls) == 3 and not engine.run_one()
    assert SECRET not in json.dumps(report)


def test_a5_wait_restart_answer_same_job_and_integer_solve(tmp_path, monkeypatch):
    from p_mc_optimizer.llm import credentials

    class KeyringFixture:
        def __init__(self):
            self.values = {}
        def set_password(self, service, ref, key):
            self.values[(service, ref)] = key
        def get_password(self, service, ref):
            return self.values.get((service, ref))

    backend = KeyringFixture()
    monkeypatch.setattr(credentials, "_keyring_backend", lambda: backend)
    calls = []
    def before(body):
        calls.append(body)
        return reply(content={"kind": "ask_user", "message_fa": "ظرفیت را وارد کنید.",
                              "questions": [{"id": "M", "text_fa": "M چقدر است؟"}]})
    engine, client = setup(tmp_path, before, storage_mode="os_keyring")
    job = start(client, "بیشینه کردن 30*A+50*B با دو قید. مقدار M هنوز اعلام نشده.", budget_overrides={"model_calls": 8})
    engine.run_one()
    waiting = checked(client.get(f"/agent/jobs/{job}"))
    assert waiting["status"] == "waiting_user" and waiting["usage"]["tool_invocations"] == 0
    assert not engine.run_one() and len(calls) == 1

    def after(body):
        calls.append(body)
        assert any("M برابر 8 است" in (row["content"] or "") for row in body["messages"])
        if len(calls) == 2:
            return reply(calls=[tool("solve_m", "run_solver", {"problem": PRODUCTION, "solver_id": "scipy.milp.highs"})])
        data = result_of(body, "solve_m")["data"]
        if len(calls) == 3:
            return reply(calls=[tool("verify_m", "verify_solution",
                                     {"problem_ref": data["problem_ref"], "target_ref": data["run_ref"]})])
        ver = result_of(body, "verify_m")["data"]
        return reply(content={"kind": "final", "answer_type": "computed_result", "answer_markdown": "سود ۱۶۰",
                              "problem_ref": data["problem_ref"], "result_refs": [data["run_ref"]],
                              "verification_refs": [ver["verification_ref"]], "source_refs": []})

    restarted, client = setup(tmp_path, after, init=False)
    restarted.recover()
    message = {"client_message_id": str(uuid4()), "message": "M برابر 8 است"}
    for _ in range(2):
        checked(client.post(f"/agent/jobs/{job}/messages", json=message), 202)
    restarted.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["usage"]["model_calls"] == 4 and report["usage"]["tool_invocations"] == 2
    assert report["facts"]["selected"]["candidate"]["values"] == {"A": 2, "B": 2}
    assert report["facts"]["selected"]["check"]["objective_values"] == [160]


def test_invalid_batch_no_dispatch_and_budget_batch_protocol(tmp_path):
    seen = []
    def model(body):
        seen.append(body)
        if len(seen) == 1:
            return reply(calls=[tool("dup", "list_capabilities", {}), tool("dup", "list_capabilities", {})])
        if len(seen) == 2:
            assert not any("tool_calls" in row for row in body["messages"])
            return reply(calls=[tool("first", "search_sources", {"query": "DE"}),
                                tool("next", "list_capabilities", {})])
        assert result_of(body, "first")["status"] == "rejected"
        extra = result_of(body, "next")
        assert extra["invocation_id"] is None and extra["error"]["code"] == "BUDGET_EXHAUSTED"
        return reply(content={"kind": "final", "answer_type": "conceptual", "answer_markdown": "توضیح"})
    engine, client = setup(tmp_path, model)
    job = start(client, "آزمون محدودیت", search_allowed=False, budget_overrides={"tool_invocations": 1})
    engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert report["usage"]["tool_invocations"] == report["usage"]["unadmitted_tool_calls"] == 1
    assert report["usage"]["model_calls"] == 3 and report["termination_reason"] == "final_answer"
    assert len(seen) == 3
    with engine.repo.connect() as conn:
        assert len(db.messages(conn, job)) == 6


def test_a4_upload_ownership_read_and_no_host_fallback(tmp_path):
    seen = []
    def model(body):
        seen.append(body)
        if len(seen) == 1:
            return reply(calls=[tool("data", "read_data", {"artifact_ref": ref, "operation": "read"}),
                               tool("python", "run_python", {"code": "raise Exception()", "purpose": "solve"})])
        assert result_of(body, "data")["data"]["rows"][0] == ["A", "9", "2", "7"]
        assert result_of(body, "python")["error"]["code"] == "COMPUTE_RUNTIME_UNAVAILABLE"
        return reply(content={"kind": "final", "answer_type": "partial_result", "answer_markdown": "Docker لازم است."})
    engine, client = setup(tmp_path, model)
    from unittest.mock import patch
    payload = b"worker,job1,job2,job3\nA,9,2,7\nB,6,4,3\nC,5,8,1\n"
    ref = checked(client.post("/agent/artifacts", files={"file": ("assignment.csv", payload)}), 201)["artifact_ref"]
    wrong_session = client.post("/agent/jobs", json={"message": "data", "upload_refs": [ref]},
                                headers={**HEADERS, "X-PMC-Agent-Session": "different-user-interface-session"})
    assert wrong_session.status_code == 409
    job = start(client, "داده را بخوان", upload_refs=[ref])
    with patch("p_mc_optimizer.agent.compute.docker_runner.health",
               return_value={"available": False, "reason_code": "DOCKER_CLI_UNAVAILABLE"}):
        engine.run_one()
    state = checked(client.get(f"/agent/jobs/{job}"))
    assert state["status"] == "completed" and state["usage"]["compute_seconds"] == 0
