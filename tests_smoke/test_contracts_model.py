import os, sys, tempfile, shutil, json
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from tools import Workspace
from project import ProjectState, Task
from orchestrator import Orchestrator
import contracts_model as CM
import replanner as RP

class DummyClient:
    def chat(self, messages, model=None):
        raise RuntimeError('not used')

root = tempfile.mkdtemp(prefix='contracts_model_')
try:
    ws = Workspace(root)
    st = ProjectState(goal='contracts smoke', path=os.path.join(root, 'project.json'))
    orch = Orchestrator(DummyClient(), ws, st, 'lead', 'review', structured_contracts=True)

    raw = {
        'clauses': [
            {'id': 'C-API-01', 'scope': 'module', 'module': 'src/api.py', 'kind': 'behavior',
             'symbols': ['parse'], 'text': 'parse returns normalized values'},
            {'id': 'C-API-01', 'scope': 'weird', 'module': 'src/api.py', 'kind': 'unknown',
             'symbols': ['format'], 'text': 'format is stable'},
            {'id': 'EMPTY'},
        ]
    }
    normalized, diagnostics = CM.normalize_contracts(raw, source='planner')
    assert 'C-API-01' in normalized
    assert 'C-API-01-2' in normalized, normalized
    assert 'EMPTY' not in normalized
    assert diagnostics

    orch._ingest_contracts(raw)
    assert set(st.contracts) == {'C-API-01', 'C-API-01-2'}
    assert os.path.exists(os.path.join(root, 'CONTRACTS.json'))
    assert os.path.exists(os.path.join(root, 'CONTRACTS.md'))
    data = json.loads(open(os.path.join(root, 'CONTRACTS.json'), encoding='utf-8').read())
    assert data['version'] == 1 and len(data['clauses']) == 2

    t_ok = Task(id='T1', title='ok', files=['src/api.py'], contract_ids=['C-API-01'])
    assert orch._validate_contract_refs([t_ok], strict=True) == []
    rendered = orch._task_contracts(t_ok)
    assert 'C-API-01' in rendered and 'parse returns' in rendered
    assert 'C-API-01-2' not in rendered

    t_bad = Task(id='T2', title='bad', files=['src/other.py'], contract_ids=['C-MISSING'])
    try:
        orch._validate_contract_refs([t_bad], strict=True)
        raise AssertionError('missing contract ref did not fail')
    except RuntimeError as e:
        assert 'C-MISSING' in str(e)

    # Replanner contract_changes must use the same normalized model.
    origin = Task(id='P1', title='origin', files=['src/a.py', 'tests/test_a.py'], contract_ids=['C-API-01'])
    st.tasks = [origin]
    res = RP.apply_replan({'plan_patch': {
        'new_tasks': [{'id': 'P1a', 'title': 'impl', 'files': ['src/a.py'], 'contract_ids': ['C-API-01']}],
        'supersede': ['P1'],
        'dependency_changes': [],
        'contract_changes': [{'id': 'C-REPLAN-01', 'text': 'new observable contract', 'symbols': ['A']}],
    }}, st, origin, reason='smoke')
    assert res['ok'], res
    assert st.contracts['C-REPLAN-01']['source'] == 'replanner'
    assert st.contracts['C-REPLAN-01']['kind'] == 'other'

    print('contracts model smoke ok')
finally:
    shutil.rmtree(root)
