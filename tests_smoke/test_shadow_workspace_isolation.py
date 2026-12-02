import os, sys, tempfile, shutil, time, threading
from concurrent.futures import ThreadPoolExecutor
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from tools import Workspace, create_shadow_workspace, workspace_file_hashes, changed_files_since, merge_shadow_workspace
from project import ProjectState, Task, STATUS_DONE
from orchestrator import Orchestrator

class DummyClient:
    def chat(self, messages, model=None):
        raise RuntimeError('not used')

class ShadowOrch(Orchestrator):
    def __init__(self, *args, write_path='src/a.py', write_body='def a():\n    return 2\n', approve=True, **kwargs):
        super().__init__(*args, **kwargs)
        self.write_path = write_path
        self.write_body = write_body
        self.approve = approve
    def plan(self):
        return
    def preflight(self):
        return
    def _work_task(self, task):
        self.ws.write_file(self.write_path, self.write_body, allow_remove_defs=True)
    def _review_task(self, task):
        if self.approve:
            task.status = STATUS_DONE
            self.state.log('approved', task=task.id)
            self.state.save()
            return True
        task.status = 'rework'
        task.feedback = 'not approved'
        self.state.save()
        return False

root = tempfile.mkdtemp(prefix='shadow_ws_')
try:
    main = Workspace(root)
    main.write_file('src/a.py', 'def a():\n    return 1\n')
    main.write_file('project.json', '{}')
    main.append_file('transcript.jsonl', '{"control": true}\n')
    main.write_file('.debug/turn.md', 'debug')

    base = workspace_file_hashes(main)
    sh = create_shadow_workspace(main, os.path.join(root, '.n2a_shadow', 'T1'))
    assert os.path.exists(os.path.join(sh.root, 'src/a.py'))
    assert not os.path.exists(os.path.join(sh.root, 'project.json'))
    assert not os.path.exists(os.path.join(sh.root, 'transcript.jsonl'))
    assert not os.path.exists(os.path.join(sh.root, '.debug', 'turn.md'))

    sh.write_file('src/a.py', 'def a():\n    return 2\n', allow_remove_defs=True)
    assert changed_files_since(sh, base) == ['src/a.py']
    assert main.read_file('src/a.py') == 'def a():\n    return 1\n'
    merge = merge_shadow_workspace(sh, main, base)
    assert merge['ok'] and merge['merged'] == ['src/a.py'], merge
    assert main.read_file('src/a.py') == 'def a():\n    return 2\n'

    # Conflict: main changed after shadow fork, so merge must refuse to overwrite.
    base2 = workspace_file_hashes(main)
    sh2 = create_shadow_workspace(main, os.path.join(root, '.n2a_shadow', 'T2'))
    sh2.write_file('src/a.py', 'def a():\n    return 3\n', allow_remove_defs=True)
    main.write_file('src/a.py', 'def a():\n    return 4\n', allow_remove_defs=True)
    conflict = merge_shadow_workspace(sh2, main, base2)
    assert not conflict['ok'] and conflict['conflicts'] == ['src/a.py'], conflict
    assert main.read_file('src/a.py') == 'def a():\n    return 4\n'

    # Orchestrator shadow mode: _work_task writes only to shadow; _run_task merges after approval.
    main.write_file('src/a.py', 'def a():\n    return 10\n', allow_remove_defs=True)
    st = ProjectState(goal='shadow orchestrator smoke', path=os.path.join(root, 'project.json'))
    task = Task(id='T3', title='shadow task', files=['src/a.py'])
    st.tasks = [task]
    orch = ShadowOrch(DummyClient(), main, st, 'lead', 'review', shadow_workspace=True,
                      write_path='src/a.py', write_body='def a():\n    return 11\n')
    ok = orch._run_task(task)
    assert ok is True
    assert main.read_file('src/a.py') == 'def a():\n    return 11\n'
    assert not os.path.exists(os.path.join(root, '.n2a_shadow', 'T3'))
    assert any(h.get('event') == 'shadow_workspace_begin' for h in st.history), st.history
    assert any(h.get('event') == 'shadow_workspace_merged' and h.get('merged') == ['src/a.py'] for h in st.history), st.history

    # Orchestrator shadow conflict after approval reverts the task to rework, not overwrite main.
    class ConflictOrch(ShadowOrch):
        def _review_task(self, task):
            # Simulate a concurrent mainline commit after shadow tests but before merge.
            self.ws.write_file('src/a.py', 'def a():\n    return 12\n', allow_remove_defs=True)  # shadow content
            main.write_file('src/a.py', 'def a():\n    return 99\n', allow_remove_defs=True)
            task.status = STATUS_DONE
            self.state.log('approved', task=task.id)
            self.state.save()
            return True
    base_body = 'def a():\n    return 20\n'
    main.write_file('src/a.py', base_body, allow_remove_defs=True)
    task2 = Task(id='T4', title='shadow conflict', files=['src/a.py'])
    st.tasks.append(task2)
    orch2 = ConflictOrch(DummyClient(), main, st, 'lead', 'review', shadow_workspace=True,
                         write_path='src/a.py', write_body='def a():\n    return 21\n')
    ok2 = orch2._run_task(task2)
    assert ok2 is False
    assert task2.status == 'rework'
    assert 'shadow merge conflict' in task2.feedback
    assert main.read_file('src/a.py') == 'def a():\n    return 99\n'
    assert any(h.get('event') == 'shadow_workspace_merge_conflict' for h in st.history), st.history

    # Concurrent shadow tasks must not serialize through a global self.ws swap.
    # Each thread should see its own shadow root while both are active.
    class ParallelOrch(ShadowOrch):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.active = 0
            self.max_active = 0
            self.seen_roots = {}
            self.lock = threading.Lock()
        def _work_task(self, task):
            with self.lock:
                self.active += 1
                self.max_active = max(self.max_active, self.active)
                self.seen_roots[task.id] = self.ws.root
            try:
                time.sleep(0.25)
                self.ws.write_file(task.files[0], f"def {task.id.lower()}():\n    return '{task.id}'\n", allow_remove_defs=True)
            finally:
                with self.lock:
                    self.active -= 1
        def _review_task(self, task):
            # The review phase must still see the same task-local shadow root.
            assert self.ws.root == self.seen_roots[task.id]
            task.status = STATUS_DONE
            self.state.log('approved', task=task.id)
            self.state.save()
            return True

    main.write_file('src/p1.py', 'def p1():\n    return "base"\n')
    main.write_file('src/p2.py', 'def p2():\n    return "base"\n')
    st2 = ProjectState(goal='parallel shadow smoke', path=os.path.join(root, 'project2.json'))
    p1 = Task(id='P1', title='parallel one', files=['src/p1.py'])
    p2 = Task(id='P2', title='parallel two', files=['src/p2.py'])
    st2.tasks = [p1, p2]
    porch = ParallelOrch(DummyClient(), main, st2, 'lead', 'review', shadow_workspace=True)
    with ThreadPoolExecutor(max_workers=2) as ex:
        results = list(ex.map(porch._run_task, [p1, p2]))
    assert results == [True, True]
    assert porch.max_active == 2, porch.max_active
    assert porch.seen_roots['P1'] != porch.seen_roots['P2'], porch.seen_roots
    assert '.n2a_shadow' in porch.seen_roots['P1'] and '.n2a_shadow' in porch.seen_roots['P2']
    assert main.read_file('src/p1.py') == "def p1():\n    return 'P1'\n"
    assert main.read_file('src/p2.py') == "def p2():\n    return 'P2'\n"
    assert any(h.get('event') == 'shadow_workspace_merged' and h.get('task') == 'P1' for h in st2.history)
    assert any(h.get('event') == 'shadow_workspace_merged' and h.get('task') == 'P2' for h in st2.history)

    print('shadow workspace isolation smoke ok')
finally:
    shutil.rmtree(root)
