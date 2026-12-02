"""
P3 影响图（ImpactGraph）。

目的（对应指南 §12）：用机械手段（AST import / def-class / 测试 import / grep 调用点）
建立 文件↔符号↔测试↔契约 的影响关系，回答三个问题：
  1) 当前变更需要跑哪些测试？（impacted_tests）
  2) 谁调用了被改的符号？（symbol_callers）
  3) 哪些测试直接或一跳依赖被改的模块？

设计约束（与本项目一致）：
- 无 function call、纯静态分析；AST 为主，正则/ripgrep 兜底。
- 完全确定：同一 workspace 快照产出同一张图。
- 鲁棒：任何解析失败都降级，绝不抛异常中断主流程。
- 有界：文件数、每文件字节数、返回测试数都有上限。
"""
from __future__ import annotations

import ast
import os
import re

_SKIP_DIRS = {".git", "__pycache__", ".debug", "node_modules",
              ".pytest_cache", ".venv", "venv", ".mypy_cache"}
_MAX_FILES = 600
_MAX_BYTES = 200_000


def _norm(p: str) -> str:
    return (p or "").replace("\\", "/").lstrip("./")


def is_test_path(p: str) -> bool:
    p = _norm(p)
    base = p.rsplit("/", 1)[-1]
    return p.endswith(".py") and (base.startswith("test_") or base.endswith("_test.py")
                                  or "/tests/" in "/" + p or "/test/" in "/" + p)


def is_contract_test_path(p: str) -> bool:
    return is_test_path(p) and "contract" in _norm(p).lower()


def module_name_from_path(rel: str) -> str:
    """microworld/state.py -> microworld.state; pkg/__init__.py -> pkg"""
    rel = _norm(rel)
    if rel.endswith(".py"):
        rel = rel[:-3]
    if rel.endswith("/__init__"):
        rel = rel[: -len("/__init__")]
    return rel.replace("/", ".")


def iter_py_files(root: str, limit: int = _MAX_FILES):
    n = 0
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for f in files:
            if f.endswith(".py"):
                full = os.path.join(dirpath, f)
                yield _norm(os.path.relpath(full, root))
                n += 1
                if n >= limit:
                    return


def _read(ws, rel: str) -> str:
    try:
        src = ws.read_file(rel, max_bytes=_MAX_BYTES)
    except Exception:
        return ""
    if isinstance(src, str) and src.startswith("[not found]"):
        return ""
    return src or ""


def _imported_modules(src: str) -> list:
    """AST 抽 import 的点分模块名（含相对 import 的层级信息用 '.'*level 前缀）。"""
    mods: list = []
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError):
        # 正则兜底
        for m in re.finditer(r'(?m)^\s*(?:from\s+([\w.]+)\s+import|import\s+([\w.]+))', src):
            mods.append(m.group(1) or m.group(2))
        return [m for m in mods if m]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                mods.append(a.name)
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level and node.level > 0:
                mods.append(("." * node.level) + base)
            elif base:
                mods.append(base)
            # 也把 from pkg import submod 里的 submod 视为潜在模块引用
            for a in node.names:
                if base and a.name and a.name != "*":
                    mods.append(base + "." + a.name)
    return [m for m in mods if m]


def _defined_symbols(src: str) -> list:
    """顶层 def/class + 类内公开方法（Class.method）。"""
    out: list = []
    try:
        tree = ast.parse(src)
    except (SyntaxError, ValueError):
        for m in re.finditer(r'(?m)^(?:class|def)\s+([A-Za-z_]\w*)', src):
            out.append(m.group(1))
        return out
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out.append(node.name)
        elif isinstance(node, ast.ClassDef):
            out.append(node.name)
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    out.append(node.name + "." + sub.name)
    return out


