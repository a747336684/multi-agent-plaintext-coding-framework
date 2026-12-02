import os, sys, tempfile, shutil
import pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from tools import Workspace
import changeset as C

root = tempfile.mkdtemp(prefix='changeset_meta_')
try:
    ws = Workspace(root)
    ws.write_file('src/a.py', 'def f():\n    return 1\n')
    cs = C.begin_task_changeset(ws, 'T1', ['src/a.py', 'tests/test_a.py'])
    assert cs.id.startswith('cs-T1-'), cs.id
    assert cs.base_revision
    assert cs.status == 'open'
    assert cs.manifest and cs.manifest[0]['path'] == 'src/a.py', cs.manifest
    before = ws.read_file('src/a.py')
    ws.write_file('src/a.py', 'def f():\n    return 2\n')
    after = ws.read_file('src/a.py')
    C.record_changeset_write(cs, 'src/a.py', before, after, source='file_protocol', step=0, ok=True)
    assert cs.writes and cs.writes[-1]['stats']['added'] >= 1
    assert 'src/a.py' in cs.diff_summary
    C.record_changeset_tests(cs, level='L1', exit_code=1, command='pytest -q', output_tail='FAILED tests/test_a.py::test_f')
    assert cs.status == 'testing'
    assert cs.tests_run and cs.tests_run[-1]['exit_code'] == 1
    ok = C.rollback_task_changeset(ws, cs, reason='smoke')
    assert ok and cs.status == 'rolled_back'
    assert ws.read_file('src/a.py') == before
    meta = cs.to_meta()
    for key in ['id','task_id','base_revision','manifest','writes','diff_summary','tests_run','rolled_back_at']:
        assert key in meta, key
    print('changeset metadata smoke ok')
finally:
    shutil.rmtree(root)
