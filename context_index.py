"""
P1 上下文索引：用机械手段（AST/正则/grep）围绕一次失败的 FailureInfo 生成
“定向”的最小上下文追加。目标是替代旧的关键词切片扩上下文与 attempts 扩上下文：

  syntax      → 只给出错文件的出错行邻域
  interface   → 给被牽涉符号的定义点 + 调用点（签名级）
  logic_own   → 给失败测试函数源码 + 当前实现签名
  integration → 给 traceback 路径上的签名
  regression  → 给冻结接口签名 + 提示（P1 无 changeset，用签名兑底）
  collection  → 给测试文件 + pytest 收集规则提示
  contract    → 给契约测试源码 + 相关接口签名

只增精准、有界内容；绝不比 P0 地板更慷慨。所有解析失败降级为空串，不中断主流程。
本文件不依赖 orchestrator（避免循环导入）：只需一个 duck-typed 的 ws（.root / .read_file）。
"""
from __future__ import annotations

import ast
import os
import re

_DEF_LIMIT = 3200


def extract_signatures(src: str) -> list:
    """抽公开签名（顶层 def/class + 类内公开方法）。AST 为主，失败回退正则。不泄实现体。"""
    src = src or ""
    out: list = []
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError):
        return _regex_signatures(src)
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                out.append("def " + _fn_sig(node))
        elif isinstance(node, ast.ClassDef):
            out.append("class " + node.name)
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)) \
                        and (not sub.name.startswith("_") or sub.name == "__init__"):
                    out.append("    def " + _fn_sig(sub))
    return out


def _fn_sig(node) -> str:
    try:
        args = []
        a = node.args
        posonly = getattr(a, "posonlyargs", [])
        for arg in list(posonly) + list(a.args):
            args.append(_arg_str(arg))
        if a.vararg:
            args.append("*" + a.vararg.arg)
        for arg in a.kwonlyargs:
            args.append(_arg_str(arg))
        if a.kwarg:
            args.append("**" + a.kwarg.arg)
        ret = ""
        if node.returns is not None:
            ret = " -> " + _annot(node.returns)
        return "{}({}){}".format(node.name, ", ".join(args), ret)
    except Exception:
        return node.name + "(...)"


def _arg_str(arg) -> str:
    if getattr(arg, "annotation", None) is not None:
        return "{}: {}".format(arg.arg, _annot(arg.annotation))
    return arg.arg


def _annot(node) -> str:
    try:
        return ast.unparse(node)
    except Exception:
        return getattr(node, "id", "...")


_DEF_RE = re.compile(r'(?m)^(def\s+[A-Za-z_]\w*\s*\([^)]*\)[^:]*):')
_CLASS_RE = re.compile(r'(?m)^(class\s+[A-Za-z_]\w*)')


def _regex_signatures(src: str) -> list:
    out = []
    for m in _CLASS_RE.finditer(src):
        out.append(m.group(1).replace("class ", "class "))
    for m in _DEF_RE.finditer(src):
        name = m.group(1)
        short = name.split("(", 1)[0].replace("def ", "").strip()
        if not short.startswith("_"):
            out.append(m.group(1))
    return out


def extract_symbol_source(src: str, symbol: str, max_lines: int = 45) -> str:
    """抽指定符号（顶层 def/class 或 Class.method）的源码段。"""
    src = src or ""
    target_cls, target_fn = (symbol.split(".", 1) + [None])[:2] if "." in (symbol or "") else (None, symbol)
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError):
        return ""
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            name = node.name
            if target_fn and name == target_fn:
                return _trim_segment(ast.get_source_segment(src, node), max_lines)
            if not target_fn and node.name == symbol:
                return _trim_segment(ast.get_source_segment(src, node), max_lines)
    return ""


def extract_test_function(src: str, nodeid_or_name: str, max_lines: int = 60) -> str:
    """从 nodeid（path::TestClass::test_x 或 path::test_x）抽对应测试函数源码。"""
    if not nodeid_or_name:
        return ""
    name = str(nodeid_or_name).split("::")[-1].split("[", 1)[0]
    return extract_symbol_source(src, name, max_lines=max_lines)


