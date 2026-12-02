import os, sys, tempfile, shutil, json
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from tools import Workspace
from project import ProjectState
from orchestrator import Orchestrator
import contracts_model as CM
import impact_graph as IG

class DummyClient:
    def chat(self, messages, model=None):
        raise RuntimeError('not used')

root = tempfile.mkdtemp(prefix='contract_governance_')
try:
    ws = Workspace(root)
    st = ProjectState(goal='contract governance smoke', path=os.path.join(root, 'project.json'))
    orch = Orchestrator(DummyClient(), ws, st, 'lead', 'review', structured_contracts=True)

    raw_contracts = {
        'clauses': [
            {'id': 'C-BEH-01', 'scope': 'module', 'module': 'src/core.py', 'kind': 'behavior',
             'symbols': ['Core.run'], 'text': 'Core.run returns processed value'},
            {'id': 'C-INV-01', 'scope': 'module', 'module': 'src/core.py', 'kind': 'invariant',
             'symbols': ['Core'], 'text': 'Core never mutates input'},
            {'id': 'C-IFACE-01', 'scope': 'module', 'module': 'src/core.py', 'kind': 'interface',
             'symbols': ['Core.run'], 'text': 'Core.run signature is stable'},
        ]
    }
    orch._ingest_contracts(raw_contracts)
    report = CM.contract_test_governance(st.contracts)
    assert report['missing_count'] == 2, report
    assert {m['id'] for m in report['missing_behavior_tests']} == {'C-BEH-01', 'C-INV-01'}

    tests = [
        {'contract_id': 'C-BEH-01', 'path': 'tests/contract/test_beh_core.py',
         'code': 'from src.core import Core\n\ndef test_core_run_contract():\n    assert True\n'},
        {'contract_ids': ['C-INV-01', 'C-MISSING'], 'path': 'tests/contract/test_inv_core.py',
         'code': 'def test_inv_contract():\n    assert True\n'},
        {'path': 'tests/contract/test_infer_C-BEH-01.py',
         'code': '# mentions C-BEH-01 so linkage can be inferred\ndef test_infer():\n    assert True\n'},
        {'path': 'tests/contract/test_unlinked.py', 'code': 'def test_unlinked():\n    assert True\n'},
    ]
    orch._ingest_planner_contract_tests(tests)

    assert os.path.exists(os.path.join(root, 'tests/contract/test_beh_core.py'))
    assert os.path.exists(os.path.join(root, 'CONTRACT_TEST_GOVERNANCE.md'))
    data = json.loads(open(os.path.join(root, 'CONTRACTS.json'), encoding='utf-8').read())
    assert data['governance']['missing_count'] == 0, data['governance']
    assert 'tests/contract/test_beh_core.py' in st.contracts['C-BEH-01']['test_paths']
    assert 'tests/contract/test_infer_C-BEH-01.py' in st.contracts['C-BEH-01']['test_paths']
    assert 'tests/contract/test_inv_core.py' in st.contracts['C-INV-01']['test_paths']
    assert 'test_path' in st.contracts['C-BEH-01']

    events = [h for h in st.history if h.get('event') == 'planner_contract_tests_written']
    assert events and events[-1]['linked'] == 3, events
    assert any('unknown contract_ids' in d for d in events[-1]['diagnostics']), events[-1]
    assert any('no resolvable contract_id' in d for d in events[-1]['diagnostics']), events[-1]
    assert any(h.get('event') == 'contract_test_governance_ok' for h in st.history), st.history

    ws.write_file('src/core.py', 'class Core:\n    def run(self):\n        return 1\n')
    graph = IG.build_impact_graph(ws, contracts=st.contracts)
    assert sorted(graph['contract_tests']['C-BEH-01']) == sorted(st.contracts['C-BEH-01']['test_paths'])
    impacted = IG.impacted_tests(['src/core.py'], graph, contract_ids=['C-BEH-01'])
    assert 'tests/contract/test_beh_core.py' in impacted, impacted
    assert 'tests/contract/test_infer_C-BEH-01.py' in impacted, impacted

    print('contract test governance smoke ok')
finally:
    shutil.rmtree(root)
