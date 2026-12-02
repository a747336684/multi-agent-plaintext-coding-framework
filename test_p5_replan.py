"""
P5 验收测试：动态重规划（replanner）+ superseded-aware 调度。
确定性、无需 LLM / 网络；既可被 pytest 收集，也可 `python test_p5_replan.py` 直接跑。

覆盖 §15 / Phase 5 验收点：
1. 大任务/多文件 -> mechanical_split 拆成两个各自可测试的子域，原任务 supersede，依赖重定向。
2. 会形成循环的补丁 -> 被拒绝，且不发生任何突变（simulate-then-commit）。
3. should_replan 触发器：reviewer / 连续 unknown / oversized / 每任务只一次。
4. 调度：next_ready 跳过 superseded；all_done 把 superseded 视为已解决。
5. apply_replan 应用 LLM plan_patch（含 contract_changes）；无效补丁回退到 mechanical_split。
"""
import os
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import replanner as RP
from project import (ProjectState, Task,
                     STATUS_DONE, STATUS_TODO, STATUS_REWORK)


def _new_state():
    d = tempfile.mkdtemp(prefix="p5_")
    return ProjectState(goal="build a system", path=os.path.join(d, "project.json"))


def _logger(st):
    return lambda ev, **kw: st.log(ev, **kw)


def test_mechanical_split_and_redirect():
    st = _new_state()
    t1 = Task(id="T1", title="core", files=[
        "src/a.py", "src/c.py", "tests/test_a.py", "tests/test_c.py"], deps=[],
              test_cmd="pytest -q tests/test_a.py tests/test_c.py")
    t2 = Task(id="T2", title="dependent", files=["src/b.py"], deps=["T1"])
    st.add_tasks([t1, t2])

    res = RP.mechanical_split(st, t1, logger=_logger(st))
    assert res["ok"], res
    # 原任务 supersede
    assert t1.superseded_by, "原任务应被 supersede"
    ids = {t.id for t in st.tasks}
    assert {"T1a", "T1b"} <= ids, ids
    a, b = st.get("T1a"), st.get("T1b")
    # 每个子域都保留实现+测试，确保可独立通过客观闸门
    assert a.files == ["src/a.py", "tests/test_a.py"], a.files
    assert b.files == ["src/c.py", "tests/test_c.py"], b.files
    assert "T1a" in b.deps, b.deps
    assert b.test_cmd == "pytest -q tests/test_c.py"
    # 下游依赖从 T1 重定向到新任务
    assert "T1" not in t2.deps, t2.deps
    assert "T1b" in t2.deps, t2.deps
    # 调度：跳过 superseded，先取就绪的 T1a
    assert st.next_ready().id == "T1a"
    # 全部新任务 + T2 完成后，all_done 为真（T1 superseded 忽略）
    for tid in ("T1a", "T1b", "T2"):
        st.get(tid).status = STATUS_DONE
    assert st.all_done() is True
    print("PASS test_mechanical_split_and_redirect")


def test_cycle_rejected_without_mutation():
    st = _new_state()
    x = Task(id="X", title="x", files=["src/x.py"], deps=[])
    y = Task(id="Y", title="y", files=["src/y.py"], deps=["X"])
    st.add_tasks([x, y])
    # 新任务 N 依赖 Y；supersede X 会把 Y 的依赖重定向到 N => N->Y->N 成环。
    n = Task(id="N", title="n", files=["src/n.py"], deps=["Y"])
    res = RP._apply(st, x, [n], ["X"], [], [], "cycle_case", logger=_logger(st))
    assert res["ok"] is False and res["reason"] == "cycle", res
    # 无任何突变
    assert st.get("N") is None, "形成环时不得提交新任务"
    assert not x.superseded_by, "形成环时不得 supersede"
    assert y.deps == ["X"], y.deps
    print("PASS test_cycle_rejected_without_mutation")


