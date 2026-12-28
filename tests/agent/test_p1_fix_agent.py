"""Offline P1 review identity and model-visible tool replies."""
import json

import pytest

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.problems import numeric

from test_engine import checked, reply, result_of, setup, start, tool
from test_formulation_review import decision
from test_p1_config_identity import DE, _catalog, _solve_args


FINAL = {"kind": "final", "answer_type": "conceptual", "answer_markdown": "بررسی انجام شد."}


@pytest.mark.parametrize(("mutation", "code", "field"), [
    ("tool", "FORMULATION_REVIEW_CALL_CHANGED", "tool"),
    ("legacy", "CATALOG_CONFIGURATION_CHANGED", "solver_id"),
    ("scipy", "CATALOG_CONFIGURATION_CHANGED", "solver_id"),
    ("pair", "CATALOG_CONFIGURATION_CHANGED", "config_id"),
    ("seed", "FORMULATION_REVIEW_CALL_CHANGED", "arguments"),
])
def test_reviewed_call_rejects_changed_tool_method_pair_or_arguments(tmp_path, monkeypatch, mutation, code, field):
    sends = []

    def model(body):
        sends.append(body)
        return reply(calls=[tool("solve", "run_solver", _solve_args(config_id=alternate))])

    engine, client = setup(tmp_path, model)
    _, default, alternate = _catalog(engine)
    monkeypatch.setattr(engine.executor, "run", lambda *_: pytest.fail("the changed call was dispatched"))
    job = start(client, "ابتدا بازبینی کن.", review_formulation=True, budget_overrides={"model_calls": 1})
    assert engine.run_one()
    route = f"/agent/jobs/{job}"
    pending = checked(client.get(route))["review"]["pending"]
    assert pending["catalog_configuration"]["config_id"] == alternate
    if mutation == "tool":
        changed = tool("solve", "list_capabilities", {})
    elif mutation in ("legacy", "scipy"):
        solver = "de.original" if mutation == "legacy" else "scipy.minimize.slsqp"
        changed = tool("solve", "run_solver", _solve_args(solver_id=solver))
    else:
        updated = _solve_args(config_id=default) if mutation == "pair" else _solve_args(config_id=alternate, seed=7)
        changed = tool("solve", "run_solver", updated)
    with engine.repo.transaction() as conn:
        message = pending["assistant_message_id"]
        saved = next(row for row in db.messages(conn, job) if row["id"] == message)
        conn.execute("UPDATE agent_messages SET payload=? WHERE job=? AND id=?",
                     (db.dump({"role": "assistant", "content": saved["content"], "tool_calls": [changed]}), job, message))
    checked(client.post(route + "/review", json=decision(pending)), 202)
    assert len(sends) == 1
    assert engine.run_one()
    report = checked(client.get(route + "/report"))
    step, = report["facts"]["steps"]
    assert step["status"] == "rejected" and step["error"]["code"] == code
    assert step["error"]["details"]["field_path"] == field
    assert step["error"]["details"]["review_id"] == pending["review_id"]
    assert report["usage"]["known_objective_evaluations"] == report["usage"]["reserved_compute_seconds"] == 0
    assert report["usage"]["model_calls"] == 1 and report["usage"]["live_api_attempts"] == 0
    with engine.repo.connect() as conn:
        invocation, = conn.execute("SELECT * FROM agent_invocations WHERE job=?", (job,)).fetchall()
    assert invocation["reserved"] == 0 and invocation["ordinal"] is None
    assert invocation["message_id"] == pending["assistant_message_id"] and invocation["call_id"] == "solve"
    assert json.loads(invocation["arguments"])["formulation_review"] == {
        key: pending[key] for key in ("review_id", "problem_ref", "problem_sha256")
    }


