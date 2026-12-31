"""Independent P11-04 audit. Run from SolverScout root with PYTHONPATH=.:src.
Only the in-memory fixture builder supplies artificial data. No product file changes.
Exit 1 denotes an acceptance failure. JSON is written to stdout.
"""
from collections import Counter
from contextlib import ExitStack
from unittest.mock import patch
import json
import sys
import socket

from scripts import p11_replay as s
from p_mc_optimizer.agent import adaptive_binding as binding, storage as db
from p_mc_optimizer.agent.assistant import _selection_evidence
from p_mc_optimizer.agent.compute import local_runner
from p_mc_optimizer.agent.problems import mealpy_solver, numeric

FIELDS = ("base_config_id", "effective_config_id", "runtime_fingerprint", "implementation_id")


def forbidden(*args, **kwargs):
    raise RuntimeError("No computation or network authorized")


def probe(end, mode, owner=None, field=None):
    original_add, original_card, original_settle = db.add_ref, s._card, s._settle
    change = {}

    def add(conn, job, kind, payload, **kw):
        if mode == "run" and kind == "run" and payload["invocation_id"] == owner:
            value = {"implementation_id": s.ABC if owner in ("pilot-0", "main") else s.DE,
                     "solver_version": "0.0.1"}.get(field, db.digest(["foreign", field]))
            change.update(before=payload[field], after=value)
            # One field at the source. It reaches both the run and its invocation.
            payload[field] = value
        return original_add(conn, job, kind, payload, **kw)

    def card(name):
        item = original_card(name)
        if mode == "mixed_versions" and name == s.ABC:
            change.update(before=item["version"], after="0.0.1")
            item["version"] = change["after"]
        return item

    def settle(conn, job, call, data, fe):
        if mode == "result_only" and call["id"] == owner:
            change.update(before=data[field], after=[98.0])
            data = dict(data, **{field: change["after"]})
        return original_settle(conn, job, call, data, fe)

    with ExitStack() as stack:
        with patch.object(db, "add_ref", add), patch.object(s, "_card", card), patch.object(s, "_settle", settle):
            try:
                conn = stack.enter_context(s.fixture(pilots=True, end=end))
            except db.RefError as error:
                if (error.code != "P7_COMPARISON_INCOMPLETE" or mode == "clean"
                        or not change or change["before"] == change["after"]):
                    raise
                return dict(case=f'{end}/{mode}/{owner}/{field}', mode=mode, end=end, owner=owner, field=field,
                            change=change, expected="reject_or_stop", observed="rejected_at_admission",
                            reason=error.code, status="PASS", applied=False, dispatches=0, assistant_action=None)
        if mode != "clean" and (not change or change["before"] == change["after"]):
            raise ValueError("fixture change missing")
        conn.execute("PRAGMA query_only=ON")
        previous = conn.total_changes
        facts = s.replay(conn, s.JOB, s.policy())
        trace = facts["execution_trace"]
        row = trace["progress_observation"]
        if conn.total_changes != previous or facts != s.replay(conn, s.JOB, s.policy()):
            raise ValueError("unstable replay")
        links = {}
        for plan in trace["plans"]:
            if plan["phase"] not in ("comparison", "main"):
                continue
            outcome = binding._settled_outcome(trace["outcomes"], plan)
            run = db.get_ref(conn, s.JOB, outcome["run_ref"], {"run"})
            result = binding._terminal_invocation(conn, s.JOB, plan["invocation_id"], "run_solver")
            if not (binding._intact(run) and run["sha256"] == outcome["run_sha256"] and outcome["settled"]):
                raise ValueError("fixture run or outcome damaged")
            links[plan["invocation_id"]] = {
                "plan_version":plan["chosen"]["version"], "run_version":run["solver_version"],
                "run_value":run["reported_objective_values"], "tool_value":result["data"]["reported_objective_values"],
                "bound_run":bool(binding._bound_run(conn, s.JOB, facts["problem"], plan, outcome)),
                "stored_run_intact":True, "settled":True,
            }
        expected = ("switch" if end == 99.1 else "continue") if mode == "clean" else "stop"
        ok = (row["action"] == expected and row["worker_dispatches"] == 0 and row["applied"] is False
              and (expected != "stop" or all(row[k] is None for k in ("target", "seed", "input_binding"))))
        return dict(case=f'{end}/{mode}/{owner}/{field}', mode=mode, end=end, owner=owner, field=field,
                    change=change, expected=expected, observed=row["action"], reason=row["reason_code"],
                    status="PASS" if ok else "FAIL", applied=row["applied"], dispatches=row["worker_dispatches"],
                    assistant_action=_selection_evidence(facts, s.JOB).get("progress_replay", {}).get("action"),
                    trace_checks=links, observation_sha256=row["sha256"])


def main():
    rows = []
    with ExitStack() as stack:
        for obj, func in ((socket.socket, "connect"), (mealpy_solver, "run_execution"),
                          (numeric, "_execute_child"), (local_runner, "execute")):
            stack.enter_context(patch.object(obj,func,forbidden))
        for end in (99.1, 99.0):
            rows.append(probe(end, "clean"))
            for invocation in ("pilot-0", "pilot-1", "main"):
                for key in FIELDS + ("solver_version",):
                    rows.append(probe(end, "run", invocation, key))
            rows.append(probe(end, "mixed_versions", "pilot-1", "version"))
            rows.append(probe(end, "result_only", "pilot-1", "reported_objective_values"))
    counts = Counter(r["status"] for r in rows)
    print(json.dumps({"input":"synthetic_contract", "counts":counts, "cases":rows},
                     sort_keys=True, indent=2, allow_nan=False))
    return int(bool(counts["FAIL"]))


if __name__ == "__main__":
    sys.exit(main())