def error_line_window(src: str, line: int, radius: int = 6) -> str:
    """出错行邻域（带行号、箭头标出错行）。"""
    src = src or ""
    if not line or line < 1:
        return "\n".join(src.splitlines()[:radius * 2])
    lines = src.splitlines()
    lo = max(1, line - radius)
    hi = min(len(lines), line + radius)
    out = []
    for i in range(lo, hi + 1):
        mark = ">>" if i == line else "  "
        out.append("{} {:>4}| {}".format(mark, i, lines[i - 1]))
    return "\n".join(out)


def _trim_segment(seg, max_lines: int) -> str:
    if not seg:
        return ""
    lines = seg.splitlines()
    if len(lines) <= max_lines:
        return seg
    return "\n".join(lines[:max_lines]) + "\n    # ...(截断)"


def _iter_py_files(root: str, limit: int = 400):
    skip_dirs = {".git", "__pycache__", ".debug", "node_modules", ".pytest_cache", ".venv", "venv"}
    n = 0
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in skip_dirs]
        for f in files:
            if f.endswith(".py"):
                full = os.path.join(dirpath, f)
                yield os.path.relpath(full, root).replace("\\", "/")
                n += 1
                if n >= limit:
                    return


def find_callers(ws, symbol: str, exclude_paths=None, limit: int = 6) -> list:
    """grep 式搜索调用点：返回 [(path, lineno, 行文本)]。排除定义文件自身。"""
    if not symbol:
        return []
    exclude = set((exclude_paths or []))
    pat = re.compile(r'\b' + re.escape(symbol) + r'\b')
    def_pat = re.compile(r'^\s*(?:def|class)\s+' + re.escape(symbol) + r'\b')
    out = []
    try:
        root = ws.root
    except AttributeError:
        return []
    for rel in _iter_py_files(root):
        if rel in exclude:
            continue
        try:
            src = ws.read_file(rel, max_bytes=20000)
        except Exception:
            continue
        for i, ln in enumerate(src.splitlines(), 1):
            if pat.search(ln) and not def_pat.search(ln):
                out.append((rel, i, ln.strip()[:160]))
                if len(out) >= limit:
                    return out
    return out


def _read(ws, path: str, max_bytes: int = 20000) -> str:
    try:
        return ws.read_file(path, max_bytes=max_bytes)
    except Exception:
        return ""


def _def_files_for_symbol(ws, symbol: str, candidate_paths, limit: int = 3):
    """找定义了 symbol 的文件（先在 candidate_paths，再全仓扫）。"""
    def_pat = re.compile(r'^\s*(?:def|class)\s+' + re.escape(symbol) + r'\b', re.M)
    found = []
    ordered = list(dict.fromkeys(list(candidate_paths or []) +
                                 list(_iter_py_files(getattr(ws, "root", ".")))))
    for rel in ordered:
        src = _read(ws, rel)
        if src and def_pat.search(src):
            found.append(rel)
            if len(found) >= limit:
                break
    return found


