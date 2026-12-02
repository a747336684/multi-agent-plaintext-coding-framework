"""
P3 分层质量闸门（Quality Gates，对应指南 §13）。

L0  编译/导入/静态：对 changed .py 做 compile() 预检（确定、进程内、安全）。
L1  当前任务测试：task.test_cmd（权威闸门，与旧行为一致）。
L2  影响测试：impacted_tests(changed_files) + 契约测试 + 上次相关失败测试。
     —— 只在「之前绿、现在红」（回归）或契约测试红时 block；
         从未绿过的下游测试失败只记录不阻断（避免阻住上游任务）。
L3  里程碑/全量回归：里程碑完成或核心接口变更时跑全量 pytest。

设计约束：无 function call；确定性；任何异常降级为“只跑 L1”，绝不阻断主流程。
测试结果写入 state.test_history（供回归判定与 failure_classifier 的 previously_passing_tests）。
"""
from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field

import impact_graph as IG

_STATUS_RE = re.compile(r'(?m)^(?P<node>[^\s:]+\.py::[^\s]+?)\s+(?P<st>PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b')
_FAILED_RE = re.compile(r'(?m)^(?:FAILED|ERROR)\s+([^\s]+::[^\s]+)')


@dataclass
class GateResult:
    ok: bool = True
    level: str = ""                # 首个失败层（L0/L1/L2/L3），空=全部通过
    exit_code: int = 0
    output: str = ""              # 回灌给 coder 的失败文本
    ran_levels: list = field(default_factory=list)
    failed_nodeids: list = field(default_factory=list)
    passed_nodeids: list = field(default_factory=list)
    regressed_nodeids: list = field(default_factory=list)
    contract_failures: list = field(default_factory=list)
    impacted_files: list = field(default_factory=list)
    note: str = ""
    l1_output: str = ""


def _norm(p: str) -> str:
    return (p or "").replace("\\", "/")


def _parse_statuses(output: str) -> dict:
    """从 pytest -v 输出解析 {nodeid: 'passed'|'failed'|...}。解析不到时回退到 FAILED 行。"""
    st = {}
    for m in _STATUS_RE.finditer(output or ""):
        st[_norm(m.group("node"))] = m.group("st").lower()
    if not st:
        for nid in _FAILED_RE.findall(output or ""):
            st[_norm(nid)] = "failed"
    return st


def _compile_changed(ws, changed_files) -> str:
    """L0：对 changed 的 .py 做 compile() 预检。返回报错汇总（空=通过）。"""
    errs = []
    for rel in changed_files or []:
        rel = _norm(rel)
        if not rel.endswith(".py"):
            continue
        full = os.path.join(getattr(ws, "root", "."), rel)
        if not os.path.exists(full):
            continue
        try:
            src = ws.read_file(rel, max_bytes=1_000_000)
            compile(src, rel, "exec")
        except SyntaxError as e:
            errs.append(f"  - {rel}: 第{e.lineno}行 语法错误：{e.msg}")
        except Exception as e:
            errs.append(f"  - {rel}: {type(e).__name__}: {e}")
    return "\n".join(errs)


def previously_passing_from_history(state, only_files=None) -> set:
    """从 state.test_history 汇总历史上曾绿过的 nodeid 集合（最终状态以最后一次为准）。"""
    last = {}
    for row in getattr(state, "test_history", []) or []:
        for nid in row.get("passed", []) or []:
            last[_norm(nid)] = True
        for nid in row.get("failed", []) or []:
            last[_norm(nid)] = False
    passed = {nid for nid, ok in last.items() if ok}
    if only_files:
        pref = tuple(_norm(f) for f in only_files)
        passed = {n for n in passed if n.split("::", 1)[0] in pref}
    return passed


def previously_failed_files_from_history(state, only_files=None, limit: int = 20) -> list:
    """Return recent failed test files from history, newest first, de-duped.

    These files are useful L2 probes even when they were not previously green:
    repeated failures often identify the same integration seam.  L2 still only
    blocks on regressions/contract failures; this just makes selection precise.
    """
    out, seen = [], set()
    rows = list(getattr(state, "test_history", []) or [])
    allowed = {_norm(f) for f in (only_files or [])} if only_files else None
    for row in reversed(rows):
        for nid in row.get("failed", []) or []:
            path = _norm(str(nid).split("::", 1)[0])
            if not path or path in seen:
                continue
            if allowed and path not in allowed:
                continue
            seen.add(path)
            out.append(path)
            if len(out) >= limit:
                return list(reversed(out))
    return list(reversed(out))


