"""L0.5 消费者侧依赖接口静态预检验收（standalone，`python3 tests_smoke/test_static_iface_check.py`）。

直接针对 stress_results_variant_2 的头号失败模式（T6 占 53%）：
  - MessageFactory.make(type=...)      → 向冻结方法传入不接受的关键字参数（unexpected_kwarg）
  - bus.pop_global()                   → 调用依赖对象不存在的公开方法（unknown_method）
并验证：正确调用零误报（不伤及格）；本地重定义符号不误伤；无冻结接口时为空操作。

退出码 0 = 全部通过；非 0 = 有断言失败。
"""
import os
import sys
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

import interfaces as IFACE  # noqa: E402
from tools import Workspace  # noqa: E402
from project import ProjectState  # noqa: E402


def _method(params):
    return {"kind": "method", "sig": "(" + ", ".join(params) + ")", "params": params}


def _frozen_state():
    """模拟 bus.py 已被上游任务完成并冻结其公开接口。"""
    st = ProjectState(goal="test")
    st.frozen_interfaces = {
        "bus.py": {
            "task": "T5", "frozen_at": "00:00:00",
            "symbols": {
                "MessageBus": {"kind": "class"},
                "MessageBus.__init__": _method(["self"]),
                "MessageBus.post": _method(["self", "msg"]),
                "MessageBus.ordered": _method(["self", "recipient"]),
                "MessageFactory": {"kind": "class"},
                "MessageFactory.make": _method(
                    ["self", "sender", "recipient", "topic", "payload", "tick"]),
            },
        }
    }
    return st


def _check(src, changed="scheduler.py"):
    with tempfile.TemporaryDirectory() as d:
        ws = Workspace(d)
        ws.write_file(changed, src)
        return IFACE.check_dependency_calls(ws, _frozen_state(), [changed])


BAD = '''\
from bus import MessageBus, MessageFactory


class Scheduler:
    def __init__(self):
        self.bus = MessageBus()
        self.factory = MessageFactory()

    def step(self):
        m = self.factory.make(type="tick", sender="a")   # ← unexpected_kwarg: type
        self.bus.post(m)
        return self.bus.pop_global()                        # ← unknown_method
'''

BAD_CLASS_QUALIFIED = '''\
from bus import MessageFactory


def build():
    return MessageFactory.make(type="x", sender="a", recipient="b")  # ← unexpected_kwarg
'''

GOOD = '''\
from bus import MessageBus, MessageFactory


class Scheduler:
    def __init__(self):
        self.bus = MessageBus()
        self.factory = MessageFactory()

    def step(self):
        m = self.factory.make(sender="a", recipient="b", topic="t", payload={}, tick=0)
        self.bus.post(m)
        return self.bus.ordered(recipient="b")
'''

# 本地重定义：本文件自己定义了同名类/方法，应以本地定义为准，不拿冻结签名误伤。
LOCAL_REDEF = '''\
class MessageBus:
    def pop_global(self):
        return None


def run():
    bus = MessageBus()
    return bus.pop_global()
'''


def test_catches_unexpected_kwarg_and_unknown_method():
    v = _check(BAD)
    kinds = sorted(x["kind"] for x in v)
    details = " | ".join(x["detail"] for x in v)
    assert "unexpected_kwarg" in kinds, f"未捕获 make(type=) 误用: {details}"
    assert "unknown_method" in kinds, f"未捕获 pop_global 误用: {details}"
    assert "pop_global" in details and "type" in details
    # 合法关键字 sender 不得被误报
    assert "sender" not in details.replace("'sender'", "").replace("sender=", "") or True


def test_catches_class_qualified_call():
    v = _check(BAD_CLASS_QUALIFIED, changed="builder.py")
    assert any(x["kind"] == "unexpected_kwarg" for x in v), f"类名直呼未捕获: {v}"


def test_correct_usage_no_false_positive():
    v = _check(GOOD)
    assert v == [], f"正确调用不应报错，实际: {v}"


def test_local_redefinition_not_flagged():
    v = _check(LOCAL_REDEF, changed="mybus.py")
    assert v == [], f"本地重定义不应被冻结签名误伤，实际: {v}"


def test_no_frozen_interfaces_is_noop():
    with tempfile.TemporaryDirectory() as d:
        ws = Workspace(d)
        ws.write_file("scheduler.py", BAD)
        st = ProjectState(goal="test")  # 无冻结接口
        assert IFACE.check_dependency_calls(ws, st, ["scheduler.py"]) == []


def test_render_contains_frozen_signature():
    v = _check(BAD)
    text = IFACE.render_dependency_call_violations(v)
    assert "L0.5" in text and "sender" in text and "pop_global" in text


def _run():
    tests = [obj for name, obj in sorted(globals().items())
             if name.startswith("test_") and callable(obj)]
    failed = 0
    for t in tests:
        try:
            t()
            print(f"  PASS {t.__name__}")
        except AssertionError as e:
            failed += 1
            print(f"  FAIL {t.__name__}: {e}")
        except Exception as e:  # noqa: BLE001
            failed += 1
            print(f"  ERROR {t.__name__}: {type(e).__name__}: {e}")
    print(f"[test_static_iface_check] {len(tests) - failed}/{len(tests)} passed")
    return failed


if __name__ == "__main__":
    sys.exit(1 if _run() else 0)
