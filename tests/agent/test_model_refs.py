"""Short references are a model convenience, never an alternative to job evidence."""
import json

import httpx
import pytest

from p_mc_optimizer.agent import adaptive_execution, model_refs, storage as db
from p_mc_optimizer.llm import credentials
from test_a2_cards import _cards, _done, _page
from test_a4_alias_workflow import SavedFixtureKeyring
from test_a4_review_protocol import BUDGET, REQUEST, REVISION
from test_answer_json import _L3
from test_engine import QUADRATIC, checked, reply, result_of, setup, start, tool
from test_final_reference_feedback import _feedback
from test_formulation_review import assert_waiting, decision
from test_local_workflow import select_local
from test_p1_config_identity import PROBLEM, _catalog
from test_p2_configuration_profile import _solver


def _state(body):
    return json.loads(body["messages"][-1]["content"].split("\n", 1)[1])


def test_bind_only_explicit_reference_fields_before_any_tool_in_the_turn():
    names = {"problem_1": "canonical", "profile_1": "profile-id", "candidate_1": "answer-id"}
    args = dict(problem_ref="problem_1", profile_ref="profile_1", card_ref="problem_1",
                adaptive_stage={"source_candidate_ref": "candidate_1"}, parameters={"nested": "problem_1"})
    calls = [tool("solve", "run_solver", args), tool("unknown", "list_capabilities", {"problem_ref": "problem_2"})]
    frozen = model_refs.bind_calls(calls, names)
    names["problem_2"] = "later"
    assert "problem_2" not in frozen
    parsed = json.loads(model_refs.expand_arguments("run_solver", db.dump(args), frozen))
    assert parsed == args | dict(problem_ref="canonical", profile_ref="profile-id",
                                 adaptive_stage={"source_candidate_ref": "answer-id"})
    script = {"problem_ref": "problem_1", "code": 'print("problem_1")', "input_artifact_refs": ["input_1"]}
    assert json.loads(model_refs.expand_arguments("run_python", db.dump(script), frozen)) == script | {
        "problem_ref": "canonical"}
    for raw in ('{"problem_ref":"problem_1","problem_ref":"problem_2"}', '{"problem_ref":', '[]'):
        assert model_refs.expand_arguments("run_solver", raw, frozen) == raw


def test_unknown_reference_never_guesses_active_or_foreign_and_feedback_is_actionable(tmp_path):
    calls = []
    foreign = iter((reply(calls=[tool("first", "register_problem", {"problem": QUADRATIC})]), _done()))

    def model(body):
        if _state(body)["job"] == other:
            return next(foreign)
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("r", "register_problem", {"problem": QUADRATIC}),
                                tool("early", "list_capabilities", {"problem_ref": "problem_1"})])
        state = _state(body)
        alias = state["active_problem_alias"]
        assert alias == "problem_1" == state["latest_problem"]["alias"]
        if len(calls) == 2:
            assert result_of(body, "r")["data"]["problem_alias"] == alias
            assert result_of(body, "early")["error"]["code"] == "INVALID_REFERENCE"
            ref = state["active_problem_ref"]
            typo = ref[:-1] + ("a" if ref[-1] != "a" else "b")
            return reply(calls=[tool(str(i), "list_capabilities", {"problem_ref": x})
                                for i, x in enumerate((typo, "problem_2", "problem_01", other_ref))])
        if len(calls) == 3:
            for i in range(4):
                err = result_of(body, str(i))["error"]
                assert err["code"] == "INVALID_REFERENCE"
                assert err["details"]["field_path"] == "problem_ref"
                assert err["details"]["active_problem_alias"] == alias
            return _page(alias)
        assert result_of(body, "cards")["status"] == "succeeded"
        return _done()

    engine, client = setup(tmp_path, model)
    other = start(client, "دیگر")
    assert engine.run_one()
    other_ref = engine.get(other)["active_problem_ref"]
    job = start(client, "بررسی شناسه")
    assert engine.run_one()
    with engine.repo.connect() as conn:
        current = model_refs.for_job(conn, job)["problem_1"]
        assert current != model_refs.for_job(conn, other)["problem_1"] == other_ref
        rows = list(conn.execute("SELECT * FROM agent_invocations WHERE job=? ORDER BY rowid", (job,)))
        assert json.loads(json.loads(rows[-1]["arguments"])["raw"])["problem_ref"] == current
        assert [r["status"] for r in rows] == ["succeeded", *(["rejected"] * 5), "succeeded"]
    assert len(calls) == 4


