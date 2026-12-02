import os, sys, tempfile, shutil, pathlib, json, zipfile, subprocess
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from tools import Workspace
from project import ProjectState, Task, STATUS_DONE, STATUS_REWORK
from orchestrator import Orchestrator
import replanner as RP


class DummyClient:
    def chat(self, messages, model=None):
        return json.dumps({"add_ids": [], "priority_ids": [], "focus_note": "", "confidence": 1})

root = tempfile.mkdtemp(prefix="latest_stress_controls_")
try:
    # 1) Bare class constructor mentions should NOT trigger upstream handoff.
    # This guards the false positives seen in the latest stress run:
    # MessageBus(...), LogicalClock(...), Blackboard(...) were ordinary downstream
    # behavior context, not proof that those frozen owners were wrong.
    ws = Workspace(os.path.join(root, "false_positive"))
    st = ProjectState(goal="no false owner", path=os.path.join(ws.root, "project.json"))
    owner = Task(id="T2", title="clock", files=["miniagents/clock.py"], status=STATUS_DONE)
    down = Task(id="T6", title="scheduler", files=["miniagents/scheduler.py"], deps=["T2"], status="doing")
    st.tasks = [owner, down]
    st.frozen_interfaces = {
        "miniagents/clock.py": {
            "task": "T2",
            "symbols": {
                "LogicalClock": {"kind": "class"},
                "LogicalClock.advance": {"kind": "method", "sig": "(self)", "params": ["self"]},
            },
        }
    }
    orch = Orchestrator(DummyClient(), ws, st, "lead", "review", interfaces=True)
    class_only_output = """
    def test_scheduler_clock_ticks_precisely():
        clock = LogicalClock()
        bus = MessageBus()
        assert clock.now() == 1
    E AssertionError: assert 0 == 1
    """
    assert orch._pause_for_upstream_interface_failure(down, class_only_output) is False
    assert owner.status == STATUS_DONE, owner.status
    assert down.status == "doing", down.status

    # 2) Exact callable symbol mentions still trigger a safe upstream pause.
    callable_output = """
    E TypeError: LogicalClock.advance() takes 1 positional argument but 2 were given
    scheduler.py:12: in dispatch_once
    self.clock.advance(1)
    """
    assert orch._pause_for_upstream_interface_failure(down, callable_output) is True
    assert owner.status == STATUS_REWORK, owner.status
    assert down.status == STATUS_REWORK, down.status
    assert any(h.get("event") == "auto_upstream_interface_paused" and h.get("reason") == "callable_symbol_in_failure" for h in st.history), st.history

    # 3) A one-implementation/one-test task is already the smallest atomic unit.
    # Splitting it into an implementation-only child would point pytest at a
    # test file that disappears with the rejected parent shadow.
    st2 = ProjectState(goal="split test cmd", path=os.path.join(root, "project2.json"))
    big = Task(id="T3", title="blackboard", files=["miniagents/blackboard.py", "tests/test_blackboard.py"], test_cmd="pytest -q tests/test_blackboard.py")
    st2.tasks = [big]
    res = RP.mechanical_split(st2, big, reason="test")
    assert not res.get("ok") and res.get("reason") == "cannot_split_atomically", res
    assert st2.get("T3a") is None and st2.get("T3b") is None

    # A larger task may still split when each child owns implementation + tests.
    st3 = ProjectState(goal="atomic split", path=os.path.join(root, "project3.json"))
    large = Task(id="T8", title="two domains", files=[
        "pkg/alpha.py", "pkg/beta.py", "tests/test_alpha.py", "tests/test_beta.py"],
        test_cmd="pytest -q tests/test_alpha.py tests/test_beta.py")
    st3.tasks = [large]
    res = RP.mechanical_split(st3, large, reason="test")
    assert res.get("ok"), res
    a, b = st3.get("T8a"), st3.get("T8b")
    assert a and "pkg/alpha.py" in a.files and "tests/test_alpha.py" in a.files, a
    assert b and "pkg/beta.py" in b.files and "tests/test_beta.py" in b.files, b
    assert RP._atomic_testability_error(st3, large, [a, b]) == ""

    # Planner omissions are repaired before coding: a pytest target that no
    # task owns becomes part of the runner task's writable manifest.
    ws4 = Workspace(os.path.join(root, "boundary_repair"))
    st4 = ProjectState(goal="repair missing test", path=os.path.join(ws4.root, "project4.json"))
    broken = Task(id="T9", title="scheduler", files=["pkg/scheduler.py"],
                  test_cmd="pytest -q tests/test_scheduler.py")
    st4.tasks = [broken]
    orch4 = Orchestrator(DummyClient(), ws4, st4, "lead", "review")
    repairs = orch4._normalize_task_test_boundaries([broken], source="smoke")
    assert repairs and "tests/test_scheduler.py" in broken.files, (repairs, broken.files)
    missing = orch4._precheck_test_collection(broken)
    assert "pytest 目标文件不存在" in missing, missing

    # 4) stress zip now separates true failures from diagnostic control events.
    repo = pathlib.Path(__file__).resolve().parents[1]
    out_dir = os.path.join(root, "stress_out")
    zip_name = "latest_check.zip"
    cp = subprocess.run([
        sys.executable, str(repo / "stress_runner.py"), "--rounds", "1", "--dry-run",
        "--clean", "--out-dir", out_dir, "--zip", zip_name,
    ], cwd=str(repo), text=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=30)
    assert cp.returncode == 0, cp.stdout
    with zipfile.ZipFile(os.path.join(out_dir, zip_name)) as zf:
        names = set(zf.namelist())
        assert "failure_events.csv" in names, names
        assert "diagnostic_events.csv" in names, names
        md = zf.read("stress_summary.md").decode("utf-8")
    assert "Diagnostic control events" in md, md
    assert "extracted true failure events" in md, md

    print("latest stress controls smoke ok")
finally:
    shutil.rmtree(root)