def test_new_call_can_change_solver_on_the_reviewed_formulation(tmp_path, monkeypatch):
    sends, dispatched = [], []

    def numeric_fixture(operation, problem, args, *rest, **kwargs):
        dispatched.append((operation, args["solver_id"], args["config_id"], args["problem_ref"]))
        return {"status": "rejected", "error": {"code": "OFFLINE_FIXTURE", "message_fa": "توقف آزمون",
                                                "details": {}, "retryable": False},
                "data": {}, "usage": {"objective_evaluations": 0, "evaluation_accounting": "metered"}}

    def model(body):
        sends.append(body)
        if len(sends) == 1:
            return reply(calls=[tool("original", "run_solver", _solve_args(config_id=alternate))])
        if len(sends) == 2:
            assert result_of(body, "original")["error"]["code"] == "OFFLINE_FIXTURE"
            return reply(calls=[tool("independent", "run_solver", {
                "solver_id": "scipy.minimize.slsqp", "problem_ref": pending["problem_ref"], "evaluation_limit": 8,
            })])
        assert result_of(body, "independent")["error"]["code"] == "OFFLINE_FIXTURE"
        return reply(content=FINAL)

    engine, client = setup(tmp_path, model)
    _, _, alternate = _catalog(engine)
    monkeypatch.setattr(numeric, "execute", numeric_fixture)
    job = start(client, "صورت‌بندی ثابت را بررسی کن.", review_formulation=True)
    assert engine.run_one()
    route = f"/agent/jobs/{job}"
    pending = checked(client.get(route))["review"]["pending"]
    checked(client.post(route + "/review", json=decision(pending)), 202)
    assert len(sends) == 1 and not dispatched
    assert engine.run_one()
    assert dispatched == [
        ("run_solver", DE, alternate, pending["problem_ref"]),
        ("run_solver", "scipy.minimize.slsqp", None, pending["problem_ref"]),
    ]
    state = checked(client.get(route))
    assert state["status"] == "completed" and not state["review"]["pending"]
    assert len(state["review"]["history"]) == 1 and state["usage"]["model_calls"] == 3
    assert state["usage"]["known_objective_evaluations"] == state["usage"]["reserved_compute_seconds"] == 0


def test_catalog_validation_preserves_bounded_fields_on_the_model_wire(tmp_path, monkeypatch):
    turns = []
    example = "not-a-full-reference"
    cases = (
        ("short", _solve_args(config_id=example, **{f"extra{i}": "raw sentinel" for i in range(10)}),
         ["config_id"], "string_pattern_mismatch"),
        ("numeric", _solve_args(config_id=123), ["config_id"], "string_type"),
        ("seed", _solve_args(seed=-1), ["seed"], "greater_than_equal"),
        ("problem", _solve_args(problem=None), ["problem"], "value_error"),
        ("shape", _solve_args(problem={"variables": "raw sentinel"}), ["problem", "variables"], "list_type"),
    )

    def model(body):
        turns.append(body)
        if len(turns) == 1:
            return reply(calls=[tool(name, "run_solver", args) for name, args, *_ in cases])
        for name, _, field, error_type in cases:
            result = result_of(body, name)
            assert result["status"] == "rejected" and result["error"]["code"] == "INVALID_TOOL_ARGUMENTS"
            detail = result["error"]["details"]
            assert {"field": field, "type": error_type} in detail["fields"] and len(detail["fields"]) <= 8
            assert example not in db.dump(result) and "raw sentinel" not in db.dump(result)
            if field == ["config_id"]:
                assert "list_capabilities" in detail["repair_hint"] and "۶۴" in detail["repair_hint"]
        return reply(content=FINAL)

    engine, client = setup(tmp_path, model)
    monkeypatch.setattr(engine.executor, "run", lambda *_: pytest.fail("invalid inputs reached dispatch"))
    job = start(client, "این درخواست‌ها را بررسی کن.")
    assert engine.run_one() and len(turns) == 2
    state = checked(client.get(f"/agent/jobs/{job}"))
    assert state["usage"]["known_objective_evaluations"] == state["usage"]["reserved_compute_seconds"] == 0


