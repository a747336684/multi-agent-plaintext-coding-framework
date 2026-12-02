import os, tempfile, shutil, sys
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from project import ProjectState, Task, STATUS_DONE
from tools import Workspace
import context_index as CI

root = tempfile.mkdtemp(prefix='ci_menu_')
try:
    ws = Workspace(root)
    ws.write_file('src/core.py', 'class Engine:\n    def tick(self, n: int) -> int:\n        return n + 1\n')
    ws.write_file('src/app.py', 'from src.core import Engine\n\ndef run():\n    return Engine().tick(1)\n')
    ws.write_file('tests/test_app.py', 'from src.app import run\n\ndef test_run():\n    assert run() == 2\n')
    st = ProjectState(goal='smoke')
    st.world_spec = {'rules': [{'id': 'WS-1', 'title': 'Tick', 'text': 'tick is deterministic', 'scope': 'global'}]}
    st.contracts = {'C-1': {'id': 'C-1', 'kind': 'behavior', 'module': 'src/core.py', 'symbols': ['Engine.tick'], 'text': 'tick returns next int'}}
    dep = Task(id='T1', title='core', files=['src/core.py'], status=STATUS_DONE)
    task = Task(id='T2', title='app', files=['src/app.py', 'tests/test_app.py'], deps=['T1'], contract_ids=['C-1'], world_rule_ids=['WS-1'])
    st.tasks = [dep, task]
    menu = CI.build_candidate_menu(task, st, ws)
    ids = {m['id'] for m in menu}
    assert 'world:WS-1' in ids, ids
    assert 'contract:C-1' in ids, ids
    assert 'sig:src/core.py' in ids, ids
    assert 'body:src/core.py' in ids, ids
    floor = CI.deterministic_floor(task, st, ws, menu=menu)
    assert 'world:WS-1' in floor and 'contract:C-1' in floor and 'sig:src/core.py' in floor
    pack = CI.render_pack(menu, floor, focus_note='focus')
    assert 'tick is deterministic' in pack and 'Engine' in pack
    print('context menu smoke ok', len(menu), 'items', len(floor), 'floor')
finally:
    shutil.rmtree(root)