def build_impact_graph(ws, contracts=None, frozen_interfaces=None) -> dict:
    """扫描 workspace，产出可序列化影响图 dict。绝不抛异常。

    结构：
      files: { rel: {is_test, module, imports:[mod...], symbols:[...], dep_files:[rel...]} }
      module_to_path: { module_name: rel }
      symbol_defs: { symbol: [rel...] }        # 顶层名与 Class.method 都登记
      reverse_deps: { rel: [rel...] }          # 谁直接 import 了 rel
      transitive_reverse_deps: { rel: [rel...] }
      symbol_files: { symbol: [rel...] }
      contract_symbols: { contract_id: [symbol...] }
      contract_files: { contract_id: [rel...] }
      contract_tests: { contract_id: [test_rel...] }
      file_contracts: { rel: [contract_id...] }
    """
    root = getattr(ws, "root", ".")
    files: dict = {}
    module_to_path: dict = {}
    symbol_defs: dict = {}

    rels = list(iter_py_files(root))
    for rel in rels:
        module_to_path[module_name_from_path(rel)] = rel

    for rel in rels:
        src = _read(ws, rel)
        imports = _imported_modules(src)
        symbols = _defined_symbols(src)
        files[rel] = {
            "is_test": is_test_path(rel),
            "module": module_name_from_path(rel),
            "imports": imports,
            "symbols": symbols,
            "dep_files": [],  # 稍后据 imports 解析为仓内文件
        }
        for s in symbols:
            symbol_defs.setdefault(s, [])
            if rel not in symbol_defs[s]:
                symbol_defs[s].append(rel)

    # 把 import 解析为仓内文件（一阶依赖边）
    known_modules = set(module_to_path.keys())
    for rel, info in files.items():
        dep_files = []
        for mod in info["imports"]:
            target = _resolve_module_to_path(mod, rel, module_to_path, known_modules)
            if target and target != rel and target not in dep_files:
                dep_files.append(target)
        info["dep_files"] = dep_files

    reverse_deps = _reverse_deps(files)
    transitive_reverse_deps = {
        rel: _transitive_callers(rel, reverse_deps, limit=80) for rel in files.keys()
    }

    contract_symbols = {}
    contract_files = {}
    contract_tests = {}
    file_contracts = {}
    symbol_files = dict(symbol_defs)
    for cid, clause in _iter_contract_clauses(contracts):
        syms = list(clause.get("symbols") or [])
        contract_symbols[cid] = syms
        cfiles = []
        module = _norm(str(clause.get("module", "") or ""))
        if module.endswith(".py"):
            cfiles.append(module)
        for sym in syms:
            for rel in _symbol_candidate_files(sym, symbol_defs):
                cfiles.append(rel)
        cfiles = _uniq([f for f in cfiles if f])
        contract_files[cid] = cfiles
        for rel in cfiles:
            file_contracts.setdefault(rel, [])
            if cid not in file_contracts[rel]:
                file_contracts[rel].append(cid)
        tpaths = []
        for raw_path in (clause.get("test_paths") or ([clause.get("test_path")] if clause.get("test_path") else [])):
            tpath = _norm(str(raw_path or ""))
            if tpath and tpath not in tpaths:
                tpaths.append(tpath)
        if tpaths:
            contract_tests[cid] = tpaths

    # Contract tests generated by interface governance usually do not carry a
    # clause id.  Keep them under a synthetic bucket so L2 can still select them
    # deterministically when any contract-relevant file changes.
    auto_contract_tests = [rel for rel, info in files.items()
                           if info.get("is_test") and is_contract_test_path(rel)]
    if auto_contract_tests:
        contract_tests.setdefault("__all_contract_tests__", auto_contract_tests)

    return {
        "files": files,
        "module_to_path": module_to_path,
        "symbol_defs": symbol_defs,
        "symbol_files": symbol_files,
        "reverse_deps": reverse_deps,
        "transitive_reverse_deps": transitive_reverse_deps,
        "contract_symbols": contract_symbols,
        "contract_files": contract_files,
        "contract_tests": contract_tests,
        "file_contracts": file_contracts,
    }


def _reverse_deps(files: dict) -> dict:
    rev = {rel: [] for rel in files.keys()}
    for rel, info in (files or {}).items():
        for dep in info.get("dep_files", []) or []:
            rev.setdefault(dep, [])
            if rel not in rev[dep]:
                rev[dep].append(rel)
    return {k: sorted(v) for k, v in rev.items() if v}


