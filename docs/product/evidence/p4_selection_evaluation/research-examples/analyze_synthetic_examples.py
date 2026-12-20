"""Run pinned R4 analysis over preserved synthetic fixtures and verify references."""
from hashlib import sha256
from pathlib import Path
import json
import os
import subprocess
import sys

RESEARCH_SHA = 'edf02e1a298cdcc9b0a9df183772c7fecd1b2b79'
root, out = (Path(arg).resolve() for arg in sys.argv[1:3])
assert subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=root, text=True).strip() == RESEARCH_SHA
assert not subprocess.check_output(['git','status','--porcelain'],cwd=root,text=True).strip()
sys.path[:0] = [str(root), str(root / 'tests')]
import test_paired_statistics as r4


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


verify_existing = '--verify-existing' in sys.argv[3:]
results = {}
for name in ('E','E2','F'):
    data = out / name / 'input'
    destination = out / name / 'analysis'
    assert destination.exists() if verify_existing else not destination.exists()
    record = json.loads((out / name / 'fixture.json').read_text())
    before = {f.name: digest(f) for f in data.iterdir()}
    assert before == {k:v['sha256'] for k,v in record['inputs'].items()}
    command = [sys.executable,'-B',str(root/'scripts/eval_policies.py'),
               '--matrix',str(data/'performance_matrix.jsonl'),
               '--metadata',str(data/'performance_matrix.meta.json'),
               '--manifest',str(data/'benchmark_research.json'),
               '--references',str(data/'references.json'),
               '--runner',str(data/'run_performance_matrix.py'),
               '--seed-count','10','--ela-path','landscape_features','--data-kind','synthetic',
               '--expected-commit',record['expected_commit'],'--with-policies','--with-statistics',
               '--output-dir',str(destination)]
    if verify_existing:
        # Prior invocation completed all three runs before the reference-check import failed.
        assert (out/name/'analysis.log').read_text().strip() == 'COMPLETE'
        exit_code = 0
    else:
        ran = subprocess.run(command, cwd=root, check=False,text=True,capture_output=True,
                             timeout=30,env={**os.environ,'PYTHONPATH':'','OPENBLAS_NUM_THREADS':'1'})
        assert ran.returncode == 0, ran.stdout + ran.stderr
        (out / name / 'analysis.log').write_text(ran.stdout + ran.stderr)
        exit_code = ran.returncode
    after = {f.name: digest(f) for f in data.iterdir()}
    assert before == after
    validation = json.loads((destination/'validation.json').read_text())
    assert validation['status'] == 'PASS' and validation['all_sections_validated'] is True
    summary = json.loads((destination/'statistics.json').read_text())
    results[name] = {'command':command,'exit_code':exit_code,'data_kind':'synthetic',
                     'input_hashes_before':before,'input_hashes_after':after,
                     'output_hashes':{f.name:digest(f) for f in destination.iterdir()},
                     'analyzer_commit': RESEARCH_SHA, 'official_research_result':summary['research_result'],
                     'stats_budgets':summary['budgets'],'fresh_solver_runs':0,'fresh_objective_evaluations':0,'real_api_calls':0}
    print(name,summary['status'],flush=True)

cases = {name:(None,out/name/'analysis') for name in ('E','E2','F')}
r4.test_d01_e_cli_matches_reference_and_skips_high_budget(cases)
r4.test_d02_e2_and_f_cover_opposite_scientific_outcomes(cases)
r4.test_d06_canonical_bootstrap_is_deterministic_and_stratified(cases)
r4.test_d08_holm_keeps_fixed_family_and_missing_comparisons(cases)
(out/'direct-analysis-evidence.json').write_text(json.dumps({'status':'PASS','reference_assertions':['D01','D02','D06','D08'],'scenarios':results},ensure_ascii=False,indent=2)+'\n')
print('Reference D01, D02, D06, D08 PASS')
