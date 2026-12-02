import os, sys, tempfile, shutil
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from tools import Workspace, execute_actions
from project import ProjectState, Task
from orchestrator import Orchestrator

class DummyClient:
    def chat(self, messages, model=None):
        raise RuntimeError('not used')

root = tempfile.mkdtemp(prefix='single_file_')
try:
    ws = Workspace(root)
    st = ProjectState(goal='single-file smoke', path=os.path.join(root, 'project.json'))
    task = Task(id='T1', title='two files', files=['src/a.py', 'tests/test_a.py'])
    st.tasks = [task]
    orch = Orchestrator(DummyClient(), ws, st, 'lead', 'review', task_sandbox=True, single_file_write=True)
    orch._begin_task_sandbox(task)
    assert task.changeset_id.startswith('cs-T1-')
    first = orch._current_write_target(task, '')
    assert first == 'src/a.py', first
    ok, _actions, obs = orch._enforce_single_file_actions(task, [
        {'type': 'write_file', 'path': 'src/a.py', 'content': 'def f():\n    return 1\n'},
        {'type': 'write_file', 'path': 'tests/test_a.py', 'content': 'def test_f():\n    assert True\n'},
    ], first, 0)
    assert not ok and '单文件施工违规' in obs
    assert not os.path.exists(os.path.join(root, 'src/a.py'))

    actions = [{'type': 'write_file', 'path': 'src/a.py', 'content': 'def f():\n    return 1\n'}]
    before = orch._snapshot_action_writes(actions)
    res = execute_actions(ws, actions, allowed_write_paths=set(task.files))
    orch._record_action_writes(task, actions, before, 0, res=res)
    assert orch._current_write_target(task, '') == 'tests/test_a.py'
    assert not orch._single_file_done_allowed(task)

    actions = [{'type': 'write_file', 'path': 'tests/test_a.py', 'content': 'def test_f():\n    assert True\n'}]
    before = orch._snapshot_action_writes(actions)
    res = execute_actions(ws, actions, allowed_write_paths=set(task.files))
    orch._record_action_writes(task, actions, before, 1, res=res)
    assert orch._single_file_done_allowed(task)
    cs = orch._current_task_changeset(task)
    assert len(cs.writes) == 2 and 'src/a.py' in cs.diff_summary
    orch._commit_task_sandbox(task)
    cid = st.changesets['_by_task']['T1']
    assert st.changesets[cid]['status'] == 'committed'
    assert all(r['status'] == 'committed' for r in st.changesets[cid]['manifest'])
    print('single file manifest smoke ok')
finally:
    shutil.rmtree(root)
