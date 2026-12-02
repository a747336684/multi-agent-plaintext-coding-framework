import os, sys, tempfile, shutil, json, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from tools import Workspace, workspace_file_hashes, create_shadow_workspace, merge_shadow_workspace
from project import ProjectState, Task, STATUS_DONE
import changeset as C
from metrics import write_run_metrics
import replay_bench as RB

root = tempfile.mkdtemp(prefix='golden_path_e2e_')
try:
    main = Workspace(root)
    main.write_file('src/app.py', 'def answer():\n    return 1\n')
    main.write_file('tests/test_app.py', 'from src.app import answer\n\ndef test_answer():\n    assert answer() == 2\n')

    st = ProjectState(goal='golden path offline e2e', path=os.path.join(root, 'project.json'))
    task = Task(
        id='T1', title='update answer', files=['src/app.py', 'tests/test_app.py'],
        contract_ids=['C-BEH-ANSWER'], world_rule_ids=['WS-DET-01'], status='doing'
    )
    st.tasks = [task]
    st.world_spec = {'rules': [{'id': 'WS-DET-01', 'text': 'answer must be deterministic', 'scope': 'global'}]}
    st.contracts = {
        'C-BEH-ANSWER': {
            'id': 'C-BEH-ANSWER', 'kind': 'behavior', 'module': 'src/app.py',
            'text': 'answer() returns 2', 'test_paths': ['tests/test_app.py']
        }
    }
    st.log('context_menu_built', task='T1', candidates=3)
    st.log('context_menu_applied', task='T1', selected=2)
    st.log('explore_action', task='T1', action='read_file')
    st.log('explore_ready', task='T1')
    st.log('shadow_workspace_begin', task='T1')

    base_hashes = workspace_file_hashes(main)
    shadow = create_shadow_workspace(main, os.path.join(root, '.n2a_shadow', 'T1'))
    cs = C.begin_task_changeset(shadow, task.id, task.files)
    assert cs.manifest and cs.manifest[0]['path'] == 'src/app.py', cs.manifest

    before = shadow.read_file('src/app.py')
    shadow.write_file('src/app.py', 'def answer():\n    return 2\n', allow_remove_defs=True)
    after = shadow.read_file('src/app.py')
    C.record_changeset_write(cs, 'src/app.py', before, after, source='file_protocol', step=0, ok=True)
    assert cs.writes[-1]['before_hash'] != cs.writes[-1]['after_hash']
    assert cs.artifacts[-1]['unified_diff'] and 'return 2' in cs.artifacts[-1]['unified_diff']
    assert C.manifest_all_written(cs, task.files) is False  # test file is still pending

    test_before = shadow.read_file('tests/test_app.py')
    test_after = test_before + '\n# golden path smoke touched this file\n'
    shadow.write_file('tests/test_app.py', test_after, allow_remove_defs=True)
    C.record_changeset_write(cs, 'tests/test_app.py', test_before, test_after, source='file_protocol', step=1, ok=True)
    assert C.manifest_all_written(cs, task.files) is True
    C.record_changeset_tests(cs, level='L1', exit_code=0, command='python -m pytest tests/test_app.py', output_tail='1 passed')

    merge = merge_shadow_workspace(shadow, main, base_hashes, allowed_paths=task.files)
    assert merge['ok'] and sorted(merge['merged']) == ['src/app.py', 'tests/test_app.py'], merge
    assert main.read_file('src/app.py') == 'def answer():\n    return 2\n'
    C.record_merge_artifacts(cs, merge)
    C.commit_task_changeset(cs)
    meta = cs.to_meta()
    assert meta['status'] == 'committed'
    assert len(meta['artifacts']) >= 3, meta['artifacts']
    assert any(a.get('source') == 'shadow_merge' for a in meta['artifacts']), meta['artifacts']

    task.status = STATUS_DONE
    task.changeset_id = cs.id
    st.changesets = {'_by_task': {task.id: cs.id}, cs.id: meta}
    st.test_history.append({'task': task.id, 'level': 'L1', 'exit': 0, 'passed': ['tests/test_app.py::test_answer'], 'failed': []})
    st.log('shadow_workspace_merged', task='T1', merged=merge['merged'], skipped=merge['skipped'])
    st.log('gate_passed', task='T1', level='L1')
    st.log('tested', task='T1', gate_level='L1')
    st.log('contract_test_governance_ok', missing=0)
    st.log('run_summary', llm_calls=0, tasks=st.summary(), all_done=st.all_done())
    st.save()

    out = write_run_metrics(st.path)
    metrics = out['metrics']
    assert metrics['tasks']['done'] == 1 and metrics['tasks']['success_rate'] == 1.0, metrics['tasks']
    assert metrics['context']['menus_built'] == 1 and metrics['explore']['actions'] == 1
    assert metrics['shadow_workspace']['merged'] == 1
    assert metrics['changesets']['total'] == 1
    assert metrics['changesets']['writes_total'] == 2
    assert metrics['changesets']['artifacts_total'] >= 3
    assert metrics['changesets']['write_hash_coverage'] == 2
    assert metrics['changesets']['merge_artifacts'] >= 1

    failure = {
        'id': 'T1#a0', 'task': 'T1', 'kind': 'logic_own', 'exit': 1,
        'task_files': task.files, 'contract_ids': task.contract_ids, 'world_rule_ids': task.world_rule_ids,
        'changeset_id': cs.id,
        'gate': {'level': 'L1', 'failed_nodeids': ['tests/test_app.py::test_answer'], 'impacted_files': task.files},
        'observation': 'assert 1 == 2',
        'files': {'src/app.py': before, 'tests/test_app.py': test_before},
    }
    with open(os.path.join(root, 'failure_dump.jsonl'), 'w', encoding='utf-8') as f:
        f.write(json.dumps(failure) + '\n')
    summary = RB.replay_source_summary(root)
    assert summary['projects'] == 1 and summary['failure_dumps'] == 1 and summary['scenarios'] == 1, summary
    assert summary['fields']['changeset_id'] == 1 and summary['fields']['gate'] == 1, summary
    assert summary['metrics']['changeset_artifacts'] >= 3, summary['metrics']

    replay_json = os.path.join(root, 'replay.json')
    replay_gate = os.path.join(root, 'replay_gate.json')
    rows = [
        {'id': 's1', 'kind': 'logic_own', 'floor_pass': 0, 'floor_ran': 3, 'broker_pass': 3, 'broker_ran': 3},
        {'id': 's2', 'kind': 'contract', 'floor_pass': 2, 'floor_ran': 3, 'broker_pass': 3, 'broker_ran': 3},
    ]
    with open(replay_json, 'w', encoding='utf-8') as f:
        json.dump({'results': {'floor': {}, 'broker': {}}, 'per_scenario': rows}, f)
    rc = RB.cmd_compare(type('Args', (), {
        'src': replay_json, 'policy': '', 'samples': 3, 'json_out': replay_gate,
        'baseline': 'floor', 'candidate': 'broker', 'min_compared': 2,
        'min_net_wins': 1, 'max_p_exact': None, 'require_significant': False,
        'fail_on_regression': True,
    })())
    assert rc == 0 and os.path.exists(replay_gate)
    gate_doc = json.load(open(replay_gate, encoding='utf-8'))
    assert gate_doc['gate']['passed'] is True, gate_doc
    assert gate_doc['gate']['checks'][0]['candidate_net_wins'] == 1, gate_doc

    print('golden path e2e smoke ok')
finally:
    shutil.rmtree(root)