def build_failure_context(info, task, dependency_files, ws, limit: int = _DEF_LIMIT) -> str:
    """根据 FailureInfo 生成定向、有界的上下文块。none/format 返回空串。
    task: 需有 .files（list）；task.title 可选。dependency_files: 直接依赖实现文件。"""
    if info is None or info.kind in ("none", "format", "infra"):
        return ""
    task_files = list(getattr(task, "files", []) or [])
    deps = list(dependency_files or [])
    kind = info.kind
    parts: list = []

    def add(header, body):
        body = (body or "").strip()
        if body:
            parts.append(header.rstrip() + "\n" + body)

    if kind == "syntax":
        path = (info.implicated_paths or task_files or [""])[0]
        src = _read(ws, path)
        window = error_line_window(src, _line_of(info), radius=6)
        add("# 出错文件（仅出错行邻域）: {}".format(path), window)

    elif kind == "collection":
        for path in (info.implicated_paths or task_files)[:2]:
            add("# 测试文件（收集失败）: {}".format(path), _read(ws, path, 6000))
        add("# pytest 收集规则提示",
            "文件名 test_*.py；测试函数/类名 test_*/Test*；不得在模块顶层抛异常；"
            "import 路径需可解析。先保证能被收集，再谈断言。")

    elif kind == "interface":
        syms = (info.implicated_symbols or [])[:4]
        seen_def = set()
        for sym in syms:
            for dfile in _def_files_for_symbol(ws, sym, deps + task_files, limit=2):
                key = (dfile, sym)
                if key in seen_def:
                    continue
                seen_def.add(key)
                seg = extract_symbol_source(_read(ws, dfile), sym, max_lines=30)
                if seg:
                    add("# 定义点 {}::{}".format(dfile, sym), seg)
            callers = find_callers(ws, sym, exclude_paths=[], limit=5)
            if callers:
                body = "\n".join("{}:{}: {}".format(p, n, t) for p, n, t in callers)
                add("# 调用点 {}".format(sym), body)
        if not syms:
            add("# 相关依赖签名（接口不匹配）", _sig_block(ws, info.implicated_paths or deps))

    elif kind == "logic_own":
        # 失败测试函数源码
        for path in (info.implicated_paths or task_files):
            src = _read(ws, path)
            seg = extract_test_function(src, getattr(info, "tail", "")) if False else ""
            # nodeid 在 required 外，改从 failed test 名抽；无名时给测试文件头部
            if _is_test_path(path):
                fn = _first_failed_name(info)
                seg = extract_test_function(src, fn) if fn else ""
                add("# 失败测试 {}".format(path), seg or _read(ws, path, 4000))
        # 当前实现签名
        impl_paths = [p for p in task_files if not _is_test_path(p)]
        add("# 当前实现签名（自身）", _sig_block(ws, impl_paths))

    elif kind == "integration":
        add("# traceback 路径上的签名（跨模块）", _sig_block(ws, info.implicated_paths))

    elif kind == "regression":
        # v19 F4: show the regressed test SOURCE, not just signatures.  Stress T6/T9
        # looped on an L2 gate naming tests/contract/test_behavior_scheduler.py::
        # test_scheduler_clock_advancement while the coder only ever received a
        # signature block, so it never learned which behaviour it had broken.
        for path in _nodeid_paths(_failed_nodeids(info))[:2]:
            add("# 已转红的测试源码（必须让它重新变绿，禁止修改该测试）: {}".format(path),
                _read(ws, path, 5000))
        add("# 冻结接口签名（回归：不得改变已有契约）",
            _sig_block(ws, (info.implicated_paths or []) + deps))
        add("# 提示", "之前通过的测试现已转红：只修本次变更引入的回归，不要重写已稳定接口。"
                     "这些测试位于你的目标文件之外，属于只读证据：改实现去满足它们，不要改它们。")

    elif kind == "contract":
        for path in _nodeid_paths(_failed_nodeids(info))[:2]:
            add("# 契约测试 {}（只读证据：改实现去满足它，禁止修改该测试）".format(path),
                _read(ws, path, 5000))
        add("# 相关接口签名", _sig_block(ws, (info.implicated_paths or []) + deps))
        # v19 F4: the contract test lives outside the single-file write target, so the
        # coder must be told explicitly where the fix belongs.
        add("# 提示", "契约测试断言的是跨模块可观察行为。修复必须落在你的目标实现文件里；"
                     "若确信契约本身有误，请提交 interface_change_request，不要静默改测试。")

    else:  # unknown
        add("# 一阶影响面签名（未分类）", _sig_block(ws, (info.implicated_paths or task_files) + deps))

    if not parts:
        return ""
    header = "[失败定向上下文 kind={} confidence={}]".format(kind, getattr(info, "confidence", ""))
    body = "\n\n".join(parts)
    if len(body) > limit:
        body = body[:limit] + "\n# ...(定向上下文已截断，保持有界)"
    return header + "\n" + body


# ---- 辅助 ----
def _sig_block(ws, paths) -> str:
    seen, chunks = set(), []
    for p in (paths or []):
        if not p or p in seen or _is_test_path(p):
            continue
        seen.add(p)
        sigs = extract_signatures(_read(ws, p))
        if sigs:
            chunks.append("--- {} ---\n".format(p) + "\n".join(sigs))
        if len(chunks) >= 6:
            break
    return "\n".join(chunks)


