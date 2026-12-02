import os, sys, tempfile, shutil, json
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from tools import Workspace
from project import ProjectState, Task, STATUS_DONE
from orchestrator import Orchestrator
import contracts_model as CM

class DummyClient:
    def chat(self, messages, model=None):
        raise RuntimeError('not used')

root = tempfile.mkdtemp(prefix='runtime_contract_governance_')
try:
    ws = Workspace(root)
    ws.write_file('src/core.py', 'class Core:\n    def run(self):\n        return 1\n')
    st = ProjectState(goal='runtime contract governance smoke', path=os.path.join(root, 'project.json'))
    impl = Task(id='T1', title='core impl', files=['src/core.py'], status=STATUS_DONE)
    st.add_tasks([impl])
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
    assert CM.contract_test_governance(st.contracts)['missing_count'] == 2

    created = orch._ensure_contract_test_tasks(reason='unit_missing_contract_tests')
    assert set(created) == {'CT-C-BEH-01', 'CT-C-INV-01'}, created
    created_tasks = {t.id: t for t in st.tasks if t.id in created}
    assert created_tasks['CT-C-BEH-01'].deps == ['T1']
    assert created_tasks['CT-C-INV-01'].deps == ['T1']
    assert created_tasks['CT-C-BEH-01'].contract_ids == ['C-BEH-01']
    assert created_tasks['CT-C-BEH-01'].files == ['tests/contract/test_c_beh_01_src_core.py']
    assert created_tasks['CT-C-BEH-01'].test_cmd == 'pytest -q tests/contract/test_c_beh_01_src_core.py'
    assert any(h.get('event') == 'contract_test_tasks_created' and h.get('reason') == 'unit_missing_contract_tests'
               for h in st.history), st.history

    # Idempotent: same missing contracts should not create duplicate tasks.
    again = orch._ensure_contract_test_tasks(reason='unit_missing_contract_tests_again')
    assert again == [], again
    assert len([t for t in st.tasks if t.id == 'CT-C-BEH-01']) == 1

    # When a generated contract-test task passes, it closes the governance loop by
    # linking its test file back to CONTRACTS.json / ProjectState.contracts.
    test_task = created_tasks['CT-C-BEH-01']
    test_task.status = STATUS_DONE
    ws.write_file(test_task.files[0], 'from src.core import Core\n\ndef test_core_run_contract():\n    assert Core().run() == 1\n')
    linked = orch._link_completed_contract_test_task(test_task)
    assert linked == ['C-BEH-01'], linked
    assert test_task.files[0] in st.contracts['C-BEH-01']['test_paths']
    assert st.contracts['C-BEH-01']['test_path'] == test_task.files[0]
    data = json.loads(open(os.path.join(root, 'CONTRACTS.json'), encoding='utf-8').read())
    clause = next(c for c in data['clauses'] if c['id'] == 'C-BEH-01')
    assert test_task.files[0] in clause['test_paths']
    assert any(h.get('event') == 'contract_test_task_linked' for h in st.history), st.history

    # Completing the second generated task should move governance to fully covered.
    second = created_tasks['CT-C-INV-01']
    second.status = STATUS_DONE
    ws.write_file(second.files[0], 'def test_core_invariant_contract():\n    x = {"v": 1}\n    before = dict(x)\n    assert x == before\n')
    assert orch._link_completed_contract_test_task(second) == ['C-INV-01']
    report = CM.contract_test_governance(st.contracts)
    assert report['missing_count'] == 0, report
    assert any(h.get('event') == 'contract_test_governance_ok' for h in st.history), st.history

    print('behavior contract runtime governance smoke ok')
finally:
    shutil.rmtree(root)
