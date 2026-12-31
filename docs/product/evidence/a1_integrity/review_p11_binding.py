"""Synthetic-only P11 review, no API or worker. See review_p11_pilots.py for invocation."""
from collections import Counter
from contextlib import ExitStack
from copy import deepcopy
import json
import socket
import sys
from unittest.mock import patch

from review_p11_pilots import forbidden, s, db, _selection_evidence, mealpy_solver, numeric, local_runner


def binding_case(end, kind):
    with s.fixture(end=end) as conn:
        changed = conn.execute("UPDATE agent_refs SET digest=? WHERE kind=?", ("0"*64,kind))
        if changed.rowcount != 1:
            raise ValueError("unexpected record count")
        conn.execute("PRAGMA query_only=ON")
        facts = s.replay(conn, s.JOB, s.policy())
        observation = facts["execution_trace"]["progress_observation"]
        result = facts["result_binding"]
        valid = (observation["action"] == "stop" and observation["target"] is None
                 and observation["seed"] is None and not observation["applied"]
                 and observation["worker_dispatches"] == 0)
        return dict(case=f"damaged_digest/{kind}/{end}", status="PASS" if valid else "FAIL",
                    expected="stop", observed=observation["action"], reason=observation["reason_code"],
                    result_status=result["status"], selected=result.get("selected") is not None,
                    assistant_action=_selection_evidence(facts,s.JOB).get("progress_replay",{}).get("action"),
                    verification_recorded=bool(db.refs(conn,s.JOB,"verification")))


def stale_case(case, options):
    good = s.read_case(s.policy())
    other = s.read_case(s.policy(), **options)
    trace = other["execution_trace"]
    initial = trace["progress_observation"]
    if initial["action"] != "stop" or good["execution_trace"]["progress_observation"]["action"] != "switch":
        raise ValueError("expected clean controls")
    trace["progress_observation"] = deepcopy(good["execution_trace"]["progress_observation"])
    item = _selection_evidence(other, s.JOB)
    html = s.render_adaptive_execution(other)
    shown = item.get("progress_replay",{}).get("action")
    printed = "P11_SLOW_DISTINCT_METHOD" in html
    return dict(case=case, expected="stale switch suppressed", original=initial["reason_code"],
                same_original_job_id=initial["job_id"] == trace["progress_observation"]["job_id"],
                all_facts_identical_to_running_case=good == other, assistant_action=shown,
                stale_reason_in_html=printed, status="FAIL" if shown=="switch" or printed else "PASS")


def record_case(damaged):
    facts = s.read_case(s.policy())
    record = next(r for r in facts["records"] if r["kind"]=="run")
    if damaged:
        record.update(solver_id=s.ABC,reported_objective_values=[-123])
    projected = _selection_evidence(facts, s.JOB)
    stage = next((v for v in projected.get("stages",[]) if v["phase"]=="main"),{})
    run = stage.get("run") or {}
    invalid = run.get("solver_id")==s.ABC or run.get("reported_objective_values")==[-123]
    valid = not invalid if damaged else run.get("solver_id")==s.DE and run.get("reported_objective_values")==[99.1]
    return dict(case="assistant_record/"+("damaged" if damaged else "clean"),
                expected="suppress corrupted run" if damaged else "DE 99.1",
                stage_run=run,stage_status=stage.get("status"),selected=projected.get("result",{}).get("selected"),
                status="PASS" if valid else "FAIL")


def main():
    with ExitStack() as stack:
        for obj, func in ((socket.socket, "connect"),(mealpy_solver,"run_execution"),
                          (numeric,"_execute_child"),(local_runner,"execute")):
            stack.enter_context(patch.object(obj,func,forbidden))
        rows = [binding_case(end,kind) for end in (99.1,99.0) for kind in ("candidate","verification","run")]
        rows.extend([stale_case("interrupted",{"interrupted":True}),stale_case("switch_used",{"previous":1})])
        rows.extend([record_case(False), record_case(True)])
    counts = Counter(r["status"] for r in rows)
    print(json.dumps({"input":"synthetic_contract","counts":counts,"cases":rows},sort_keys=True,indent=2))
    return int(bool(counts["FAIL"]))


if __name__ == "__main__":
    sys.exit(main())