def test_should_replan_triggers():
    st = _new_state()
    tk = Task(id="B1", title="b", files=["src/x.py", "tests/test_x.py"], deps=[])
    st.add_tasks([tk])
    # 无失败、无触发 -> 不重规划
    assert RP.should_replan(st, tk)[0] is False
    # reviewer 显式触发
    assert RP.should_replan(st, tk, trigger="reviewer")[0] is True
    # 连续 2 次 unknown
    st.log("failure_classified", task="B1", kind="unknown")
    st.log("failure_classified", task="B1", kind="unknown")
    ok, reason = RP.should_replan(st, tk)
    assert ok and reason == "consecutive_unknown", (ok, reason)
    # exhausted + 连续真实失败
    st2 = _new_state()
    t2 = Task(id="C1", title="c", files=["src/c.py"], deps=[])
    st2.add_tasks([t2])
    st2.log("failure_classified", task="C1", kind="logic_own")
    st2.log("failure_classified", task="C1", kind="integration")
    assert RP.should_replan(st2, t2, trigger="exhausted")[0] is True
    # 纯 format/none 不应在 exhausted 下触发
    st3 = _new_state()
    t3 = Task(id="D1", title="d", files=["src/d.py"], deps=[])
    st3.add_tasks([t3])
    st3.log("failure_classified", task="D1", kind="format")
    st3.log("failure_classified", task="D1", kind="none")
    assert RP.should_replan(st3, t3, trigger="exhausted")[0] is False
    # oversized
    big = Task(id="E1", title="big", files=["a.py", "b.py", "c.py"], deps=[])
    st.add_tasks([big])
    assert RP.oversized_task(big) is True
    assert RP.should_replan(st, big)[0] is True
    # 每任务只重规划一次
    st.log("replan_applied", task="E1")
    assert RP.should_replan(st, big, trigger="reviewer")[0] is False
    print("PASS test_should_replan_triggers")


def test_apply_llm_plan_patch():
    st = _new_state()
    p = Task(id="P1", title="p", files=[
        "src/p.py", "src/q.py", "tests/test_p.py", "tests/test_q.py"], deps=[])
    d = Task(id="P2", title="d", files=["src/d.py"], deps=["P1"])
    st.add_tasks([p, d])
    patch = {"plan_patch": {
        "supersede": ["P1"],
        "new_tasks": [
            {"id": "P1x", "title": "domain p", "files": ["src/p.py", "tests/test_p.py"], "deps": [],
             "test_cmd": "pytest -q tests/test_p.py", "bogus_field": "ignored"},
            {"id": "P1y", "title": "domain q", "files": ["src/q.py", "tests/test_q.py"], "deps": ["P1x"],
             "test_cmd": "pytest -q tests/test_q.py"},
        ],
        "dependency_changes": [],
        "contract_changes": [{"id": "C1", "text": "P must expose foo()"}],
        "reason": "boundary split",
    }}
    res = RP.apply_replan(patch, st, p, reason="reviewer_replan_request", logger=_logger(st))
    assert res["ok"], res
    assert p.superseded_by
    assert st.get("P1x") and st.get("P1y")
    # 未知字段被过滤掉（不崩溃）
    assert not hasattr(st.get("P1x"), "bogus_field")
    # 下游重定向
    assert "P1" not in d.deps
    assert ("P1x" in d.deps) or ("P1y" in d.deps), d.deps
    # 契约写入
    assert "C1" in st.contracts, st.contracts
    print("PASS test_apply_llm_plan_patch")


def test_apply_replan_fallback_to_mechanical():
    st = _new_state()
    t = Task(id="F1", title="f", files=[
        "src/f.py", "src/g.py", "tests/test_f.py", "tests/test_g.py"], deps=[])
    st.add_tasks([t])
    # 空补丁 -> 回退到 mechanical_split
    res = RP.apply_replan({"plan_patch": {"new_tasks": [], "supersede": []}},
                          st, t, logger=_logger(st))
    assert res["ok"], res
    assert t.superseded_by
    assert {"F1a", "F1b"} <= {x.id for x in st.tasks}
    print("PASS test_apply_replan_fallback_to_mechanical")


def test_too_small_to_split():
    st = _new_state()
    t = Task(id="S1", title="single", files=["src/only.py"], deps=[])
    st.add_tasks([t])
    res = RP.mechanical_split(st, t, logger=_logger(st))
    assert res["ok"] is False, res  # 只有 1 个文件，无法拆分 -> 交回调用方 block
    assert not t.superseded_by
    print("PASS test_too_small_to_split")


def _run_all():
    fns = [test_mechanical_split_and_redirect, test_cycle_rejected_without_mutation,
           test_should_replan_triggers, test_apply_llm_plan_patch,
           test_apply_replan_fallback_to_mechanical, test_too_small_to_split]
    for fn in fns:
        fn()
    print(f"\nALL {len(fns)} P5 TESTS PASSED")


if __name__ == "__main__":
    _run_all()
