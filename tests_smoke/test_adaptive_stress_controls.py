import os, sys, tempfile, shutil, pathlib, json
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from tools import Workspace
from project import ProjectState, Task, STATUS_DONE, STATUS_REWORK
from orchestrator import Orchestrator


class DummyClient:
    def __init__(self):
        self.calls = []
    def chat(self, messages, model=None):
        self.calls.append((model, messages))
        return json.dumps({"add_ids": [], "priority_ids": [], "focus_note": "", "confidence": 1})


root = tempfile.mkdtemp(prefix="adaptive_stress_controls_")
_old_env = {k: os.environ.get(k) for k in ["N2A_BROKER_CACHE", "N2A_EXPLORE_ROUNDS"]}
try:
    # This smoke test verifies the optional broker cache override itself.
    os.environ["N2A_BROKER_CACHE"] = "1"
    os.environ.setdefault("N2A_EXPLORE_ROUNDS", "1")
    # 1) Construction-gap observations should not spend EXPLORE/Broker calls.
    ws = Workspace(os.path.join(root, "skip"))
    ws.write_file("src/a.py", "def a():\n    return 1\n", allow_remove_defs=True)
    st = ProjectState(goal="skip construction", path=os.path.join(ws.root, "project.json"))
    task = Task(id="T", title="t", files=["src/a.py", "tests/test_a.py"], feedback="manifest_pending: ChangeSet manifest 仍有未逐个写入的目标文件")
    st.tasks = [task]
    client = DummyClient()
    orch = Orchestrator(client, ws, st, "lead", "review", broker=True, explore=True, single_file_write=True)
    msgs = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
    out = orch._apply_broker(task, 1, task.feedback, msgs)
    assert out == msgs, out
    assert client.calls == [], client.calls
    assert any(h.get("event") == "broker_skipped_construction_gap" for h in st.history), st.history
    exp = orch._maybe_explore(task, 1, task.feedback)
    assert exp == "", exp
    assert any(h.get("event") == "explore_skipped_construction_gap" for h in st.history), st.history

    # 2) Identical broker requests should be cached and avoid repeat curation calls.
    ws2 = Workspace(os.path.join(root, "cache"))
    ws2.write_file("src/dep.py", "def dep():\n    return 1\n", allow_remove_defs=True)
    ws2.write_file("src/a.py", "from src.dep import dep\n", allow_remove_defs=True)
    st2 = ProjectState(goal="broker cache", path=os.path.join(ws2.root, "project.json"))
    dep = Task(id="D", title="dep", files=["src/dep.py"], status=STATUS_DONE)
    task2 = Task(id="T", title="t", files=["src/a.py"], deps=["D"], feedback="TypeError: bad call")
    st2.tasks = [dep, task2]
    client2 = DummyClient()
    orch2 = Orchestrator(client2, ws2, st2, "lead", "review", broker=True)
    orch2._apply_broker(task2, 1, "TypeError: bad call", msgs)
    n1 = len(client2.calls)
    orch2._apply_broker(task2, 1, "TypeError: bad call", msgs)
    n2 = len(client2.calls)
    assert n1 == 1 and n2 == 1, (n1, n2)
    assert any(h.get("event") == "broker_cache_hit" for h in st2.history), st2.history

    # 3) Interface-shaped failures in a downstream task should reopen/pause the
    # frozen owner instead of burning downstream attempts.
    ws3 = Workspace(os.path.join(root, "upstream"))
    st3 = ProjectState(goal="upstream pause", path=os.path.join(ws3.root, "project.json"))
    owner = Task(id="T1", title="messages", files=["miniagents/messages.py"], status=STATUS_DONE)
    down = Task(id="T4a", title="bus impl", files=["miniagents/bus.py"], deps=["T1"], status="doing")
    st3.tasks = [owner, down]
    st3.frozen_interfaces = {
        "miniagents/messages.py": {
            "task": "T1",
            "symbols": {
                "MessageFactory": {"kind": "class"},
                "MessageFactory.make": {"kind": "method", "sig": "(self, sender, recipient, topic, payload, tick)", "params": ["self", "sender", "recipient", "topic", "payload", "tick"]},
            },
        }
    }
    orch3 = Orchestrator(DummyClient(), ws3, st3, "lead", "review", interfaces=True)
    failed_output = """
    E TypeError: MessageFactory.make() missing 1 required positional argument: 'payload'
    tests/contract/test_behavior_bus.py:7: TypeError
    msg1 = MessageFactory.make('sender', 'A', 'topic', 'data', tick=2)
    """
    assert orch3._pause_for_upstream_interface_failure(down, failed_output) is True
    assert owner.status == STATUS_REWORK, owner.status
    assert down.status == STATUS_REWORK, down.status
    assert "等待上游接口修复" in down.feedback, down.feedback
    assert any(h.get("event") == "auto_upstream_interface_paused" and h.get("owner") == "T1" for h in st3.history), st3.history

    # 4) Default EXPLORE budget is now one round unless explicitly overridden.
    assert orch.explore_rounds == int(os.environ.get("N2A_EXPLORE_ROUNDS", "1"))

    print("adaptive stress controls smoke ok")
finally:
    for k, v in _old_env.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v
    shutil.rmtree(root)