def _is_test_path(p: str) -> bool:
    norm = (p or "").replace("\\", "/")
    base = norm.rsplit("/", 1)[-1]
    return norm.endswith(".py") and (base.startswith("test_") or "/tests/" in "/" + norm)


def _nodeid_paths(nodeids) -> list:
    out = []
    for n in nodeids or []:
        out.append(str(n).split("::", 1)[0].replace("\\", "/"))
    seen, uniq = set(), []
    for x in out:
        if x and x not in seen:
            seen.add(x); uniq.append(x)
    return uniq


def _failed_nodeids(info) -> list:
    return list(getattr(info, "failed_nodeids", []) or [])


def _first_failed_name(info):
    ids = _failed_nodeids(info)
    if ids:
        return str(ids[0]).split("::")[-1]
    return None


def _line_of(info):
    return getattr(info, "syntax_line", None) or 0



# ---------------------------------------------------------------------------
# P1+ Candidate Menu / Deterministic Floor
# ---------------------------------------------------------------------------
# The original functions above build a single failure-context string.  The
# deterministic-control design needs one more layer: a closed candidate menu with
# stable IDs.  Broker / future EXPLORE actions may only refer to these IDs; the
# final prompt is then rendered from selected IDs.  These helpers are deliberately
# duck-typed and import-free so context_index.py remains usable by orchestrator,
# tests, and replay tools without circular imports.

from dataclasses import dataclass, asdict
from typing import Any, Optional


@dataclass
class CandidateItem:
    id: str
    kind: str
    title: str = ""
    path: str = ""
    symbol: str = ""
    tokens_est: int = 0
    summary: str = ""
    payload: str = ""
    floor: bool = False
    required: bool = False
    source: str = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        # Backward compatibility with context_broker.py, which currently expects
        # title/size/body.  Keep payload as the canonical field for new code.
        d["size"] = len(self.payload or "")
        d["body"] = self.payload or ""
        return d


