"""Capture pre-solve routing evidence with guarded fixture transport and workers."""
from copy import deepcopy
import json
from pathlib import Path
import sys
from unittest.mock import patch

from p_mc_optimizer.agent import storage as db
from p_mc_optimizer.agent.compute import local_runner
from p_mc_optimizer.agent.problems import numeric, structured_solver, checkers
from p_mc_optimizer.agent.routing_records import routing_decisions
from test_engine import QUADRATIC, PRODUCTION, checked, setup, start
from test_local_workflow import select_local
from test_dynamic_formulation import register, unpack
from test_dynamic_compute import call_tool
from test_p1_config_identity import _catalog
from test_p5_structured_contracts import ASSIGNMENT, executable_model
from p5_numeric_acceptance import LP_MODEL, FIXTURES
from p5_catalog_acceptance import PROBLEM as BOUNDED

root = Path(sys.argv[1]).resolve()
root.mkdir(parents=True, exist_ok=False)
mode = sys.argv[2]

def forbidden(*args, **kwargs):
    raise AssertionError('No real solve or model allowed in this evidence preparation')

def output(name, problem, uploads=(), requirement='auto', catalog=False):
    engine, client = setup(root/'internal'/name, forbidden)
    select_local(client)
    if catalog:
        _catalog(engine)  # mock qualification only
    refs = [checked(client.post('/agent/artifacts',files={'file':(filename,body)}),201)['artifact_ref'] for filename,body in uploads]
    identity = start(client,'آزمون ساختاری بدون حل عددی',search_allowed=False,upload_refs=refs)
    for i in range(len(uploads)):
        read = call_tool(engine, identity, 'read_data', {'artifact_ref':f'input_{i+1}','operation':'read'})
        assert read['status']=='succeeded',read
    registered=call_tool(engine,identity,'register_problem',{'problem':problem,'routing_requirement':requirement})
    ref=unpack(registered)['problem_ref']
    page=call_tool(engine,identity,'list_capabilities',{'problem_ref':ref,'limit':100})
    assert page['status']=='succeeded',page
    with engine.repo.connect() as conn:
        decision=routing_decisions(conn,identity)
        problem_row=db.get_ref(conn,identity,ref,{'problem'})
    assert decision['decisions'] and not decision['outcomes']
    destination=root/'evidence'/name; destination.mkdir(parents=True,exist_ok=False)
    for filename,value in [('routing_decision.json',decision),('model.json',problem_row),('result.json',{'evidence_kind':'pre_solve_only','family':page['data']['routing']['family'],'recommendation':page['data']['routing']['recommended'],'reason_codes':page['data']['routing']['reason_codes'],'solver_executions':0,'model_api_calls':0,'catalog_qualification':'mock_only' if catalog else 'not_used'})]:
        (destination/filename).write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False)+'\n')

with patch.object(numeric,'execute',forbidden),patch.object(local_runner,'execute',forbidden):
    if mode=='base':
        output('P5-01',LP_MODEL)
        output('P5-02-integer',PRODUCTION)
        mixed=deepcopy(PRODUCTION); mixed['variables'][1]['type']='real'
        output('P5-02-mixed',mixed)
        output('P5-03',QUADRATIC)
        output('P5-04',BOUNDED,requirement='global_approximate',catalog=True)
        original=(FIXTURES/'assignment_costs.csv').read_bytes(); changed=b'worker,job1,job2,job3\nA,2,9,7\nB,4,6,3\nC,8,5,1\n'
        uploads=(('assignment_costs.csv',original),('assignment_costs.csv',changed))
        output('P5-05-original',ASSIGNMENT|{'artifact_ref':'input_1'},uploads)
        output('P5-05-swapped',ASSIGNMENT|{'artifact_ref':'input_2'},uploads)
        infeasible={'variables':[{'name':'x','type':'real'}],'objectives':[{'name':'f','sense':'minimize','expression':'x'}], 'constraints':[{'name':'l','lhs':'x','relation':'ge','rhs':'1'},{'name':'u','lhs':'x','relation':'le','rhs':'0'}]}
        unbounded={'variables':[{'name':'x','type':'real','lower':0}],'objectives':[{'name':'f','sense':'maximize','expression':'x'}]}
        output('P5-10-infeasible',infeasible)
        output('P5-10-unbounded',unbounded)
    path=FIXTURES/'dynamic'/'D04_tsp.json'
    output('P5-06',executable_model(checkers.ROUTING)|{'data_refs':['input_1']},((path.name,path.read_bytes()),))
    path=FIXTURES/'dynamic'/'D05_job_shop.csv'
    output('P5-07',executable_model(checkers.SCHEDULING)|{'data_refs':['input_1']},((path.name,path.read_bytes()),))
print(mode,'pre-solve examples',len(list((root/'evidence').iterdir())))
