import os, sys, tempfile, shutil
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from tools import Workspace
from project import ProjectState, Task
import impact_graph as IG
import quality_gates as QG

root = tempfile.mkdtemp(prefix='impact_graph_')
try:
    ws = Workspace(root)
    files = {
        'src/core.py': 'class Engine:\n    def tick(self):\n        return 1\n',
        'src/service.py': 'from src.core import Engine\n\ndef run():\n    return Engine().tick()\n',
        'src/app.py': 'from src.service import run\n\ndef main():\n    return run()\n',
        'tests/test_service.py': 'from src.service import run\n\ndef test_run():\n    assert run() == 1\n',
        'tests/test_app.py': 'from src.app import main\n\ndef test_main():\n    assert main() == 1\n',
        'tests/contract/test_contract_engine.py': 'from src.core import Engine\n\ndef test_contract_engine():\n    assert Engine().tick() == 1\n',
    }
    for p, body in files.items():
        ws.write_file(p, body)

    contracts = {
        'C-ENGINE-01': {
            'id': 'C-ENGINE-01', 'scope': 'module', 'module': 'src/core.py',
            'kind': 'behavior', 'symbols': ['Engine.tick'],
            'text': 'Engine.tick returns next value',
            'test_path': 'tests/contract/test_contract_engine.py',
        }
    }
    graph = IG.build_impact_graph(ws, contracts=contracts)
    assert 'src/service.py' in graph['reverse_deps']['src/core.py'], graph['reverse_deps']
    assert 'tests/contract/test_contract_engine.py' in graph['reverse_deps']['src/core.py'], graph['reverse_deps']
    assert 'src/app.py' in graph['transitive_reverse_deps']['src/core.py']
    assert graph['contract_files']['C-ENGINE-01'] == ['src/core.py']
    assert graph['file_contracts']['src/core.py'] == ['C-ENGINE-01']
    assert graph['contract_tests']['C-ENGINE-01'] == ['tests/contract/test_contract_engine.py']

    impacted = IG.impacted_tests(['src/core.py'], graph, contract_ids=['C-ENGINE-01'])
    assert 'tests/test_service.py' in impacted, impacted
    assert 'tests/test_app.py' in impacted, impacted
    assert 'tests/contract/test_contract_engine.py' in impacted, impacted

    # Fully qualified contract symbols should resolve to AST short Class.method.
    fq_graph = IG.build_impact_graph(ws, contracts={'C-FQ': {'id': 'C-FQ', 'symbols': ['pkg.src.core.Engine.tick']}})
    assert fq_graph['contract_files']['C-FQ'] == ['src/core.py']

    st = ProjectState(goal='impact smoke', path=os.path.join(root, 'project.json'))
    st.test_history = [
        {'passed': ['tests/test_service.py::test_run'], 'failed': []},
        {'passed': [], 'failed': ['tests/test_app.py::test_main']},
    ]
    assert QG.previously_passing_from_history(st) == {'tests/test_service.py::test_run'}
    assert QG.previously_failed_files_from_history(st) == ['tests/test_app.py']
    cmd = QG._pytest_files_cmd('"/usr/bin/python3" -m pytest -q', ['tests/test_service.py'])
    assert cmd.startswith('"/usr/bin/python3" -m pytest -v'), cmd

    print('impact graph contracts smoke ok')
finally:
    shutil.rmtree(root)