def test_alias_paired_request_native_hash_and_two_independent_charges(tmp_path, monkeypatch):
    attempts = _solver(monkeypatch)
    calls = []

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return reply(calls=[tool("r", "register_problem", {"problem": PROBLEM})])
        if len(calls) == 2:
            return _page(result_of(body, "r")["data"]["problem_alias"])
        if len(calls) == 3:
            cards = _cards(body)
            return reply(calls=[tool("pair", "run_solver", {
                "problem_ref": _state(body)["active_problem_alias"],
                "comparison": {"card_refs": [cards[first], cards[second]], "evaluation_limit": 500,
                               "time_limit_seconds": 10, "reason": "دو پیکربندی مجاز را مقایسه کن."}})])
        assert result_of(body, "pair")["data"]["comparison_status"] == "COMPLETE"
        assert [r["alias"] for r in _state(body)["refs"] if r["kind"] == "run"] == ["run_1", "run_2"]
        return _done()

    engine, client = setup(tmp_path, model)
    _, first, second = _catalog(engine)
    job = start(client, "مقایسه", execution_policy="adaptive_v1", search_allowed=False,
                budget_overrides={"model_calls": 8, "objective_evaluations": 1501})
    assert engine.run_one()
    with engine.repo.connect() as conn:
        batch = next(m for m in db.messages(conn, job) if m.get("tool_calls", [{}])[0].get("id") == "pair")
        native = batch["tool_calls"]
        assert json.loads(native[0]["function"]["arguments"])["problem_ref"] == "problem_1"
        plans = db.refs(conn, job, "execution_plan")
        assert len(plans) == len(attempts) == 2
        assert all(p["comparison_pair"]["request_sha256"] == db.digest(native) and
                   p["problem_ref"] == batch["ref_bindings"]["problem_1"] for p in plans)
    assert engine.get(job)["report"]["usage"]["known_objective_evaluations"] == 1000


@pytest.mark.parametrize("target", ["run_1", "candidate_1"])
def test_alias_review_restart_solve_verify_math_at_last_send(tmp_path, monkeypatch, target):
    keyring = SavedFixtureKeyring()
    monkeypatch.setattr(credentials, "_keyring_backend", lambda: keyring)
    calls = []
    raw = (_L3.replace("4b9067b7-2f06-4398-b5e2-32f42e0cd1f1", "problem_2")
           .replace("89691a3f-f574-4020-a4c7-a0b0829f433a", target)
           .replace("708cfec8-cb7e-4db8-9964-d2b2da18473f", "verification_1"))

    def model(body):
        calls.append(body)
        n = len(calls)
        if n == 1:
            return reply(calls=[tool("first", "register_problem", {"problem": QUADRATIC})])
        alias = _state(body)["active_problem_alias"]
        if n in (2, 5):
            return reply(calls=[tool(f"list{n}", "list_capabilities", {
                "problem_ref": alias, "query": "scipy.minimize.slsqp"})])
        if n in (3, 6):
            rows = result_of(body, f"list{n-1}")["data"]["items"]
            card = next(r["card_ref"] for r in rows if r["id"] == "scipy.minimize.slsqp")
            return reply(calls=[tool(f"solve{n}", "run_solver", dict(problem_ref=alias, card_ref=card,
                        time_limit_seconds=30, evaluation_limit=100))])
        if n == 4:
            assert alias == "problem_1"
            assert result_of(body, "solve3")["error"]["code"] == "FORMULATION_REVISION_REQUESTED"
            updated = QUADRATIC | {"variables": [QUADRATIC["variables"][0] | {"upper": 1}]}
            return reply(calls=[tool("revise", "register_problem", {"problem": updated, "supersedes_ref": alias})])
        assert alias == "problem_2"
        if n == 7:
            solved = result_of(body, "solve6")["data"]
            assert solved["run_alias"] == "run_1" and solved["candidate_aliases"] == ["candidate_1"]
            return reply(calls=[tool("verify", "verify_solution", {"problem_ref": alias, "target_ref": target})])
        assert n == 8 and result_of(body, "verify")["data"]["verification_alias"] == "verification_1"
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": raw}}]})

    engine, client = setup(tmp_path, model, storage_mode="os_keyring")
    select_local(client)
    job = start(client, REQUEST, review_formulation=True, search_allowed=False, web_allowed=False,
                execution_policy="adaptive_v1", fixed_method_requested=True, budget_overrides=BUDGET)
    path = f"/agent/jobs/{job}"
    for rev, action in enumerate(("revise", "approve"), 1):
        assert engine.run_one()
        state = assert_waiting(client, job, calls=3*rev, tools=2*rev)
        assert state["usage"]["known_objective_evaluations"] == 0
        pending = state["review"]["pending"]
        assert pending["revision"] == rev and pending["problem_ref"] == state["workspace"]["active_problem_ref"]
        engine, client = setup(tmp_path, model, init=False)
        engine.recover()
        assert not engine.run_one()
        data = decision(pending, action, REVISION if rev == 1 else None) | {"revision": rev}
        assert client.post(path+"/review", json=data | {"problem_ref": f"problem_{rev}"}).status_code == 409
        checked(client.post(path+"/review", json=data), 202)
    assert engine.run_one() and len(calls) == 8
    report = checked(client.get(path+"/report"))
    assert report["termination_reason"] == "final_answer" and report["narrative_origin"] == "llm"
    assert report["usage"]["live_api_attempts"] == 0
    assert report["final"]["problem_ref"] == pending["problem_ref"]
    assert r"\(x\in[-10,1]\)" in report["answer_markdown"]
    assert "<math" in client.get(path+"/report?format=html").text
    selected = report["facts"]["selected"]
    assert selected["candidate"]["values"]["x"] == pytest.approx(1, abs=1e-6)
    assert selected["check"]["objective_values"] == pytest.approx([6], abs=1e-6)
    assert report["final"]["result_refs"] == [selected[target.split("_")[0]]["ref"]]
    assert report["final"]["verification_refs"] == [selected["verification_ref"]]
    with engine.repo.connect() as conn:
        last = conn.execute("SELECT * FROM agent_model_calls WHERE job=? ORDER BY rowid DESC LIMIT 1", (job,)).fetchone()
        assert json.loads(last["metadata"])["local_json_repair"] == "latex_escape"
        assert json.loads(last["response"])["raw"]["choices"][0]["message"]["content"] == raw
        assert json.loads(db.messages(conn, job)[-1]["content"]) == report["final"]


