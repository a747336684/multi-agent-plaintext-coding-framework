import os, sys, tempfile, shutil, json
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

import replay_bench as RB
from metrics import write_run_metrics

root = tempfile.mkdtemp(prefix='replay_summary_')
try:
    project = {
        'tasks': [{'id': 'T1', 'status': 'done', 'attempts': 0, 'changeset_id': 'cs-T1'}],
        'contracts': {'C1': {'id': 'C1', 'kind': 'behavior', 'test_paths': ['tests/contract/test_c1.py'], 'text': 'x'}},
        'changesets': {'cs-T1': {'id': 'cs-T1', 'status': 'committed',
                                  'writes': [{'path': 'a.py', 'before_hash': 'h1', 'after_hash': 'h2'}],
                                  'artifacts': [{'path': 'a.py', 'unified_diff': '--- a/a.py\n+++ b/a.py\n'}],
                                  'merge_conflicts': ['b.py'], 'tests_run': [], 'manifest': []}},
        'test_history': [{'task': 'T1', 'level': 'L2', 'exit': 1, 'passed': [], 'failed': ['tests/contract/test_c1.py::test_c1']}],
        'history': [
            {'event': 'context_menu_built'}, {'event': 'explore_action'}, {'event': 'single_file_violation'},
            {'event': 'shadow_workspace_merged'}, {'event': 'shadow_workspace_merge_conflict'},
            {'event': 'gate_failed', 'level': 'L2'}, {'event': 'contract_test_governance_ok'},
            {'event': 'run_summary', 'llm_calls': 7, 'tasks': 'done=1', 'all_done': True},
        ],
    }
    pj = os.path.join(root, 'project.json')
    with open(pj, 'w', encoding='utf-8') as f:
        json.dump(project, f)
    write_run_metrics(pj)
    dump = {
        'id': 'T1#a0', 'task': 'T1', 'kind': 'contract', 'exit': 1,
        'task_files': ['src/a.py'], 'contract_ids': ['C1'], 'world_rule_ids': ['WS1'],
        'changeset_id': 'cs-T1',
        'gate': {'level': 'L2', 'contract_failures': ['tests/contract/test_c1.py::test_c1']},
        'observation': 'failed', 'files': {'src/a.py': 'x=1\n'},
    }
    with open(os.path.join(root, 'failure_dump.jsonl'), 'w', encoding='utf-8') as f:
        f.write(json.dumps(dump) + '\n')

    s = RB.replay_source_summary(root)
    assert s['projects'] == 1 and s['failure_dumps'] == 1, s
    assert s['scenarios'] == 1, s
    assert s['kind_dist']['contract'] == 1
    assert s['fields']['task_files'] == 1 and s['fields']['contract_ids'] == 1
    assert s['fields']['gate'] == 1 and s['fields']['files'] == 1
    assert s['contract_ids_present'] == 1 and s['changeset_ids_present'] == 1
    assert s['gate_levels']['L2'] == 1, s
    assert s['metrics']['runs_with_metrics'] == 1
    assert s['metrics']['explore_actions'] == 1
    assert s['metrics']['context_menus_built'] == 1
    assert s['metrics']['single_file_violations'] == 1
    assert s['metrics']['shadow_merges'] == 1
    assert s['metrics']['shadow_merge_conflicts'] == 1
    assert s['metrics']['changeset_writes'] == 1
    assert s['metrics']['changeset_artifacts'] == 1
    assert s['metrics']['changeset_merge_conflicts'] == 1
    assert s['metrics']['gate_failures'] == 1
    rendered = RB._render_source_summary(s)
    assert 'replay source summary' in rendered and 'field_coverage' in rendered

    out_json = os.path.join(root, 'summary.json')
    rc = RB.cmd_summarize(type('Args', (), {'src': root, 'json_out': out_json, 'limit': 0})())
    assert rc == 0 and os.path.exists(out_json)
    data = json.load(open(out_json, encoding='utf-8'))
    assert data['scenarios'] == 1
    print('replay summary smoke ok')
finally:
    shutil.rmtree(root)
