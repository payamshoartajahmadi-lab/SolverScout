"""Rebuild only the R4 E/E2/F synthetic test fixtures. No runner execution."""
from hashlib import sha256
from pathlib import Path
import json
import os
import shutil
import subprocess
import sys

RESEARCH_SHA = 'edf02e1a298cdcc9b0a9df183772c7fecd1b2b79'
root, out = (Path(arg).resolve() for arg in sys.argv[1:3])
assert subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip() == RESEARCH_SHA
assert not subprocess.check_output(['git','status','--porcelain'],cwd=root,text=True).strip()
sys.path.insert(0,str(root / 'tests'))
import test_validate_performance_matrix as r1
import test_offline_policies as r3
import test_paired_statistics as r4


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def preserve_fixture(name):
    fixture = r1.ValidatePerformanceMatrixTests()
    fixture.setUp()
    try:
        fixture.mode = 'full'
        fixture.write_metadata(worker_count=8)
        rows = fixture.fixture_rows()
        if name == 'F':
            r4._scenario_f(rows)
        else:
            r3._scenario_e(rows, both=name == 'E2')
        fixture.write_rows(rows)
        data = out / name / 'input'
        data.mkdir(parents=True,exist_ok=False)
        paths = {f.name: f for f in fixture.input_paths}
        for name,f in paths.items():
            shutil.copyfile(f,data / name)
        hashes = {f.name: {'sha256':digest(f),'bytes':f.stat().st_size} for f in sorted(data.iterdir())}
        return {'inputs': hashes,'rows':len(rows),'expected_commit':r1.BASE_COMMIT}
    finally:
        fixture.doCleanups()

for name in ('E2','E','F'):
    record = {'data_kind':'synthetic','analyzer_commit': RESEARCH_SHA,'source': 'frozen R1 fixture plus R3/R4 E/E2/F scenario builders','fresh_solver_runs':0,'fresh_objective_evaluations':0,'real_api_calls':0}
    record.update(preserve_fixture(name))
    (out / name / 'fixture.json').write_text(json.dumps(record,ensure_ascii=False,indent=2)+'\n')
    print(name,record['rows'],flush=True)
