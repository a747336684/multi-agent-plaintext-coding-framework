import os, sys, tempfile, shutil, json
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from metrics import build_run_metrics, write_run_metrics

root = tempfile.mkdtemp(prefix='run_metrics_')
try:
    project = {
        'tasks': [
            {'id': 'T1', 'status': 'done', 'attempts': 0, 'changeset_id': 'cs-T1'},
            {'id': 'T2', 'status': 'blocked', 'attempts': 3},
            {'id': 'T0', 'status': 'done', 'superseded_by': 'T1'},
        ],
        'contracts': {
            'C-BEH': {'id': 'C-BEH', 'kind': 'behavior', 'module': 'src/a.py', 'text': 'must behave'},
            'C-INV': {'id': 'C-INV', 'kind': 'invariant', 'test_paths': ['tests/contract/test_inv.py'], 'text': 'stable'},
        },
        'changesets': {
            '_by_task': {'T1': 'cs-T1'},
            'cs-T1': {
                'id': 'cs-T1', 'task_id': 'T1', 'status': 'committed',
                'writes': [{'path': 'src/a.py', 'before_hash': 'h1', 'after_hash': 'h2'}],
                'artifacts': [{'path': 'src/a.py', 'unified_diff': '--- a/src/a.py\n+++ b/src/a.py\n', 'diff_chars': 32}],
                'tests_run': [{'ok': True}],
                'manifest': [{'path': 'src/a.py', 'status': 'committed'}, {'path': 'src/extra.py', 'status': 'retry', 'ad_hoc': True}],
            },
            'cs-T2': {'id': 'cs-T2', 'task_id': 'T2', 'status': 'merge_conflict', 'writes': [],
                      'artifacts': [{'path': 'src/b.py', 'status': 'conflict', 'source': 'shadow_merge'}],
                      'merge_conflicts': ['src/b.py'], 'tests_run': [], 'manifest': []},
        },
        'test_history': [
            {'task': 'T1', 'level': 'L1', 'exit': 0, 'passed': ['tests/test_a.py::test_a'], 'failed': []},
            {'task': 'T1', 'level': 'L2', 'exit': 1, 'passed': [], 'failed': ['tests/contract/test_inv.py::test_inv']},
        ],
        'history': [
            {'event': 'context_menu_built'}, {'event': 'context_menu_applied'},
            {'event': 'explore_action'}, {'event': 'explore_ready'}, {'event': 'explore_denied'},
            {'event': 'single_file_violation'}, {'event': 'single_file_patch_violation'},
            {'event': 'shadow_workspace_begin'}, {'event': 'shadow_workspace_merged'},
            {'event': 'shadow_workspace_merge_conflict'},
            {'event': 'gate_failed', 'level': 'L2'}, {'event': 'gate_passed'}, {'event': 'tested', 'gate_level': 'L2'},
            {'event': 'contract_test_governance_warning'}, {'event': 'replan_applied'}, {'event': 'interface_frozen'},
        ],
    }
    pj = os.path.join(root, 'project.json')
    with open(pj, 'w', encoding='utf-8') as f:
        json.dump(project, f)
    m = build_run_metrics(project)
    assert m['tasks']['total'] == 2, m['tasks']
    assert m['tasks']['done'] == 1 and m['tasks']['blocked'] == 1
    assert m['tasks']['superseded'] == 1
    assert m['context']['menus_built'] == 1
    assert m['explore']['actions'] == 1 and m['explore']['denied'] == 1
    assert m['single_file']['violations'] == 1 and m['single_file']['patch_violations'] == 1
    assert m['shadow_workspace']['begun'] == 1 and m['shadow_workspace']['merged'] == 1
    assert m['shadow_workspace']['merge_conflicts'] == 1
    assert m['changesets']['total'] == 2, m['changesets']
    assert m['changesets']['by_status']['committed'] == 1
    assert m['changesets']['by_status']['merge_conflict'] == 1
    assert m['changesets']['write_hash_coverage'] == 1
    assert m['changesets']['artifacts_total'] == 2
    assert m['changesets']['merge_artifacts'] == 1
    assert m['changesets']['merge_conflicts'] == 1
    assert m['changesets']['manifest_ad_hoc_rows'] == 1
    assert m['changesets']['manifest_pending_rows'] == 1
    assert m['quality_gates']['failed'] == 1
    assert m['quality_gates']['test_history_levels']['L2'] == 1
    assert m['contracts']['governance']['missing_count'] == 1
    assert m['contracts']['governance_warnings'] == 1
    out = write_run_metrics(pj)
    assert os.path.exists(out['json']) and os.path.exists(out['md'])
    data = json.load(open(out['json'], encoding='utf-8'))
    assert data['changesets']['writes_total'] == 1
    assert data['changesets']['artifacts_total'] == 2
    md = open(out['md'], encoding='utf-8').read()
    assert '# RUN METRICS' in md and '## explore' in md and '## shadow_workspace' in md
    print('run metrics smoke ok')
finally:
    shutil.rmtree(root)
