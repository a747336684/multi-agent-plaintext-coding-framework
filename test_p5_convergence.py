"""P5.1 重规划收敛护栏的单元测试（无 pytest 依赖，可直接 python3 运行）。

验证：
  1. 血缘深度计算正确；T1 -> T1a -> T1aa 深度为 2。
  2. 达到 max_depth 时 should_replan 拒绝重规划（即使 Reviewer 显式请求），
     并记录 replan_blocked_convergence(max_depth)。
  3. 退化血缘（深度 1 且无任何 DONE）被拦截，reason=no_progress。
  4. 有进展血缘（深度 1 且已有 DONE）不被拦截，可继续重规划。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from project import STATUS_DONE, STATUS_REWORK
import replanner as RP


class FakeTask:
    def __init__(self, tid, status=STATUS_REWORK):
        self.id = tid
        self.status = status
        self.superseded_by = ""
        self.files = ["a.py", "test_a.py"]
        self.deps = []


class FakeState:
    def __init__(self):
        self.history = []
        self._tasks = {}

    def add(self, t):
        self._tasks[t.id] = t

    def get(self, tid):
        return self._tasks.get(tid)

    def log(self, event, **kw):
        self.history.append({"event": event, **kw})


def _applied(state, origin, new_tasks):
    state.history.append({"event": "replan_applied", "task": origin, "new_tasks": new_tasks})


def _last_conv(state):
    for h in reversed(state.history):
        if h.get("event") == "replan_blocked_convergence":
            return h
    return None


def test_depth_calc():
    st = FakeState()
    _applied(st, "T1", ["T1a"])
    _applied(st, "T1a", ["T1aa"])
    assert RP.lineage_replan_depth(st, "T1aa") == 2, RP.lineage_replan_depth(st, "T1aa")
    assert RP.lineage_replan_depth(st, "T1a") == 1
    assert RP.lineage_replan_depth(st, "T1") == 0
    print("[ok] depth calc")


def test_max_depth_guard():
    os.environ["N2A_REPLAN_MAX_DEPTH"] = "2"
    st = FakeState()
    _applied(st, "T1", ["T1a"])
    _applied(st, "T1a", ["T1aa"])
    t = FakeTask("T1aa")
    st.add(t)
    do_it, reason = RP.should_replan(st, t, trigger="reviewer")
    assert do_it is False, (do_it, reason)
    ev = _last_conv(st)
    assert ev and ev.get("reason") == "max_depth", ev
    print("[ok] max_depth guard blocks reviewer replan at depth>=2")


def test_no_progress_guard():
    os.environ["N2A_REPLAN_MAX_DEPTH"] = "3"
    st = FakeState()
    _applied(st, "T2", ["T2a", "T2b"])  # depth 1, no DONE anywhere
    for tid in ("T2", "T2a", "T2b"):
        st.add(FakeTask(tid))
    t = st.get("T2a")
    do_it, reason = RP.should_replan(st, t, trigger="reviewer")
    assert do_it is False, (do_it, reason)
    ev = _last_conv(st)
    assert ev and ev.get("reason") == "no_progress", ev
    print("[ok] no_progress guard blocks degenerate lineage")


def test_progress_allows_replan():
    os.environ["N2A_REPLAN_MAX_DEPTH"] = "3"
    st = FakeState()
    _applied(st, "T3", ["T3a", "T3b"])  # depth 1
    st.add(FakeTask("T3"))
    st.add(FakeTask("T3a", status=STATUS_DONE))  # lineage has progress
    st.add(FakeTask("T3b"))
    t = st.get("T3b")
    do_it, reason = RP.should_replan(st, t, trigger="reviewer")
    assert do_it is True and reason == "reviewer_replan_request", (do_it, reason)
    assert _last_conv(st) is None, "should not have blocked"
    print("[ok] progress lineage still allowed to replan")


if __name__ == "__main__":
    test_depth_calc()
    test_max_depth_guard()
    test_no_progress_guard()
    test_progress_allows_replan()
    os.environ.pop("N2A_REPLAN_MAX_DEPTH", None)
    print("\nP5.1 CONVERGENCE ACCEPTANCE OK (4/4)")