def _transitive_callers(rel: str, reverse_deps: dict, limit: int = 80) -> list:
    rel = _norm(rel)
    out, seen, q = [], {rel}, list(reverse_deps.get(rel, []) or [])
    while q and len(out) < limit:
        cur = _norm(q.pop(0))
        if not cur or cur in seen:
            continue
        seen.add(cur)
        out.append(cur)
        for nxt in reverse_deps.get(cur, []) or []:
            if nxt not in seen:
                q.append(nxt)
    return out


def _symbol_candidate_files(symbol: str, symbol_defs: dict) -> list:
    """Resolve a contract symbol to defining files.

    Contracts may use short symbols (``parse``), class-method symbols
    (``Parser.parse``), or fully qualified names (``pkg.mod.Parser.parse``).
    The AST index stores short/top-level and Class.method names, so resolve in a
    deterministic widening order without guessing arbitrary substrings.
    """
    sym = str(symbol or "").strip()
    if not sym:
        return []
    cands = [sym]
    parts = sym.split(".")
    if len(parts) >= 2:
        cands.append(".".join(parts[-2:]))
    if parts:
        cands.append(parts[-1])
    out = []
    for c in cands:
        for rel in symbol_defs.get(c, []) or []:
            if rel not in out:
                out.append(rel)
    return out


def _resolve_module_to_path(mod: str, importer_rel: str, module_to_path: dict,
                            known: set):
    """把一个 import 的点分模块名解析成仓内 rel 路径（尽力而为）。"""
    if not mod:
        return None
    # 相对 import：前导点表示相对 importer 所在包的层级
    if mod.startswith("."):
        level = len(mod) - len(mod.lstrip("."))
        rest = mod.lstrip(".")
        pkg = importer_rel.rsplit("/", 1)[0] if "/" in importer_rel else ""
        parts = pkg.split("/") if pkg else []
        # level=1 指当前包；level>1 逐级上溯
        up = level - 1
        if up > 0:
            parts = parts[:-up] if up <= len(parts) else []
        base = ".".join([p for p in parts if p])
        cand = (base + "." + rest).strip(".") if rest else base
        return _match_module(cand, module_to_path)
    # 绝对 import：尝试完整名，再逐段去尾（from pkg.sub import name 情形）
    cand = mod
    while cand:
        hit = _match_module(cand, module_to_path)
        if hit:
            return hit
        if "." not in cand:
            break
        cand = cand.rsplit(".", 1)[0]
    return None


def _match_module(name: str, module_to_path: dict):
    if not name:
        return None
    if name in module_to_path:
        return module_to_path[name]
    return None


def _iter_contract_clauses(contracts):
    """Yield (id, clause) from canonical or legacy contract shapes."""
    if not contracts:
        return
    clauses = None
    if isinstance(contracts, dict):
        clauses = contracts.get("clauses") if "clauses" in contracts else None
        if clauses is None and all(isinstance(v, dict) for v in contracts.values()):
            clauses = list(contracts.values())
    elif isinstance(contracts, list):
        clauses = contracts
    for c in clauses or []:
        if not isinstance(c, dict):
            continue
        cid = c.get("id") or ""
        if cid:
            yield str(cid), c


def _iter_contract_symbols(contracts):
    """从 contracts（dict 或 {'clauses':[...]}）里抽 {id: [symbols]}。鲁棒。"""
    for cid, c in _iter_contract_clauses(contracts) or []:
        yield cid, list(c.get("symbols") or [])


def symbol_callers(ws, symbol: str, limit: int = 8) -> list:
    """grep 式调用点：返回 [(rel, lineno, text)]。排除定义行本身。"""
    if not symbol:
        return []
    leaf = symbol.split(".")[-1]
    use_pat = re.compile(r'\b' + re.escape(leaf) + r'\b')
    def_pat = re.compile(r'^\s*(?:def|class)\s+' + re.escape(leaf) + r'\b')
    out = []
    root = getattr(ws, "root", ".")
    for rel in iter_py_files(root):
        src = _read(ws, rel)
        if not src or leaf not in src:
            continue
        for i, ln in enumerate(src.splitlines(), 1):
            if use_pat.search(ln) and not def_pat.search(ln):
                out.append((rel, i, ln.strip()[:160]))
                if len(out) >= limit:
                    return out
    return out


