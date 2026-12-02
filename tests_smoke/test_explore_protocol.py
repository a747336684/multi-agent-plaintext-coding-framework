import os, shutil, sys, tempfile
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from tools import Workspace, parse_actions, execute_explore_actions
import context_index as CI
from project import ProjectState, Task, STATUS_DONE

root = tempfile.mkdtemp(prefix='explore_')
try:
    ws = Workspace(root)
    ws.write_file('src/core.py', 'class Engine:\n    def tick(self, n: int) -> int:\n        return n + 1\n\ndef helper():\n    return Engine().tick(1)\n')
    ws.write_file('tests/test_core.py', 'from src.core import Engine\n\ndef test_tick():\n    assert Engine().tick(1) == 2\n')
    st = ProjectState(goal='explore')
    done = Task(id='T1', title='core', files=['src/core.py'], status=STATUS_DONE)
    task = Task(id='T2', title='test', files=['tests/test_core.py'], deps=['T1'])
    st.tasks = [done, task]
    menu = CI.build_candidate_menu(task, st, ws)

    a = parse_actions('{"type":"grep","query":"Engine","paths":["src"]}')
    r = execute_explore_actions(ws, a, menu=menu)
    assert r.ok and 'src/core.py' in r.observation

    a = parse_actions('{"type":"get_signature","symbol":"Engine"}')
    r = execute_explore_actions(ws, a, menu=menu)
    assert r.ok and 'class Engine' in r.observation

    a = parse_actions('{"type":"find_callers","symbol":"tick"}')
    r = execute_explore_actions(ws, a, menu=menu)
    assert r.ok and 'tick' in r.observation

    a = parse_actions('{"type":"show_test","nodeid":"tests/test_core.py::test_tick"}')
    r = execute_explore_actions(ws, a, menu=menu)
    assert r.ok and 'def test_tick' in r.observation

    ctx_id = 'body:src/core.py'
    assert any(m['id'] == ctx_id for m in menu), [m['id'] for m in menu]
    a = parse_actions('{"type":"request_context","ids":["body:src/core.py","made_up"]}')
    r = execute_explore_actions(ws, a, menu=menu)
    assert r.ok and 'class Engine' in r.observation and 'ignored unknown ids' in r.observation

    a = parse_actions('{"type":"write_file","path":"x.py","content":"boom"}')
    r = execute_explore_actions(ws, a, menu=menu)
    assert not r.ok and 'forbidden' in r.observation and not os.path.exists(os.path.join(root, 'x.py'))

    a = parse_actions('{"type":"ready_to_write"}')
    r = execute_explore_actions(ws, a, menu=menu)
    assert r.ok and r.done
    print('explore protocol smoke ok')
finally:
    shutil.rmtree(root)
