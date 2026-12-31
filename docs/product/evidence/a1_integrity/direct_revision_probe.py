"""Read-only, offline contract probe. From repository root run with PYTHONPATH=src.
No numerical computation. Candidates and successful verification records are synthetic.
"""
import json
import sqlite3

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.contracts import Final, AgentProblem
from p_mc_optimizer.agent.formulations import register_problem
from p_mc_optimizer.agent.report import check_final

conn = sqlite3.connect(':memory:')
conn.row_factory = sqlite3.Row
conn.executescript(db.SCHEMA)
job = dict(job_id="a0", status="running", execution_policy="off", base_seed=1405)
conn.execute("INSERT INTO agent_jobs VALUES(?,?,?)", ("a0", "running", db.dump(job)))
def save(revision, expr):
    model = AgentProblem.model_validate(dict(
        title="A0", variables=[dict(name="x", type="real", lower=-10, upper=10)],
        objectives=[dict(name="cost", sense="minimize", expression=expr)]
    )).model_dump(mode="json")
    register_problem(conn, job, model, job.get("active_problem_ref"),
                     dict(invocation_id="registration-"+str(revision)), None)
    return job["active_problem_ref"]
def records(problem):
    candidate = db.add_ref(conn, "a0", "candidate", dict(problem_ref=problem, solution={"x": 1.0}))
    run = db.add_ref(conn, "a0", "run", dict(problem_ref=problem, candidate_refs=[candidate]))
    check = db.add_ref(conn, "a0", "verification", dict(problem_ref=problem, target_ref=run,
        candidate_refs=[candidate], candidates=[dict(candidate_ref=candidate, validation_status="passed",
        feasible=True, verification_level="independent", objective_values=[0.0])]))
    return run, check
cases=[]
def check(name, problem, run, ver, want):
    answer=Final(kind="final",answer_type="computed_result",answer_markdown="synthetic",problem_ref=problem,
                 result_refs=[run],verification_refs=[ver])
    try:
        check_final(conn, "a0", answer, require_verification=True)
        status="ACCEPTED"
    except db.RefError as error:
        status=error.code
    cases.append(dict(case=name, target_invariant=want, observed=status,
                      matches=(status=="ACCEPTED") == (want=="ACCEPT")))
first=save(1,"(x-1)**2")
r1,v1=records(first)
check("v1_active",first,r1,v1,"ACCEPT")
second=save(2,"(x+2)**2")
r2,v2=records(second)
check("v2_active",second,r2,v2,"ACCEPT")
check("v2_with_v1_verification",second,r2,v1,"REJECT")
check("consistent_v1_after_v2_active",first,r1,v1,"REJECT")
print(json.dumps(dict(scope="check_final only, synthetic records, target invariant proposed by A0",cases=cases),indent=2))