def _record_history(state, task_id, level, exit_code, statuses):
    if state is None:
        return
    passed = [n for n, s in statuses.items() if s in ("passed", "xpass")]
    failed = [n for n, s in statuses.items() if s in ("failed", "error")]
    row = {"t": time.strftime("%H:%M:%S"), "task": task_id, "level": level,
           "exit": exit_code, "passed": passed, "failed": failed}
    try:
        hist = getattr(state, "test_history", None)
        if hist is None:
            state.test_history = []
            hist = state.test_history
        hist.append(row)
        del hist[:-400]  # 有界
    except Exception:
        pass


def _pytest_files_cmd(base_cmd: str, files) -> str:
    """用全局测试命令的 pytest 前缀 + -v + 指定文件，用于 L2/L3。"""
    base = (base_cmd or "pytest -q").strip()
    parts = base.split()
    # Preserve common normalized form: "python" -m pytest ...
    if len(parts) >= 3 and parts[1] == "-m" and parts[2] == "pytest":
        head = " ".join(parts[:3])
    else:
        head = parts[0] if parts else "pytest"
        if "pytest" not in head:
            head = "pytest"
    quoted = " ".join('"%s"' % _norm(f) for f in files)
    return f"{head} -v {quoted}"


def run_layered_gates(ws, task, state, changed_files, global_test_cmd,
                      task_test_cmd, run_fn, graph=None,
                      run_l2=True, is_milestone=False, milestone_test_cmd=None,
                      logger=None):
    """按 L0 -> L1 -> L2 (-> L3) 顺序跑闸门。run_fn(cmd)->(code,out) 由编排器传入（=ws.run）。

    返回 GateResult。任何意外异常降级：只保留 L1 结果作为权威判据。
    """
    def _log(ev, **kw):
        if logger:
            try:
                logger(ev, **kw)
            except Exception:
                pass

    res = GateResult()
    task_id = getattr(task, "id", "?")
    changed_files = [_norm(c) for c in (changed_files or [])]

    # ---- L0 编译预检 ----
    res.ran_levels.append("L0")
    l0 = _compile_changed(ws, changed_files)
    if l0:
        res.ok = False
        res.level = "L0"
        res.exit_code = 1
        res.output = "[L0 编译闸门] 以下文件无法编译：\n" + l0
        _log("gate_failed", task=task_id, level="L0")
        return res

    # ---- L0.5 依赖接口调用静态预检（消费者侧接口误用，v17 新增） ----
    # v16 已注入依赖冻结签名并生成"生产者侧"结构契约测试，但 variant_2 数据显示头号失败
    # 是"消费者侧"误用依赖接口（如 make(type=...)、bus.pop_global()）——L0 compile 只查语法、
    # 结构契约测试只查生产者自身签名、都抓不到；只有 pytest 真跑到才炸，往往还要烧一整轮 Reviewer。
    # 本层做确定性 AST 静态检查，把这类"运行期才炸"的接口误用提前到写盘即拦，并把正确的冻结签名喂回。
    if os.environ.get("N2A_STATIC_IFACE_CHECK", "1") != "0":
        try:
            import interfaces as _IFACE
            _viols = _IFACE.check_dependency_calls(
                ws, state, changed_files,
                logger=lambda ev, **kw: _log(ev, **kw))
            if _viols:
                res.ran_levels.append("L0.5")
                res.ok = False
                res.level = "L0.5"
                res.exit_code = 1
                res.output = _IFACE.render_dependency_call_violations(_viols)
                _log("gate_failed", task=task_id, level="L0.5", violations=len(_viols))
                return res
        except Exception as e:
            _log("gate_l05_error", task=task_id, error=repr(e)[:200])

    # ---- L0.6 文件自洽性静态预检（v18 新增） ----
    # variant_1 压测头号失败是 coder 在**自己刚写的文件内**自相矛盾：自造 DummyMessage 后用
    # 错参数构造（TypeError ... missing 2 required positional arguments，22 次）、把单例实例当
    # 函数调（'_MessageFactory' object is not callable，15 次）。L0 只查语法、L0.5 只查
    # "消费者 vs 冻结依赖"且显式跳过本地定义 -> 完全盲区。本层把它们提前到写盘即拦。
    if os.environ.get("N2A_SELF_CONSISTENCY_CHECK", "1") != "0":
        try:
            import static_selfcheck as _SSC
            _sviols = _SSC.check_file_self_consistency(
                ws, state, changed_files,
                logger=lambda ev, **kw: _log(ev, **kw))
            if _sviols:
                res.ran_levels.append("L0.6")
                res.ok = False
                res.level = "L0.6"
                res.exit_code = 1
                res.output = _SSC.render_self_consistency_violations(_sviols)
                _log("gate_failed", task=task_id, level="L0.6", violations=len(_sviols))
                return res
        except Exception as e:
            _log("gate_l06_error", task=task_id, error=repr(e)[:200])

    # ---- L1 任务测试（权威） ----
    res.ran_levels.append("L1")
    code, out = run_fn(task_test_cmd)
    statuses = _parse_statuses(out)
    _record_history(state, task_id, "L1", code, statuses)
    res.failed_nodeids = [n for n, s in statuses.items() if s in ("failed", "error")]
    res.l1_output = out
    if code != 0:
        res.ok = False
        res.level = "L1"
        res.exit_code = code
        res.output = out
        _log("gate_failed", task=task_id, level="L1", exit=code)
        return res

    # ---- L2 影响测试 ----
    if run_l2 and graph is not None:
        try:
            prev_pass = previously_passing_from_history(state)
            prev_failed_files = previously_failed_files_from_history(state)
            impacted = IG.impacted_tests(
                changed_files, graph,
                prev_failed=prev_failed_files,
                contract_ids=list(getattr(task, "contract_ids", []) or []),
            )
            # 去掉任务自己的测试（L1 已跑），只保留存在的文件
            own = {_norm(f) for f in getattr(task, "files", []) or []}
            impacted = [f for f in impacted
                        if f not in own and os.path.exists(os.path.join(getattr(ws, "root", "."), f))]
            res.impacted_files = impacted
            if impacted:
                res.ran_levels.append("L2")
                cmd = _pytest_files_cmd(global_test_cmd, impacted)
                code2, out2 = run_fn(cmd)
                st2 = _parse_statuses(out2)
                _record_history(state, task_id, "L2", code2, st2)
                failed2 = [n for n, s in st2.items() if s in ("failed", "error")]
                res.passed_nodeids = [n for n, s in st2.items() if s == "passed"]
                # 回归：之前绿、现在红
                regressed = [n for n in failed2 if n in prev_pass]
                # 契约测试失败
                contract_fail = [n for n in failed2 if IG.is_contract_test_path(n.split('::', 1)[0])]
                res.regressed_nodeids = regressed
                res.contract_failures = contract_fail
                if regressed or contract_fail:
                    res.ok = False
                    res.level = "L2"
                    res.exit_code = code2 or 1
                    reason = []
                    if regressed:
                        reason.append("回归（之前通过、现在失败）：\n  " + "\n  ".join(regressed[:12]))
                    if contract_fail:
                        reason.append("契约测试失败：\n  " + "\n  ".join(contract_fail[:12]))
                    res.output = ("[L2 影响测试门] 本任务测试已绿，但影响面出现回归/契约破坏（这正是 mock 掩盖的跨模块不一致）：\n"
                                  + "\n\n".join(reason)
                                  + "\n\n[影响测试原始输出尾]\n" + (out2 or "")[-2500:])
                    _log("gate_failed", task=task_id, level="L2",
                         regressed=regressed[:6], contract=contract_fail[:6])
                    return res
                else:
                    # 新出现、从未绿过的下游失败：只记录，不阻断
                    never_passed_fail = [n for n in failed2 if n not in prev_pass]
                    if never_passed_fail:
                        _log("gate_l2_nonblocking_fail", task=task_id,
                             tests=never_passed_fail[:8])
                        res.note = "L2 有下游未绿测试失败（不阻断，可能尚未实现）：" + ",".join(never_passed_fail[:8])
        except Exception as e:
            _log("gate_l2_error", task=task_id, error=repr(e)[:200])

    # ---- L3 里程碑/全量回归 ----
    if is_milestone:
        res.ran_levels.append("L3")
        l3_cmd = milestone_test_cmd or global_test_cmd or "pytest -q"
        code3, out3 = run_fn(l3_cmd)
        st3 = _parse_statuses(out3)
        _record_history(state, task_id, "L3", code3, st3)
        if code3 != 0:
            res.ok = False
            res.level = "L3"
            res.exit_code = code3
            res.output = "[L3 里程碑全量回归门] 全量测试未通过：\n" + (out3 or "")[-3500:]
            _log("gate_failed", task=task_id, level="L3", exit=code3)
            return res

    _log("gate_passed", task=task_id, levels=res.ran_levels,
         impacted=len(res.impacted_files))
    return res