def test_capability_envelopes_keep_exact_identity_and_forward_cursor(tmp_path, monkeypatch):
    turns, pages, cursors = [], [], []
    ids = ("a" * 64, "b" * 64, "c" * 64)

    def model(body):
        turns.append(body)
        turn = len(turns)
        cursor = None
        if turn > 1:
            call = f"page-{turn-1}"
            message = next(row for row in body["messages"] if row.get("tool_call_id") == call)
            assert len(message["content"]) <= 12_000
            page = result_of(body, call)["data"]
            pages.append(page)
            assert page["problem_limits"]["variables"] == 2000
            assert len(page["runtime"]["diagnostic"]) == 2800
            cursor = page["next_cursor"]
            if not cursor:
                return reply(content=FINAL)
            assert cursor not in cursors
            cursors.append(cursor)
        return reply(calls=[tool(f"page-{turn}", "list_capabilities",
                                 {"query": DE, "limit": 1 if turn > 1 else 3, "cursor": cursor})])

    engine, client = setup(tmp_path, model)
    capabilities = engine.executor.capabilities

    def cards(*args, **kwargs):
        result = capabilities(*args, **kwargs)
        if not kwargs.get("include_catalog", True):
            return result
        result["runtime"]["diagnostic"] = "D" * 2800
        result["items"] = [
            {"id": DE, "config_id": config_id, "catalog_hash": "d" * 64, "kind": "registered_solver",
             "is_default": index == 0, "available": True, "reason_code": None, "configuration_status": "qualified",
             "parameters": {"choice": "X" * (10_800 if index == 0 else 5), "pop_size": 30 + index}}
            for index, config_id in enumerate(ids)
        ]
        return result

    monkeypatch.setattr(engine.executor, "capabilities", cards)
    job = start(client, "فهرست را در چند صفحه بخوان.", budget_overrides={"model_calls": 4})
    assert engine.run_one() and len(turns) == 4
    first = pages[0]["items"][0]
    assert first["truncated"] and first["parameters"] == {"pop_size": 30} and first["parameter_count"] == 2
    assert first["parameter_previews"]["choice"].startswith('"XXX')
    assert first["id"] == DE and first["is_default"] and first["available"] and first["reason_code"] is None
    assert first["configuration_status"] == "qualified" and first["catalog_hash"] == "d" * 64
    assert [row["config_id"] for page in pages for row in page["items"]] == list(ids)
    assert [cursor.partition(":")[0] for cursor in cursors] == ["1", "2"]
    state = checked(client.get(f"/agent/jobs/{job}"))
    assert state["usage"]["live_api_attempts"] == 0


def test_reviewed_inline_problem_does_not_dispatch_with_mutated_stored_expression(tmp_path, monkeypatch):
    engine, client = setup(tmp_path, lambda _: reply(calls=[tool("solve", "run_solver", _solve_args(config_id=alternate))]))
    _, _, alternate = _catalog(engine)
    monkeypatch.setattr(engine.executor, "run", lambda *_: pytest.fail("the changed formulation reached dispatch"))
    job = start(client, "تابع را بازبینی کن.", review_formulation=True, budget_overrides={"model_calls": 1})
    route = f"/agent/jobs/{job}"
    assert engine.run_one()
    pending = checked(client.get(route))["review"]["pending"]
    with engine.repo.transaction() as conn:
        ref = pending["problem_ref"]
        row = conn.execute("SELECT payload FROM agent_refs WHERE job=? AND ref=?", (job, ref)).fetchone()
        payload = json.loads(row["payload"])
        payload["problem"]["objectives"][0]["expression"] = "x**2+y**2"
        conn.execute("UPDATE agent_refs SET payload=? WHERE job=? AND ref=?", (db.dump(payload), job, ref))
    checked(client.post(route + "/review", json=decision(pending)), 202)
    assert engine.run_one()
    report = checked(client.get(route + "/report"))
    step, = report["facts"]["steps"]
    assert step["status"] == "rejected" and step["error"]["code"] == "PROBLEM_SNAPSHOT_CHANGED"
    assert step["error"]["details"]["review_id"] == pending["review_id"]
    assert report["usage"]["known_objective_evaluations"] == report["usage"]["reserved_compute_seconds"] == 0