def test_malformed_math_cannot_authorize_a_fabricated_result(tmp_path):
    calls = []

    def model(body):
        calls.append(body)
        if len(calls) == 1:
            return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": _L3}}]})
        assert _feedback(body)["code"] == "INVALID_REFERENCE"
        return _done()

    engine, client = setup(tmp_path, model)
    job = start(client, "سؤال", budget_overrides={"model_calls": 2})
    assert engine.run_one() and len(calls) == 2
    assert not engine.get(job)["report"]["facts"]["selected"]



def test_old_problem_alias_never_redirects_and_invalid_final_offers_live_names(tmp_path):
    calls = []

    def model(body):
        calls.append(body)
        n = len(calls)
        if n == 1:
            return reply(calls=[tool("a", "register_problem", {"problem": QUADRATIC})])
        if n == 2:
            return reply(calls=[tool("b", "register_problem", {
                "supersedes_ref": "problem_1", "problem": QUADRATIC | {"title": "نسخهٔ دوم"}})])
        assert _state(body)["active_problem_alias"] == "problem_2"
        if n == 3:
            return _page("problem_1")
        if n == 4:
            assert result_of(body, "cards")["error"]["code"] == "MODEL_REVISION_CONFLICT"
            return reply(content=dict(kind="final", answer_type="partial_result", answer_markdown="توقف",
                                      problem_ref="problem_3"))
        assert n == 5
        feedback = _feedback(body)
        assert feedback["code"] == "INVALID_REFERENCE"
        assert feedback["details"]["allowed_aliases"] == ["problem_2", "problem_1"]
        return reply(content=dict(kind="final", answer_type="partial_result", answer_markdown="توقف",
                                  problem_ref="problem_2"))

    engine, client = setup(tmp_path, model)
    job = start(client, "تغییر مدل", budget_overrides={"model_calls": 5})
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    assert len(calls) == 5 and report["termination_reason"] == "final_answer"
    assert report["final"]["problem_ref"] == report["facts"]["problem"]["ref"]
    assert report["facts"]["problem"]["revision"] == 2
    assert report["usage"]["known_objective_evaluations"] == 0


def test_large_context_keeps_aliases_and_links_without_mutating_records():
    from p_mc_optimizer.agent.context import bounded_context

    ids = [f"00000000-0000-0000-0000-{i:012}" for i in range(309)]
    state = {"refs": [{"ref": ids[0], "kind": "run", "candidate_refs": ids[1:], "alias": "run_1"},
                      *[{"ref": ref, "kind": "candidate", "alias": f"candidate_{i}"}
                        for i, ref in enumerate(ids[1:], 1)]]}
    before = db.digest(state)
    large = bounded_context([], state, 64000)
    assert _state({"messages": large}) == state
    cap = len(db.dump(large)) - 1
    compact = bounded_context([], state, cap)
    assert len(db.dump(compact)) <= cap
    rows = _state({"messages": compact})["refs"]
    assert len(rows) == 309 and rows[0]["candidate_refs"] == [row["alias"] for row in rows[1:]]
    assert db.digest(state) == before
    with pytest.raises(ValueError, match="CONTEXT_BUDGET_EXHAUSTED"):
        bounded_context([], state, 1000)
