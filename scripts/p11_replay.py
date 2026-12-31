"""Deterministic P11 software controls in empty SQLite databases. No input from jobs or workers."""
import argparse
from contextlib import closing, contextmanager
import csv
from itertools import count
import json
from pathlib import Path
import sqlite3
from unittest.mock import patch

from p_mc_optimizer.agent import adaptive_execution as ae, routing, routing_records, storage as db
from p_mc_optimizer.agent.assistant import _selection_evidence
from p_mc_optimizer.agent.contracts import Budget
from p_mc_optimizer.agent.problems import AgentProblem
from p_mc_optimizer.agent.problems.scipy_solver import SLSQP
from p_mc_optimizer.agent.progress_replay import KIND, POLICY_SHA256, replay
from p_mc_optimizer.agent.report_sections import render_adaptive_execution


ROOT = Path(__file__).resolve().parents[1]
FROZEN = ROOT / "docs/product/evidence/p11_progress_adaptation"
DE = "mealpy:evolutionary_based.DE:OriginalDE"
ABC = "mealpy:swarm_based.ABC:OriginalABC"
JOB = "p11-fixture"
CASES = {
    "below": {}, "boundary": {"end": 99.0}, "above": {"end": 98.9},
    "max-below": {"maximize": True}, "max-boundary": {"maximize": True, "end": 99.0},
    "max-above": {"maximize": True, "end": 98.9},
    "with-pilots": {"pilots": True}, "local": {"alternative": SLSQP},
    "unverified": {"alternative": SLSQP, "verified": False}, "no-alternative": {"alternative": None},
    "previous-switch": {"previous": 1}, "interrupted": {"interrupted": True},
    "short-budget": {"total": 802}, "unqualified": {"unqualified": True},
    "foreign-snapshot": {"foreign": True},
}


def policy():
    value = json.loads((FROZEN / "policy.json").read_text())
    if db.digest(value) != POLICY_SHA256:
        raise ValueError("P11_VERSION_MISMATCH")
    return value


def _card(name):
    if name == SLSQP:
        return {"solver_id": SLSQP, "version": "1.16.3", "available": True, "evaluation_accounting": "metered"}
    return {"solver_id": name, "implementation_id": name, "version": "3.0.3", "available": True,
            "parameters": {"pop_size": 30}, "configuration_status": "qualified",
            "qualification_sha256": db.digest(["synthetic-check", name]),
            "certificate_hash": None,
            "config_id": db.digest(["synthetic-config", name]), "catalog_hash": db.digest("synthetic-catalog"),
            "pilot_500_compatible": True, "evaluation_accounting": "metered"}


