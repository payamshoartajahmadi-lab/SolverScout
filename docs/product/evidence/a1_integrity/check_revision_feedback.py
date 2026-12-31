"""Use with PYTHONPATH=.:src:tests/agent. Real job API in-process, mock model, synthetic results only."""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
import socket

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.problems import numeric
from test_engine import QUADRATIC, setup, reply, tool, start, checked, result_of
from test_final_reference_feedback import _feedback


def forbidden(*args, **kwargs):
    raise AssertionError("A network or solver request was attempted")


def demo(tmp):
    old = QUADRATIC
    new = {**QUADRATIC, "objectives": [{"name": "f", "sense": "minimize", "expression": "(x+1)**2"}]}
    refs, messages, state = [], [], {}

    def evidence(ref, x, f):
        with engine.repo.transaction() as conn:
            c = db.add_ref(conn, job, "candidate", {"problem_ref": ref, "values": {"x": x}})
            r = db.add_ref(conn, job, "run", {"problem_ref": ref, "candidate_refs": [c]})
            v = db.add_ref(conn, job, "verification", {"problem_ref": ref, "target_ref": r, "candidate_refs": [c],
                           "candidates": [{"candidate_ref": c, "status": "verified_feasible", "objective_values": [f]}]})
        return dict(kind="final", answer_type="computed_result", answer_markdown="synthetic", problem_ref=ref,
                    result_refs=[r], verification_refs=[v])

    def model(body):
        messages.append(body)
        if len(messages) == 1:
            return reply(calls=[tool("one", "register_problem", {"problem": old})])
        if len(messages) == 2:
            first = result_of(body, "one")["data"]["problem_ref"]
            refs.append(evidence(first, 3, 2))
            return reply(calls=[tool("two", "register_problem", {"problem": new, "supersedes_ref": first})])
        if len(messages) == 3:
            second = result_of(body, "two")["data"]["problem_ref"]
            refs.append(evidence(second, -1, 0))
            return reply(content=refs[0])
        assert len(messages) == 4
        feedback = _feedback(body)
        state.update(feedback=feedback["code"], points_to_current=feedback["details"]["expected"] == refs[1]["problem_ref"])
        assert state["feedback"] == "FINAL_REVISION_MISMATCH" and state["points_to_current"]
        return reply(content=refs[1])

    engine, client = setup(tmp, model)
    job = start(client, "synthetic revision repair", budget_overrides={"model_calls": 4})
    assert engine.run_one()
    report = checked(client.get(f"/agent/jobs/{job}/report"))
    facts = report["facts"]
    state.update(status=report["status"], revision=facts["problem"]["revision"],
                 solution=facts["presentation"]["solution"], mock_messages=len(messages),
                 live_calls=report["usage"]["live_api_attempts"],
                 objective_evaluations=report["usage"]["known_objective_evaluations"],
                 tools=[step["tool"] for step in facts["steps"]], data="synthetic")
    assert report["final"]["problem_ref"] == facts["problem_ref"]
    assert state["status"] == "completed" and not state["live_calls"] and not state["objective_evaluations"]
    assert state["solution"] == {"x": -1} and state["revision"] == 2 and state["mock_messages"] == 4
    return state


if __name__ == "__main__":
    with TemporaryDirectory() as path, patch.object(socket.socket, "connect", forbidden), patch.object(numeric, "_execute_child", forbidden):
        print(json.dumps(demo(Path(path)), indent=2))
