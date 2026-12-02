"""
P1 失败归因：把一次失败的原始证据（主要是 pytest 输出）解析成结构化
FailureEvidence，再用“规则优先”的分类器判成 FailureInfo（kind + 相关符号/路径
+ 需要追加的上下文种类）。分类结果驱动 context_index 做“定向”的上下文追加：
只加与本次失败因果相关的最小上下文，而不是更慷慨地全量灌入。

设计约束（与本项目一致）：
- 无 function call：一切来自文本协议（pytest 输出 / 反馈文本）。
- 规则优先，LLM 只在 unknown 时才需要（本文件不调 LLM，只做确定性规则）。
- 鲁棒：任何解析失败都降级为 unknown/none，绝不抛异常中断主流程。
- 不更慷慨：分类只用于“精准定位”，required_context_kinds 越窄越好。

kind 取值（对应指南 §5/§8）：
  none format syntax collection logic_own interface integration regression contract timeout unknown
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional


@dataclass
class FailureEvidence:
    exit_code: int = 0
    command: str = ""
    raw_output_tail: str = ""
    failed_nodeids: list = field(default_factory=list)
    collection_errors: list = field(default_factory=list)
    error_types: list = field(default_factory=list)      # SyntaxError/ImportError/...
    error_messages: list = field(default_factory=list)   # 关键错误行文本
    traceback_paths: list = field(default_factory=list)
    traceback_symbols: list = field(default_factory=list)
    syntax_error_path: Optional[str] = None
    syntax_error_line: Optional[int] = None
    task_files: list = field(default_factory=list)
    dependency_files: list = field(default_factory=list)
    previously_passing_tests: list = field(default_factory=list)
    first_bad_test: Optional[str] = None
    contract_test_failures: list = field(default_factory=list)
    l2_regressed: list = field(default_factory=list)   # v19 F3
    l2_gate: bool = False                              # v19 F3


@dataclass
class FailureInfo:
    kind: str = "unknown"
    implicated_symbols: list = field(default_factory=list)
    implicated_paths: list = field(default_factory=list)
    required_context_kinds: list = field(default_factory=list)
    tail: str = ""
    confidence: str = "low"
    reason: str = ""
    failed_nodeids: list = field(default_factory=list)
    syntax_line: Optional[int] = None


# ---- 解析正则 ----
_FILE_LINE_RE = re.compile(r'File "([^"]+)", line (\d+)(?:, in (\S+))?')
# pytest 默认短 traceback 帧："path/to/mod.py:12: in func"
_PYTEST_FRAME_RE = re.compile(r'(?m)^\s*([\w./\\-]+\.py):(\d+): in (\S+)')
_FAILED_RE = re.compile(r'(?m)^(?:FAILED|ERROR)\s+([^\s]+::[^\s]+)')
# v19 F3: quality_gates L2 renders failing node ids as bare indented lines under
# "回归（之前通过、现在失败）：" / "契约测试失败：", with no FAILED/ERROR prefix.
_L2_GATE_MARKER = "[L2 影响测试门]"
_L2_REGRESSION_HDR = "回归（之前通过、现在失败）："
_L2_CONTRACT_HDR = "契约测试失败："
_BARE_NODEID_RE = re.compile(r'(?m)^\s+([\w./\\-]+\.py::[^\s]+)\s*$')


def _parse_l2_gate_nodeids(output: str):
    """Split L2 gate text into (regressed, contract_failed) node id lists.

    Returns ([], []) when the text is not an L2 gate report.  Never raises.
    """
    try:
        if not output or _L2_GATE_MARKER not in output:
            return [], []
        regressed, contract = [], []
        bucket = None
        for raw in output.splitlines():
            if _L2_REGRESSION_HDR in raw:
                bucket = regressed
                continue
            if _L2_CONTRACT_HDR in raw:
                bucket = contract
                continue
            if raw.startswith("[") or not raw.strip():
                if raw.startswith("["):
                    bucket = None
                continue
            m = _BARE_NODEID_RE.match(raw)
            if m and bucket is not None:
                bucket.append(m.group(1).replace("\\", "/"))
        return _uniq(regressed), _uniq(contract)
    except Exception:
        return [], []
_COLLECT_ERR_RE = re.compile(r'(?m)^(?:ERROR|_+)\s+.*(?:collecting|ERROR collecting)\s+(\S+)')
_ERROR_TYPE_RE = re.compile(
    r'(?m)^\s*(?:E\s+)?'
    r'([A-Za-z_][A-Za-z0-9_]*(?:Error|Exception|Warning)|SyntaxError|IndentationError|'
    r'ModuleNotFoundError|ImportError|AttributeError|TypeError|NameError|'
    r'AssertionError|ValueError|KeyError|IndexError)\b\s*:?'
)
_KNOWN_ERRORS = {
    "SyntaxError", "IndentationError", "TabError",
    "ImportError", "ModuleNotFoundError",
    "AttributeError", "TypeError", "NameError",
    "AssertionError", "ValueError", "KeyError", "IndexError",
}

_SITE_MARKERS = ("site-packages", "/_pytest/", "/pluggy/", "lib/python", "\\_pytest\\")


def _is_project_path(p: str) -> bool:
    if not p or not p.endswith(".py"):
        return False
    low = p.replace("\\", "/").lower()
    if any(m.replace("\\", "/") in low for m in _SITE_MARKERS):
        return False
    # pytest 自身入口、conftest 不算项目代码因果点
    base = low.rsplit("/", 1)[-1]
    return base not in {"__main__.py"}


def _uniq(seq) -> list:
    seen, out = set(), []
    for x in seq:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _extract_symbols_from_messages(messages: list) -> list:
    """从错误消息里抽“被牽涉的符号”（接口类失败定位用）。"""
    syms: list = []
    blob = "\n".join(messages)
    patterns = [
        r"cannot import name '([^']+)'",
        r"No module named '([^']+)'",
        r"has no attribute '([^']+)'",
        r"name '([^']+)' is not defined",
        r"missing \d+ required positional arguments?: '([^']+)'",
        r"unexpected keyword argument '([^']+)'",
        r"object is not ([A-Za-z_]+)",
    ]
    for pat in patterns:
        for m in re.finditer(pat, blob):
            syms.append(m.group(1))
    return _uniq(syms)


def build_failure_evidence(exit_code: int, command: str, output: str,
                           task_files: Optional[list] = None,
                           dependency_files: Optional[list] = None,
                           previously_passing_tests: Optional[list] = None) -> FailureEvidence:
    """从一次失败的原始输出（pytest / 反馈文本）提取结构化证据。全程鲁棒，不抛异常。"""
    output = output or ""
    ev = FailureEvidence(
        exit_code=int(exit_code or 0),
        command=command or "",
        raw_output_tail=output[-3500:],
        task_files=list(task_files or []),
        dependency_files=list(dependency_files or []),
        previously_passing_tests=list(previously_passing_tests or []),
    )
    # 失败用例
    ev.failed_nodeids = _uniq(_FAILED_RE.findall(output))
    # v19 F3: recover node ids from an L2 impact-gate report (no FAILED prefix).
    _l2_reg, _l2_con = _parse_l2_gate_nodeids(output)
    if _l2_reg or _l2_con:
        ev.l2_gate = True
        ev.l2_regressed = _l2_reg
        ev.failed_nodeids = _uniq(list(ev.failed_nodeids) + _l2_reg + _l2_con)
    if ev.failed_nodeids:
        ev.first_bad_test = ev.failed_nodeids[0]
    ev.contract_test_failures = [n for n in ev.failed_nodeids
                                 if "contract" in n.replace("\\", "/").lower()]
    if ev.failed_nodeids and not ev.first_bad_test:
        ev.first_bad_test = ev.failed_nodeids[0]
    # 错误类型
    types = [t for t in _ERROR_TYPE_RE.findall(output) if t in _KNOWN_ERRORS]
    ev.error_types = _uniq(types)
    # 关键错误行文本（抽含已知错误类型的行）
    msgs = []
    for ln in output.splitlines():
        s = ln.strip()
        s2 = s[2:].strip() if s.startswith("E ") else s
        if any(s2.startswith(t) for t in _KNOWN_ERRORS):
            msgs.append(s2)
    ev.error_messages = _uniq(msgs)[-12:]
    # traceback 帧
    paths, symbols = [], []
    for m in _FILE_LINE_RE.finditer(output):
        p, _ln, sym = m.group(1), m.group(2), m.group(3)
        if _is_project_path(p):
            paths.append(p.replace("\\", "/"))
            if sym and sym not in ("<module>",):
                symbols.append(sym)
    # pytest 默认短 traceback 格式（path:line: in symbol）
    for m in _PYTEST_FRAME_RE.finditer(output):
        p, sym = m.group(1).replace("\\", "/"), m.group(3)
        if _is_project_path(p):
            paths.append(p)
            if sym and sym not in ("<module>",):
                symbols.append(sym)
    ev.traceback_paths = _uniq(paths)
    ev.traceback_symbols = _uniq(symbols)
    # 接口类符号
    ev.traceback_symbols = _uniq(ev.traceback_symbols + _extract_symbols_from_messages(ev.error_messages))
    # 语法错误位置：取 SyntaxError/IndentationError 前最近的 File/line
    if any(t in ev.error_types for t in ("SyntaxError", "IndentationError", "TabError")) \
            or "invalid syntax" in output.lower():
        idx = max(output.find("SyntaxError"), output.find("IndentationError"),
                  output.lower().find("invalid syntax"))
        best = None
        for m in _FILE_LINE_RE.finditer(output):
            if idx < 0 or m.start() <= idx:
                best = m
        if best:
            ev.syntax_error_path = best.group(1).replace("\\", "/")
            try:
                ev.syntax_error_line = int(best.group(2))
            except (TypeError, ValueError):
                ev.syntax_error_line = None
        else:
            # 无 File "..." 形式时，从 pytest 帧回退
            fm = None
            for m in _PYTEST_FRAME_RE.finditer(output):
                if idx < 0 or m.start() <= idx:
                    fm = m
            if fm and _is_project_path(fm.group(1).replace("\\", "/")):
                ev.syntax_error_path = fm.group(1).replace("\\", "/")
                try:
                    ev.syntax_error_line = int(fm.group(2))
                except (TypeError, ValueError):
                    ev.syntax_error_line = None
    # 收集错误
    low = output.lower()
    if (ev.exit_code == 5 or "no tests ran" in low or "collected 0 items" in low
            or "errors during collection" in low):
        collect = _COLLECT_ERR_RE.findall(output)
        ev.collection_errors = _uniq(collect) or ["no tests ran / collected 0 items"]
    return ev


def classify(ev: FailureEvidence) -> FailureInfo:
    """规则优先的确定性分类。输出可解释（reason），供 transcript/metrics 审计。"""
    tail = ev.raw_output_tail[-1500:]
    et = set(ev.error_types)
    tb_project = _uniq(ev.traceback_paths)

    def info(kind, paths=None, symbols=None, kinds=None, conf="medium", reason=""):
        return FailureInfo(
            kind=kind,
            implicated_paths=_uniq(paths or []),
            implicated_symbols=_uniq(symbols or []),
            required_context_kinds=list(kinds or []),
            tail=tail, confidence=conf, reason=reason,
            failed_nodeids=list(ev.failed_nodeids or []),
            syntax_line=ev.syntax_error_line,
        )

    # 0) 无任何失败信号
    if ev.exit_code == 0 and not ev.failed_nodeids and not et and not ev.collection_errors:
        return info("none", conf="high", reason="exit=0 且无失败信号")

    # 0.4) L0.5 静态依赖接口预检拦截（v17）：确定性的消费者侧接口误用，无 pytest 断言/error
    #      type，旧逻辑会落入 unknown。直接归为 interface，触发 frozen_interface 定向修复上下文。
    if "[L0.5 依赖接口调用静态预检]" in (ev.raw_output_tail or ""):
        return info("interface", paths=list(ev.task_files),
                    symbols=ev.traceback_symbols,
                    kinds=["definition_site", "caller_site", "frozen_interface"],
                    conf="high", reason="L0.5 静态依赖接口预检拦截（消费者侧接口误用）")

    # 0.45) L0.6 自洽性预检拦截（v18）：同一文件内调用/定义不一致。
    if "[L0.6 文件自洽性静态预检]" in (ev.raw_output_tail or ""):
        return info("self_consistency", paths=list(ev.task_files),
                    symbols=ev.traceback_symbols,
                    kinds=["own_impl", "definition_site", "caller_site"],
                    conf="high", reason="L0.6 文件自洽性预检拦截（自造替身/调用与定义不一致）")

    # 0.46) 格式/构造类失败（v18）：压测中 183/280 次失败上下文被归为 unknown，
    #        其中大量实际是“未输出 FILE 块 / 被单文件约束拒写 / manifest 未写完”。
    #        unknown 会连带两个后果：只给一阶影响面签名（无用上下文），且误点燃
    #        replanner 的“连续 2 次 unknown”触发器（每轮 replanner 调用 6~9 次）。
    _fmt_markers = ("[格式纠正]", "[拒绝写入]", "[单文件施工约束]", "missing-file recovery")
    if any(m in (ev.raw_output_tail or "") for m in _fmt_markers) and not ev.failed_nodeids:
        return info("format", paths=list(ev.task_files), kinds=["target_files"],
                    conf="high", reason="输出协议/写盘约束失败（非代码正确性问题）")
    if ("manifest_pending" in (ev.raw_output_tail or "")
            or "完成条件未满足" in (ev.raw_output_tail or "")) and not ev.failed_nodeids:
        return info("construction", paths=list(ev.task_files), kinds=["target_files"],
                    conf="high", reason="构造缺口：目标文件尚未写齐")

    # 0.47) v19 F8：框架自身崩溃（shadow workspace / harness 异常）不是代码问题。
    #        旧逻辑落入 unknown 并把崩溃串当"失败摘要"回灌给 Coder，还会点燃 replanner。
    if "shadow workspace error:" in (ev.raw_output_tail or "") \
            or "[harness]" in (ev.raw_output_tail or ""):
        return info("infra", paths=list(ev.task_files), kinds=[],
                    conf="high", reason="框架/沙箱基础设施异常，非运行时 LLM 的代码错误")

    # 0.5) timeout/hang：run 被超时或资源熔断杀死（exit=124 或 kill 标记）→ 无 pytest 摘要
    _tl = tail.lower()
    if ev.exit_code == 124 or any(m in _tl for m in (
            "timeout after", "timed out", "timeoutexpired",
            "cpu limit", "cpu>=", "rss cap", "memory limit", "killed by signal")):
        return info("timeout", paths=list(ev.task_files),
                    kinds=["hang_site", "loop_guard", "own_impl"],
                    conf="high",
                    reason="run 被超时/资源熔断杀死（exit=124 或 kill 标记），无测试摘要")

    # 1) syntax：语法/缩进错误 → 只给出错文件 + 出错行
    if et & {"SyntaxError", "IndentationError", "TabError"} or "invalid syntax" in tail.lower():
        paths = [ev.syntax_error_path] if ev.syntax_error_path else list(ev.task_files)
        return info("syntax", paths=paths, kinds=["error_file", "error_line"],
                    conf="high", reason="SyntaxError/IndentationError")

    # 2) collection：pytest 没收集到测试 → 给测试文件 + 收集规则
    if ev.collection_errors or (
            ev.exit_code == 2 and not ev.failed_nodeids and not ev.contract_test_failures):
        test_files = [p for p in ev.task_files
                      if _is_test_file(p)] or list(ev.task_files)
        return info("collection", paths=test_files,
                    kinds=["test_file", "pytest_collection_rules"],
                    conf="high", reason="exit=5/2 / collected 0 / errors during collection")

    # 3) contract：契约测试失败
    if ev.contract_test_failures:
        return info("contract", paths=_nodeid_paths(ev.contract_test_failures),
                    symbols=ev.traceback_symbols,
                    kinds=["interfaces", "contract_test", "changed_symbol"],
                    conf="high", reason="contract 测试节点转红")

    # 4) regression：之前通过的测试现在转红
    #    v19 F3: L2 gate already told us exactly which node ids regressed.
    regressed = [t for t in ev.failed_nodeids if t in set(ev.previously_passing_tests)]
    regressed = _uniq(list(ev.l2_regressed) + regressed)
    if regressed:
        return info("regression", paths=_nodeid_paths(regressed) + tb_project,
                    symbols=ev.traceback_symbols,
                    kinds=["diff", "first_bad_changeset", "frozen_interface"],
                    conf="medium", reason="此前通过的测试转红")

    # 5) interface：导入/属性/签名不匹配
    if et & {"ImportError", "ModuleNotFoundError", "AttributeError", "TypeError", "NameError"}:
        return info("interface", paths=tb_project or list(ev.task_files),
                    symbols=ev.traceback_symbols,
                    kinds=["definition_site", "caller_site", "frozen_interface"],
                    conf="high" if ev.traceback_symbols else "medium",
                    reason="ImportError/AttributeError/TypeError/NameError")

    # 6) integration：traceback 穿过多个项目模块
    if len(tb_project) >= 2:
        return info("integration", paths=tb_project, symbols=ev.traceback_symbols,
                    kinds=["traceback_signatures", "dep_bodies"],
                    conf="medium", reason="traceback 穿过多个模块")

    # 7) logic_own：当前任务自己的断言失败
    if "AssertionError" in et or ev.failed_nodeids:
        return info("logic_own", paths=(_nodeid_paths(ev.failed_nodeids) or list(ev.task_files)),
                    symbols=ev.traceback_symbols,
                    kinds=["own_impl", "failed_test", "behavior_contract"],
                    conf="medium", reason="AssertionError / 本任务测试失败")

    # 7.5) reviewer 语义退回：exit==0 测试全过、但 reviewer 基于复现推理打回。
    #      此类失败无 pytest 断言/error type，旧逻辑落入 unknown（一阶影响、无定向记忆），
    #      是 T7/T7a/T6 反复返工的主要盲区。用文本标记识别后归为 logic_own，
    #      以触发定向失败上下文 + 历次失败记忆回灌（见 orchestrator._failure_context）。
    if not ev.failed_nodeids and not et and not ev.collection_errors and ev.exit_code != 2:
        _rt = tail
        _rl = tail.lower()
        _markers = ("复现", "违反", "契约", "未达成", "应当", "应该", "正确行为", "退回")
        _markers_en = ("reproduce", "should ", "expected ", "violat", "contract", "must ")
        if any(m in _rt for m in _markers) or any(m in _rl for m in _markers_en):
            return info("logic_own", paths=list(ev.task_files),
                        symbols=ev.traceback_symbols,
                        kinds=["own_impl", "behavior_contract", "failed_test"],
                        conf="low", reason="reviewer 语义退回（复现式 critique，非 pytest 断言）")

    # 8) unknown：规则无法判定 → 一阶影响 + 允许 limited explore
    return info("unknown", paths=tb_project or list(ev.task_files),
                kinds=["one_hop_impact"], conf="low", reason="规则无法判定")


def _is_test_file(p: str) -> bool:
    norm = (p or "").replace("\\", "/")
    base = norm.rsplit("/", 1)[-1]
    return norm.endswith(".py") and (base.startswith("test_") or "/tests/" in "/" + norm)


def _nodeid_paths(nodeids: list) -> list:
    out = []
    for n in nodeids or []:
        out.append(str(n).split("::", 1)[0].replace("\\", "/"))
    return _uniq(out)


def classify_output(exit_code: int, command: str, output: str,
                    task_files=None, dependency_files=None,
                    previously_passing_tests=None) -> FailureInfo:
    """便捷入口：直接从原始输出得到 FailureInfo。"""
    ev = build_failure_evidence(exit_code, command, output, task_files,
                                dependency_files, previously_passing_tests)
    return classify(ev)