def impacted_tests(changed_files, graph: dict, prev_failed=None,
                   include_contract_tests: bool = True, limit: int = 40,
                   contract_ids=None) -> list:
    """返回受 changed_files 影响、应当运行的测试文件（相对路径）。

    覆盖（指南 §12.4）：
      - 直接或传递 import 了 changed 模块的测试；
      - changed 文件所属契约 -> 符号 -> 文件 -> 测试；
      - task.contract_ids 指向的契约测试；
      - 自动结构契约测试；
      - 上次相关失败测试 prev_failed。
    """
    files = (graph or {}).get("files", {})
    changed = {_norm(c) for c in (changed_files or [])}
    if not files:
        # 图为空：只能回退到 prev_failed + 契约测试（若调用方另行提供）
        return _uniq(list(prev_failed or []))[:limit]

    # 1) 传递调用者：任何直接/间接 import 了 changed 的文件都纳入影响面。
    impacted_modules = set(changed)
    reverse = (graph or {}).get("reverse_deps") or {}
    transitive = (graph or {}).get("transitive_reverse_deps") or {}
    for rel in list(changed):
        impacted_modules.update(transitive.get(rel) or _transitive_callers(rel, reverse, limit=80))

    # 2) 契约 -> 符号/文件 -> 影响面。显式 contract_ids 与 changed 文件所属契约都纳入。
    cids = set(str(x) for x in (contract_ids or []) if x)
    file_contracts = (graph or {}).get("file_contracts") or {}
    for rel in changed:
        cids.update(file_contracts.get(rel, []) or [])
    contract_files = (graph or {}).get("contract_files") or {}
    for cid in cids:
        for rel in contract_files.get(cid, []) or []:
            impacted_modules.add(rel)
            impacted_modules.update(transitive.get(rel) or _transitive_callers(rel, reverse, limit=80))

    # 3) 找出 import 了 changed / 调用者 / 契约相关文件的测试文件
    result = []
    for rel, info in files.items():
        if not info.get("is_test"):
            continue
        deps = set(info.get("dep_files", []))
        if rel in impacted_modules or deps & impacted_modules:
            result.append(rel)

    if include_contract_tests:
        ctests = (graph or {}).get("contract_tests") or {}
        # Explicit task/chosen contract IDs are authoritative.
        for cid in list(cids):
            for rel in ctests.get(cid, []) or []:
                if rel not in result:
                    result.append(rel)
        # Auto-generated contract tests are success-positive only when they directly
        # import or sit inside the current impacted module set.  Running every
        # contract test for every task falsely blocked blackboard work on scheduler
        # failures in stress runs.
        for rel in ctests.get("__all_contract_tests__", []) or []:
            info = files.get(rel, {}) or {}
            deps = set(info.get("dep_files", []) or [])
            if rel in impacted_modules or deps & impacted_modules:
                if rel not in result:
                    result.append(rel)
        # Fallback when no contract map exists: still scope by dependency impact.
        if not ctests:
            for rel, info in files.items():
                deps = set(info.get("dep_files", []) or [])
                if info.get("is_test") and is_contract_test_path(rel) and (rel in impacted_modules or deps & impacted_modules) and rel not in result:
                    result.append(rel)

    for t in (prev_failed or []):
        t = _norm(t)
        if not t or t in result:
            continue
        info = files.get(t, {}) or {}
        deps = set(info.get("dep_files", []) or [])
        # Do not re-run unrelated historical failures as L2 blockers.  They are
        # useful only when still in the changed/impacted neighborhood.
        if t in impacted_modules or deps & impacted_modules:
            result.append(t)

    return _uniq(result)[:limit]


def _uniq(seq) -> list:
    seen, out = set(), []
    for x in seq:
        if x and x not in seen:
            seen.add(x)
            out.append(x)
    return out