def _reserve(conn, identity, tool):
    conn.execute("INSERT INTO agent_invocations VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                 (identity, JOB, identity, identity, tool, "{}", "reserved", 10, 0, None, "synthetic"))
    return {"id": identity, "tool": tool, "message_id": identity, "timeout": 10, "ordinal": 0}


def _settle(conn, job, call, data, fe):
    result = {"invocation_id": call["id"], "status": "succeeded", "tool": call["tool"], "data": data,
              "usage": {"evaluation_accounting": "metered", "objective_evaluations": fe, "compute_seconds": 1.0}}
    conn.execute("UPDATE agent_invocations SET status='succeeded',reserved=0,result=? WHERE id=?",
                 (db.dump(result), call["id"]))
    ae.settle(conn, job, call["id"])


def _record_stage(conn, job, problem, cards, index, *, pilot, score, maximize, basis="explicit"):
    """Reserve and settle a canned response via P7. Never invoke a worker or evaluate the expression."""
    card = cards[index]
    name = f"pilot-{index}" if pilot else "main"
    fe = 500 if pilot else 300
    call = _reserve(conn, name, "run_solver")
    call["catalog_configuration"] = card
    classification = routing.classify_problem(problem, requirement=problem["routing_requirement"])
    remaining = {"objective_evaluations": ae.ledger(conn, job, current_id=name)["free_fe"]}
    route = routing_records.record_decision(conn, job, problem, classification=dict(classification, eligible=cards),
                                            decision="dispatch", proposed=card, invocation_id=name, remaining=remaining)
    stage = {"phase": "comparison" if pilot else "main", "basis": basis}
    if pilot:
        peer = cards[1 - index]
        stage.update(peer_solver_id=peer["solver_id"], peer_config_id=peer["config_id"])
    args = {"problem_ref": problem["ref"], "solver_id": card["solver_id"], "config_id": card["config_id"],
            "evaluation_limit": fe, "time_limit_seconds": 10, "adaptive_stage": stage, "seed": 1405}
    plan = ae.admit(conn, job, call, args, problem, route, remaining)
    run_ref = name + "-run"
    value = -score if maximize else score
    fields = {"problem_ref": problem["ref"], "problem_sha256": problem["sha256"],
              "problem_revision": problem["revision"], "invocation_id": name, "origin": "registered_solver",
              "execution_plan_ref": plan["ref"], "execution_plan_sha256": plan["sha256"],
              "reported_objective_values": [value]}
    point = {"z": 10.0, "a": float(index)} if pilot else {"z": score / 10, "a": 0.0}
    ref = db.add_ref(conn, JOB, "candidate", dict(fields, run_ref=run_ref, variable_order=["z", "a"], values=point))
    run = dict(fields, solver_id=card["solver_id"], solver_version=card["version"],
               implementation_id=card["solver_id"], status="succeeded", trusted=True, seed=plan["seed"],
               candidate_refs=[ref], parameters=card["parameters"], evaluation_limit=fe, successful_evaluations=fe,
               history_complete=True, runtime_fingerprint=job["runtime_environment"]["fingerprint"],
               certificate_hash=card["certificate_hash"], qualification_sha256=card["qualification_sha256"],
               catalog_hash=card["catalog_hash"], config_id=card["config_id"], base_config_id=card["config_id"],
               effective_config_id=card["config_id"])
    if not pilot:
        initial = -100.0 if maximize else 100.0
        # These values are inputs to the software contract, not computed samples.
        rows = [{"run_ref": run_ref, "fe": n, "feasible": True, "objective_value": v, "best_feasible": v}
                for n, v in enumerate([initial] * (fe - 1) + [value], 1)]
        run.update(progress_history=rows, progress_history_sha256=db.digest(rows))
    db.add_ref(conn, JOB, "run", run, identity=run_ref)
    _settle(conn, job, call, dict(run, run_ref=run_ref), fe)
    return db.get_ref(conn, JOB, ref, {"candidate"})


def _check(conn, job, problem, candidate):
    call = _reserve(conn, "check", "verify_solution")
    target = candidate["run_ref"]
    plan = ae.admit(conn, job, call, {"target_ref": target}, problem, None, {"objective_evaluations": 1})
    check = {"candidate_ref": candidate["ref"], "candidate_sha256": candidate["sha256"],
             "values": candidate["values"], "status": "verified_feasible",
             "objective_values": candidate["reported_objective_values"],
             "domains": [{"variable": name, "passed": True} for name in ("z", "a")], "constraints": []}
    verification = {"target_ref": target, "invocation_id": call["id"], "problem_ref": problem["ref"],
                    "problem_sha256": problem["sha256"], "problem_revision": problem["revision"],
                    "execution_plan_ref": plan["ref"], "execution_plan_sha256": plan["sha256"],
                    "verification_status": "verified_feasible", "candidate_refs": [candidate["ref"]],
                    "candidates": [check]}
    ref = db.add_ref(conn, JOB, "verification", verification)
    _settle(conn, job, call, dict(verification, verification_ref=ref), 1)


def _populate(conn, *, end=99.1, maximize=False, pilots=False, alternative=ABC, previous=0,
              verified=True, interrupted=False, total=6000, unqualified=False, foreign=False,
              basis="explicit", fixed=False, requirement="auto", linear=False):
    cards = [_card(DE)]
    if alternative:
        cards.append(_card(alternative))
    if foreign:
        cards[-1]["catalog_hash"] = db.digest("other-snapshot")
    if unqualified:
        cards[-1]["configuration_status"] = "pending"
    fixture = {"data_kind": KIND, "policy_sha256": POLICY_SHA256, "previous_switches": previous,
               "next_seed": 1406, "cards_sha256": db.digest(cards)}
    job = {"job_id": JOB, "status": "running", "execution_policy": "adaptive_v1", "active_seconds": 10.,
           "budget": Budget(objective_evaluations=total, model_calls=10, tool_invocations=20).model_dump(),
           "runtime_environment": {"fingerprint": db.digest("synthetic-runtime")},
           "base_seed": 1405, "cancel_requested": False, "fixed_method_requested": fixed,
           "active_problem_ref": "model", "progress_fixture": fixture}
    conn.execute("INSERT INTO agent_jobs VALUES(?,?,?)", (JOB, job["status"], db.dump(job)))
    expression = "10*z+a" if linear else "10*z+a**2"
    model = AgentProblem.model_validate({
        "title": "کنترل مصنوعی پیشرفت",
        "variables": [{"name": name, "type": "real", "lower": -10., "upper": 10.} for name in ("z", "a")],
        "objectives": [{"name": "f", "sense": "maximize" if maximize else "minimize",
                        "expression": f"-({expression})" if maximize else expression}],
    }).model_dump(mode="json")
    db.add_ref(conn, JOB, "problem", {"problem": model, "revision": 1, "routing_requirement": requirement,
                                      "input_bindings": []}, content_digest=db.digest(model), identity="model")
    problem = db.get_ref(conn, JOB, "model", {"problem"})
    if pilots:
        for i in (0, 1):
            _record_stage(conn, job, problem, cards, i, pilot=True, score=100. + i, maximize=maximize)
    point = _record_stage(conn, job, problem, cards, 0, pilot=False, score=end, maximize=maximize,
                          basis="comparison" if pilots else basis)
    if verified:
        _check(conn, job, problem, point)
    if interrupted:
        job["status"] = "interrupted"
        db.update_job(conn, job)


@contextmanager
def fixture(**options):
    with closing(sqlite3.connect(":memory:")) as conn:
        conn.row_factory = sqlite3.Row
        conn.executescript(db.SCHEMA)
        ids = count(1)
        # Deterministic reference names stay inside this isolated fixture builder.
        with patch.object(db, "new_id", side_effect=lambda: f"p11-{next(ids):04d}"):
            _populate(conn, **options)
        conn.commit()
        yield conn


def read_case(config, **options):
    with fixture(**options) as conn:
        conn.execute("PRAGMA query_only=ON")
        facts = replay(conn, JOB, config)
        if facts != replay(conn, JOB, config):
            raise ValueError("P11_REPLAY_NOT_STABLE")
        facts["records"] = [r for r in db.refs(conn, JOB) if r["kind"] in {"run", "candidate", "verification"}]
        return facts


def _write(path, value):
    path.write_text(json.dumps(value, sort_keys=True, indent=2, allow_nan=False, ensure_ascii=False) + "\n",
                    encoding="utf-8")


def _html(samples):
    content = """<!doctype html>
<html lang="fa" dir="rtl"><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'">
<title>SolverScout · بازپخش تصمیم پیشرفت</title>
<style>
*{box-sizing:border-box}body{margin:auto;max-width:60rem;background:#181a2f;color:#f8f8fc;font:16px/1.9 system-ui}
main{padding:1.2rem}details{margin:1rem 0;background:#242e49;border:1px solid #37415c;border-radius:12px;padding:1rem}
summary,h2,h3{color:#fda481;font-weight:bold}summary{cursor:pointer}h3{margin-top:2rem}
table{width:100%;border-collapse:collapse;font-size:.94rem}th,td{text-align:right;border:1px solid #475572;padding:.6rem}
th{background:#37415c}.table-wrap{overflow:auto}code,bdi{direction:ltr;unicode-bidi:isolate}
p,td,code{overflow-wrap:anywhere}strong{color:#ffb997}small{color:#cbd4eb}
</style><main><small>SolverScout · P11</small><h1>تصمیم در پایان یک مرحله</h1>
<p>همهٔ مقادیر این صفحه دادهٔ آزمون‌اند. در این بازپخش حل‌گر، ارزیاب و مدل زبانی فراخوانی نشدند.
اعداد مصرف در جدول‌ها از دفتر مصنوعی خوانده شده‌اند.</p>"""
    for n, (title, facts) in enumerate(samples):
        opened = " open" if not n else ""
        content += f"<details{opened}><summary>{title}</summary>{render_adaptive_execution(facts)}</details>"
    return content + "</main></html>\n"


def run(output):
    frozen = policy()
    titles = {"below": "بهبود کم و امکان بررسی روش دیگر", "boundary": "بهبود دقیقاً روی آستانه",
              "local": "پیشنهاد پالایش از نقطهٔ بررسی‌شده", "interrupted": "توقف پس از وقفه"}
    table, observations, examples = [], {}, []
    output.mkdir(parents=True, exist_ok=False)
    for name, options in CASES.items():
        facts = read_case(frozen, **options)
        trace = facts["execution_trace"]
        observed = trace["progress_observation"]
        observations[name] = observed
        item = _selection_evidence(facts, JOB)
        if (item.get("progress_replay", {}).get("action") != observed["action"]
                or observed["applied"] is not False or observed["worker_dispatches"] != 0):
            raise ValueError("P11_REPORT_BINDING")
        table.append({"case": name, "action": observed["action"], "reason": observed["reason_code"],
                      "improvement": (observed["progress"] or {}).get("relative_improvement"),
                      "hypothetical_method": (observed["target"] or {}).get("solver_id"),
                      "start_kind": observed["start_kind"], "next_seed": observed["seed"],
                      "simulated_fe": trace["ledger"]["known_fe"], "dispatches": observed["worker_dispatches"],
                      "decision_sha256": observed["sha256"]})
        if name in titles:
            examples.append((titles[name], facts))
        if name == "below":
            _write(output / "sample.json", {"data_kind": KIND, "facts": facts, "assistant_projection": item})
    _write(output / "observations.json", observations)
    _write(output / "inputs.json", {"data_kind": KIND, "policy_sha256": POLICY_SHA256, "scenarios": CASES,
                                   "worker_calls": 0, "api_calls": 0, "new_fe": 0, "matrix_runs": 0,
                                   "effectiveness": "NOT_EVALUATED", "operational": False})
    (output / "sample.html").write_text(_html(examples), encoding="utf-8")
    with (output / "decisions.csv").open("x", encoding="utf-8", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=tuple(table[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(table)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=Path, required=True)
    run(parser.parse_args().output_dir)