def _tokens_est(text: str) -> int:
    # Cheap deterministic estimate; exact tokenizer is unnecessary for ordering.
    text = text or ""
    return max(1, (len(text) + 3) // 4) if text else 0


def _uniq_keep(seq) -> list:
    seen, out = set(), []
    for x in seq or []:
        if not x:
            continue
        x = str(x).replace("\\", "/")
        if x not in seen:
            seen.add(x)
            out.append(x)
    return out


def _add_item(items: list, seen: set, *, id: str, kind: str, title: str = "",
              payload: str = "", path: str = "", symbol: str = "",
              summary: str = "", floor: bool = False,
              required: bool = False, source: str = "") -> None:
    if not id or id in seen:
        return
    body = (payload or "").strip()
    item = CandidateItem(
        id=id, kind=kind, title=title or id, path=path, symbol=symbol,
        tokens_est=_tokens_est(body), summary=summary or _summarize(body),
        payload=body, floor=bool(floor), required=bool(required),
        source=source,
    )
    items.append(item.to_dict())
    seen.add(id)


def _summarize(text: str, limit: int = 180) -> str:
    text = " ".join((text or "").split())
    return text[:limit] + ("..." if len(text) > limit else "")


def _world_rule_items(state, task) -> list[dict]:
    spec = getattr(state, "world_spec", {}) or {}
    rules = spec.get("rules") or [] if isinstance(spec, dict) else []
    wanted = set(getattr(task, "world_rule_ids", []) or [])
    out = []
    for r in rules:
        if not isinstance(r, dict):
            continue
        rid = str(r.get("id", "")).strip()
        scope = str(r.get("scope", "")).strip().lower()
        if scope != "global" and (not rid or rid not in wanted):
            continue
        title = str(r.get("title", "")).strip()
        text = str(r.get("text", "")).strip()
        payload = f"- [{rid}] {title}：{text}" if title else f"- [{rid}] {text}"
        out.append((rid, title, payload))
    return out


def _contract_items(state, task) -> list[dict]:
    contracts = getattr(state, "contracts", {}) or {}
    wanted = set(getattr(task, "contract_ids", []) or [])
    out = []
    if isinstance(contracts, dict):
        # Structured form: {id: clause} or {clauses:[...]}
        clauses = []
        if isinstance(contracts.get("clauses"), list):
            clauses = [c for c in contracts.get("clauses") if isinstance(c, dict)]
        else:
            clauses = [v for v in contracts.values() if isinstance(v, dict)]
        for c in clauses:
            cid = str(c.get("id", "")).strip()
            if wanted and cid not in wanted:
                continue
            syms = ", ".join(str(x) for x in (c.get("symbols") or []) if x)
            kind = str(c.get("kind", "")).strip()
            module = str(c.get("module", "")).strip()
            text = str(c.get("text", "")).strip()
            lines = [f"- [{cid}]" + (f" ({kind})" if kind else "")]
            if module:
                lines.append(f"  module: {module}")
            if syms:
                lines.append(f"  symbols: {syms}")
            if text:
                lines.append(f"  {text}")
            out.append((cid or f"contract-{len(out)+1}", text[:80], "\n".join(lines), c))
    return out


def _task_by_id(state, tid):
    try:
        return state.get(tid)
    except Exception:
        return None


def _task_dep_files(task, state, include_tests: bool = False) -> list[str]:
    out = []
    for dep_id in getattr(task, "deps", []) or []:
        dep = _task_by_id(state, dep_id)
        if not dep:
            continue
        for p in getattr(dep, "files", []) or []:
            if include_tests or not _is_test_path(p):
                out.append(p)
    return _uniq_keep(out)


def dependency_closure(task, state, ws, graph: Optional[dict] = None,
                       failure: Optional[Any] = None, max_files: int = 24) -> list[str]:
    """Return a bounded, deterministic one-hop dependency/file closure.

    Sources, in priority order:
    - direct dependency task files;
    - structured contract modules for this task's contract_ids;
    - failure traceback / implicated paths;
    - one-hop import dependencies from ImpactGraph when available.
    """
    files = []
    files.extend(_task_dep_files(task, state, include_tests=False))

    wanted_contracts = set(getattr(task, "contract_ids", []) or [])
    contracts = getattr(state, "contracts", {}) or {}
    if isinstance(contracts, dict):
        clauses = contracts.values() if not isinstance(contracts.get("clauses"), list) else contracts.get("clauses")
        for c in clauses or []:
            if not isinstance(c, dict):
                continue
            cid = str(c.get("id", ""))
            if wanted_contracts and cid not in wanted_contracts:
                continue
            mod = str(c.get("module", "") or "").replace("\\", "/")
            if mod.endswith(".py"):
                files.append(mod)

    for p in getattr(failure, "implicated_paths", []) or []:
        if str(p).endswith(".py"):
            files.append(str(p))

    graph = graph or getattr(state, "impact_graph", {}) or {}
    imports = graph.get("imports") or graph.get("file_imports") or {}
    module_to_path = graph.get("module_to_path") or {}
    for own in getattr(task, "files", []) or []:
        for dep_mod in imports.get(own, []) or []:
            p = module_to_path.get(dep_mod)
            if p and not _is_test_path(p):
                files.append(p)

    own = set(_uniq_keep(getattr(task, "files", []) or []))
    return [p for p in _uniq_keep(files) if p not in own][:max_files]


def _file_payload(ws, path: str, max_bytes: int = 16000) -> str:
    body = _read(ws, path, max_bytes=max_bytes)
    if not body or str(body).startswith("[not found]"):
        return ""
    return body


def _signature_payload(ws, path: str) -> str:
    sigs = extract_signatures(_file_payload(ws, path, max_bytes=80000))
    return "\n".join(sigs) if sigs else ""


def _failure_required_kinds(kind: str) -> set[str]:
    return {
        "syntax": {"error_line"},
        "collection": {"own_test", "pytest_rules"},
        "interface": {"dep_signature", "caller_signature", "frozen_interface"},
        "logic_own": {"own_test", "own_signature", "contract_clause"},
        "integration": {"traceback_signature", "dep_signature"},
        "regression": {"diff_summary", "frozen_interface", "traceback_signature"},
        "contract": {"contract_test", "contract_clause", "frozen_interface"},
        "unknown": {"own_signature", "dep_signature"},
    }.get(kind or "", set())


def build_candidate_menu(task, state, ws, failure: Optional[Any] = None,
                         graph: Optional[dict] = None, limit: int = 80) -> list[dict]:
    """Build the closed candidate menu for a task.

    The return value is a list of dictionaries for compatibility with the
    current Context Broker.  Each entry has stable id/kind/summary/payload and
    may be marked floor/required.  Future EXPLORE/request_context actions should
    only be allowed to reference IDs from this list.
    """
    items, seen = [], set()
    kind = getattr(failure, "kind", "") if failure is not None else ""
    required_kinds = _failure_required_kinds(kind)

    # 1) WORLD_SPEC floor
    for rid, title, payload in _world_rule_items(state, task):
        _add_item(items, seen, id=f"world:{rid}", kind="world_rule",
                  title=f"WORLD_SPEC {rid} {title}".strip(), payload=payload,
                  floor=True, source="world_spec")

    # 2) Contract clauses floor
    for cid, title, payload, clause in _contract_items(state, task):
        _add_item(items, seen, id=f"contract:{cid}", kind="contract_clause",
                  title=f"契约 {cid} {title}".strip(), payload=payload,
                  floor=True, required=("contract_clause" in required_kinds),
                  source="contracts")

    # 3) Own files/tests.  Target files are floor because current task content is
    # always part of the deterministic context.  Tests become required for logic
    # and collection failures.
    for path in _uniq_keep(getattr(task, "files", []) or []):
        body = _file_payload(ws, path, max_bytes=22000)
        if not body:
            continue
        if _is_test_path(path):
            req = "own_test" in required_kinds
            _add_item(items, seen, id=f"own_test:{path}", kind="own_test",
                      title=f"本任务测试 {path}", path=path,
                      payload=f"--- {path} (本任务测试) ---\n{body}",
                      floor=True, required=req, source="task.files")
        else:
            sig = _signature_payload(ws, path)
            if sig:
                _add_item(items, seen, id=f"own_sig:{path}", kind="own_signature",
                          title=f"本任务实现签名 {path}", path=path,
                          payload=f"--- {path} (本任务实现签名) ---\n{sig}",
                          floor=True, required=("own_signature" in required_kinds),
                          source="task.files")
            _add_item(items, seen, id=f"own_file:{path}", kind="own_file",
                      title=f"本任务目标文件 {path}", path=path,
                      payload=f"--- {path} (本任务目标文件) ---\n{body}",
                      floor=True, source="task.files")

    # 4) Dependency closure: signatures are floor; bodies are optional broker
    # candidates.  This preserves the deterministic floor without making it too
    # generous.
    dep_files = dependency_closure(task, state, ws, graph=graph, failure=failure)
    for path in dep_files:
        sig = _signature_payload(ws, path)
        if sig:
            req = "dep_signature" in required_kinds or "traceback_signature" in required_kinds
            _add_item(items, seen, id=f"sig:{path}", kind="dep_signature",
                      title=f"依赖公开签名 {path}", path=path,
                      payload=f"--- {path} (依赖公开签名) ---\n{sig}",
                      floor=True, required=req, source="dependency_closure")
        body = _file_payload(ws, path, max_bytes=16000)
        if body:
            _add_item(items, seen, id=f"body:{path}", kind="dep_body",
                      title=f"依赖实现全文 {path}", path=path,
                      payload=f"--- {path} (依赖实现全文) ---\n{body}",
                      floor=False, source="dependency_closure")

    # 5) Failure-specific precise snippets.
    if failure is not None and kind not in ("", "none", "format"):
        for path in getattr(failure, "implicated_paths", []) or []:
            path = str(path).replace("\\", "/")
            if not path.endswith(".py"):
                continue
            src = _file_payload(ws, path, max_bytes=22000)
            if not src:
                continue
            if kind == "syntax":
                line = getattr(failure, "syntax_line", None) or 0
                payload = error_line_window(src, line, radius=6)
                _add_item(items, seen, id=f"error_line:{path}:{line}", kind="error_line",
                          title=f"语法错误邻域 {path}:{line}", path=path,
                          payload=f"--- {path}:{line} (错误邻域) ---\n{payload}",
                          floor=False, required=True, source="failure")
            elif _is_test_path(path):
                fn = _first_failed_name(failure)
                seg = extract_test_function(src, fn) if fn else ""
                _add_item(items, seen, id=f"test:{path}:{fn or 'file'}", kind="failure_test",
                          title=f"失败测试 {path}{'::'+fn if fn else ''}", path=path,
                          payload=f"--- {path} (失败测试) ---\n{seg or src[:6000]}",
                          floor=False, required=(kind in {"logic_own", "contract", "collection"}),
                          source="failure")
            else:
                sig = _signature_payload(ws, path)
                if sig:
                    _add_item(items, seen, id=f"trace_sig:{path}", kind="traceback_signature",
                              title=f"traceback 路径签名 {path}", path=path,
                              payload=f"--- {path} (traceback 路径签名) ---\n{sig}",
                              floor=False, required=("traceback_signature" in required_kinds),
                              source="failure")

        for sym in (getattr(failure, "implicated_symbols", []) or [])[:6]:
            for path, lineno, text in find_callers(ws, str(sym), limit=6):
                _add_item(items, seen, id=f"caller:{sym}:{path}:{lineno}", kind="caller_signature",
                          title=f"调用点 {sym} @ {path}:{lineno}", path=path, symbol=str(sym),
                          payload=f"{path}:{lineno}: {text}",
                          floor=False, required=("caller_signature" in required_kinds),
                          source="failure")

    # 6) Frozen interfaces are floor when available on state.  Keep compact.
    frozen = getattr(state, "frozen_interfaces", {}) or {}
    if isinstance(frozen, dict) and frozen:
        lines = []
        for path, entry in list(frozen.items())[:20]:
            if isinstance(entry, dict):
                sigs = entry.get("signatures") or entry.get("symbols") or entry
            else:
                sigs = entry
            lines.append(f"--- {path} ---\n{sigs}")
        _add_item(items, seen, id="interfaces:frozen", kind="frozen_interface",
                  title="已冻结公开接口", payload="\n\n".join(lines)[:6000],
                  floor=True, required=("frozen_interface" in required_kinds),
                  source="state.frozen_interfaces")

    return items[:limit]


def deterministic_floor(task, state, ws, failure: Optional[Any] = None,
                        graph: Optional[dict] = None, menu: Optional[list] = None) -> list[str]:
    """Return menu IDs that must be present in every coder call."""
    menu = menu if menu is not None else build_candidate_menu(task, state, ws, failure, graph)
    return [m["id"] for m in menu if m.get("floor")]


def required_context_ids(failure, menu: list[dict]) -> list[str]:
    """Return failure-mandated candidate IDs from an already-built menu."""
    if failure is None:
        return []
    return [m["id"] for m in menu or [] if m.get("required")]


def render_pack(menu: list[dict], include_ids, order=None, focus_note: str = "",
                limit: int = 36000) -> str:
    """Render selected candidate IDs into a bounded context pack.

    Unknown IDs are ignored.  order can prioritize a subset without removing any
    included ID.  The pack is intentionally plain text so it can be inserted into
    existing prompts and transcript/replay tooling.
    """
    include = list(dict.fromkeys(include_ids or []))
    prio = list(dict.fromkeys(order or []))
    by_id = {m.get("id"): m for m in menu or []}
    ordered = [i for i in prio if i in include] + [i for i in include if i not in set(prio)]
    parts = []
    if focus_note:
        parts.append("[上下文聚焦]\n" + str(focus_note).strip())
    for cid in ordered:
        m = by_id.get(cid)
        if not m:
            continue
        body = m.get("payload") or m.get("body") or ""
        if not body:
            continue
        title = m.get("title") or cid
        parts.append(f"[候选上下文 {cid} · {m.get('kind','')}] {title}\n{body}")
    out, used = [], 0
    for part in parts:
        if used + len(part) + 2 > limit:
            out.append("...(context pack truncated)")
            break
        out.append(part)
        used += len(part) + 2
    return "\n\n".join(out)
