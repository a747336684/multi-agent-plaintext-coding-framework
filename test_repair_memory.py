"""v11 repair_memory 单测（pytest-free：可直接 `python test_repair_memory.py`）。

覆盖：
  1) 断言证据抽取（expected vs actual）
  2) 历次失败记忆的记录 / 去重 / 渲染
  3) 鲁棒性：空输入、缺字段对象不崩
"""
import sys
import repair_memory as RM


class FakeTask:
    def __init__(self):
        self.attempts = 0
        self.repair_notes = []


_PYTEST_OUT = """\
============================= test session starts =============================
collected 1 item

test_calc.py F                                                            [100%]

================================== FAILURES ===================================
_________________________________ test_add ___________________________________

    def test_add():
>       assert add(2, 2) == 5
E       assert 4 == 5
E        +  where 4 = add(2, 2)

test_calc.py:8: AssertionError
=========================== short test summary info ===========================
FAILED test_calc.py::test_add - assert 4 == 5
"""


def test_extract_assertion_evidence():
    ev = RM.extract_assertion_evidence(_PYTEST_OUT)
    assert ev, "应抽到断言证据"
    assert "assert 4 == 5" in ev, ev
    assert "where 4 = add(2, 2)" in ev, ev
    assert "> " in ev or "assert add(2, 2) == 5" in ev, ev
    # 空输入鲁棒
    assert RM.extract_assertion_evidence("") == ""
    assert RM.extract_assertion_evidence(None) == ""
    print("ok test_extract_assertion_evidence")


def test_assertion_digest():
    dig = RM.assertion_digest(_PYTEST_OUT)
    assert "assert" in dig.lower(), dig
    assert "\n" not in dig
    assert RM.assertion_digest("") == ""
    print("ok test_assertion_digest")


def test_record_and_render():
    t = FakeTask()
    RM.record_failed_attempt(t, "logic_own", _PYTEST_OUT,
                             nodeids=["test_calc.py::test_add"])
    assert len(t.repair_notes) == 1
    assert t.repair_notes[0]["kind"] == "logic_own"
    assert t.repair_notes[0]["test"] == "test_add"
    # 同一错法重复：不堆叠，只更新序号 + repeated 计数
    t.attempts = 1
    RM.record_failed_attempt(t, "logic_own", _PYTEST_OUT,
                             nodeids=["test_calc.py::test_add"])
    assert len(t.repair_notes) == 1, t.repair_notes
    assert t.repair_notes[0].get("repeated", 1) == 2, t.repair_notes
    # 不同断言：新增一条
    other = _PYTEST_OUT.replace("assert 4 == 5", "assert 6 == 7").replace(
        "where 4 = add(2, 2)", "where 6 = add(3, 3)")
    t.attempts = 2
    RM.record_failed_attempt(t, "logic_own", other,
                             nodeids=["test_calc.py::test_add"])
    assert len(t.repair_notes) == 2, t.repair_notes
    hist = RM.render_repair_history(t)
    assert "历次失败尝试" in hist, hist
    assert "勿重复同一改法" in hist, hist
    assert "logic_own" in hist
    print("ok test_record_and_render")


def test_bounded_and_robust():
    t = FakeTask()
    for i in range(20):
        out = _PYTEST_OUT.replace("assert 4 == 5", "assert {} == 99".format(i))
        t.attempts = i
        RM.record_failed_attempt(t, "logic_own", out,
                                 nodeids=["test_calc.py::test_add"])
    assert len(t.repair_notes) <= 6, len(t.repair_notes)
    # 缺 repair_notes 属性的对象也不崩
    class Bare:
        pass
    RM.record_failed_attempt(Bare(), "logic_own", _PYTEST_OUT)
    assert RM.render_repair_history(Bare()) == ""
    assert RM.render_repair_history(object()) == ""
    print("ok test_bounded_and_robust")


def main():
    fns = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
        except AssertionError as e:
            failed += 1
            print("FAIL {}: {}".format(fn.__name__, e))
        except Exception as e:
            failed += 1
            print("ERROR {}: {!r}".format(fn.__name__, e))
    total = len(fns)
    print("\n{}/{} passed".format(total - failed, total))
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
