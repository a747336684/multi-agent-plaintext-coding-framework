"""
P4 接口治理（Interfaces / Contract Tests / Interface Change Request，对应指南 §14、§20 Phase 4）。

职责：
  1) freeze_task_interface：任务 DONE 后，用 AST 抽取其实现文件的公开签名，
     写入 state.frozen_interfaces 与 task.public_symbols，并（重）生成 INTERFACES.md。
  2) generate_structural_contract_tests：依据已冻结签名，机械生成结构契约测试到
     tests/contract/，断言这些已发布符号仍然存在、且参数列表未漂移。
     —— 契约测试由框架生成，不依赖 coder 自己写（coder 写的测试本身也会漂移）。
  3) detect_interface_break：对比当前签名与冻结签名，返回被破坏的符号。
  4) parse_interface_change_request / handle_interface_change_request：
     受控接口变更（RFC）。禁止 coder 静默破坏已发布接口；确需变更时提交申请，
     由编排器校验、更新冻结接口与契约测试、并自动重开受影响的调用方任务。

设计约束（与全项目一致）：
  - 无 function call，纯静态；AST 为主，正则兜底。
  - 完全确定：同一 workspace 快照产出同一份 INTERFACES.md 与契约测试。
  - 鲁棒：任何解析/IO 失败都降级，绝不抛异常中断主流程。
"""
from __future__ import annotations

import ast
import json
import os
import re
import time

import impact_graph as IG

try:
    from project import STATUS_DONE, STATUS_REWORK
except Exception:  # pragma: no cover
    STATUS_DONE, STATUS_REWORK = "done", "rework"

CONTRACT_TEST_DIR = "tests/contract"
INTERFACES_FILE = "INTERFACES.md"

_MAX_BYTES = 200_000


def _norm(p: str) -> str:
    return (p or "").replace("\\", "/").lstrip("./")


def _log(logger, ev, **kw):
    if logger:
        try:
            logger(ev, **kw)
        except Exception:
            pass


def _read(ws, rel: str) -> str:
    try:
        src = ws.read_file(rel, max_bytes=_MAX_BYTES)
    except Exception:
        return ""
    if isinstance(src, str) and src.startswith("[not found]"):
        return ""
    return src or ""


def _write(ws, rel: str, content: str) -> None:
    """直接写盘（绕过 write_file 的顶层定义守卫）：契约测试与 INTERFACES.md 是框架
    机械产物，重生成时会增删 test_ 函数，不能被守卫拦下。"""
    full = os.path.join(getattr(ws, "root", "."), _norm(rel))
    d = os.path.dirname(full)
    if d:
        os.makedirs(d, exist_ok=True)
    with open(full, "w", encoding="utf-8") as f:
        f.write(content)


def _is_public(name: str) -> bool:
    return bool(name) and not name.startswith("_")


def _impl_files(task) -> list:
    """任务的非测试 .py 实现文件（只冻结实现的公开接口）。"""
    files = []
    for p in getattr(task, "files", []) or []:
        rel = _norm(p)
        if not rel.endswith(".py"):
            continue
        if IG.is_test_path(rel):
            continue
        if rel not in files:
            files.append(rel)
    return files


# ---- 签名抽取 ----

def _param_names(func: ast.AST) -> list:
    a = func.args
    names = []
    for arg in list(getattr(a, "posonlyargs", []) or []) + list(a.args):
        names.append(arg.arg)
    if a.vararg:
        names.append("*" + a.vararg.arg)
    for arg in a.kwonlyargs:
        names.append(arg.arg)
    if a.kwarg:
        names.append("**" + a.kwarg.arg)
    return names


def extract_public_signatures(src: str) -> dict:
    """AST 抽取模块的公开签名。

    返回 {symbol: {"kind", "sig"?, "params"?}}：
      - 顶层 def/async def（公开）：function
      - 顶层 class（公开）：class（无 params）
      - 类内公开方法 + __init__：method（带 params，因为构造函数漂移是观察到的主因）
    语法错误时降级为正则（只登记存在性，不含参数）。
    """
    out: dict = {}
    try:
        tree = ast.parse(src or "")
    except (SyntaxError, ValueError):
        for m in re.finditer(r'(?m)^(class|def)\s+([A-Za-z_]\w*)', src or ""):
            kw, nm = m.group(1), m.group(2)
            if _is_public(nm):
                out[nm] = {"kind": "class" if kw == "class" else "function"}
        return out
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not _is_public(node.name):
                continue
            params = _param_names(node)
            out[node.name] = {"kind": "function",
                              "sig": "(" + ", ".join(params) + ")",
                              "params": params}
        elif isinstance(node, ast.ClassDef):
            if not _is_public(node.name):
                continue
            out[node.name] = {"kind": "class"}
            for sub in node.body:
                if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if not (_is_public(sub.name) or sub.name == "__init__"):
                        continue
                    params = _param_names(sub)
                    sym = node.name + "." + sub.name
                    out[sym] = {"kind": "method",
                                "sig": "(" + ", ".join(params) + ")",
                                "params": params}
    return out


# ---- 冻结 + INTERFACES.md + 契约测试生成 ----

def freeze_task_interface(task, state, ws, logger=None) -> dict:
    """任务 DONE 后冻结其公开接口（§14.1）：抽签名 -> 写 frozen_interfaces/public_symbols
    -> 重生成 INTERFACES.md 与结构契约测试。绝不抛异常。"""
    if getattr(state, "frozen_interfaces", None) is None:
        state.frozen_interfaces = {}
    frozen_now = {}
    for rel in _impl_files(task):
        src = _read(ws, rel)
        if not src:
            continue
        syms = extract_public_signatures(src)
        if not syms:
            continue
        state.frozen_interfaces[rel] = {
            "task": getattr(task, "id", ""),
            "frozen_at": time.strftime("%H:%M:%S"),
            "symbols": syms,
        }
        frozen_now[rel] = syms
    pub = sorted({s for syms in frozen_now.values() for s in syms})
    try:
        task.public_symbols = pub
    except Exception:
        pass
    written = []
    try:
        write_interfaces_md(ws, state)
    except Exception as e:
        _log(logger, "interfaces_md_error", error=repr(e)[:200])
    try:
        written = generate_structural_contract_tests(ws, state)
    except Exception as e:
        _log(logger, "contract_tests_error", error=repr(e)[:200])
    return {"frozen_files": list(frozen_now), "public_symbols": pub,
            "contract_tests": written}


def render_interfaces_md(state) -> str:
    fi = getattr(state, "frozen_interfaces", {}) or {}
    lines = ["# INTERFACES（已发布的冻结公开接口）", "",
             "> 由 interfaces.py 自动生成；未经 interface_change_request 不得破坏。", ""]
    for rel in sorted(fi.keys()):
        entry = fi[rel] or {}
        syms = entry.get("symbols", {}) or {}
        if not syms:
            continue
        lines.append(f"## {rel}")
        task_id = entry.get("task", "")
        if task_id:
            lines.append(f"- 冻结来源任务：{task_id}")
        for sym in sorted(syms.keys()):
            spec = syms[sym] or {}
            kind = spec.get("kind")
            if kind == "class":
                lines.append(f"- class {sym}")
            else:
                lines.append(f"- def {sym}{spec.get('sig', '()')}")
        lines.append("")
    return "\n".join(lines)


def write_interfaces_md(ws, state) -> None:
    _write(ws, INTERFACES_FILE, render_interfaces_md(state))


def frozen_signatures_for_files(state, files) -> str:
    """渲染给定文件集合的冻结签名（供 coder 注入：依赖的已发布接口）。
    files 为空时渲染全部冻结接口。"""
    fi = getattr(state, "frozen_interfaces", {}) or {}
    want = {_norm(f) for f in (files or [])}
    blocks = []
    for rel in sorted(fi.keys()):
        if want and rel not in want:
            continue
        syms = (fi[rel] or {}).get("symbols", {}) or {}
        if not syms:
            continue
        lines = [f"--- {rel} ---"]
        for sym in sorted(syms.keys()):
            spec = syms[sym] or {}
            if spec.get("kind") == "class":
                lines.append(f"class {sym}")
            else:
                lines.append(f"def {sym}{spec.get('sig', '()')}")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)


def _safe_mod_token(modname: str) -> str:
    return re.sub(r"[^0-9A-Za-z]+", "_", modname or "").strip("_") or "root"


def _contract_test_source(rel: str, entry: dict) -> str:
    modname = IG.module_name_from_path(rel)
    syms = entry.get("symbols", {}) or {}
    present = sorted(syms.keys())
    sigs = {s: (syms[s].get("params") or []) for s in present
            if syms[s].get("kind") in ("function", "method")}
    token = _safe_mod_token(modname)
    template = '''"""AUTO-GENERATED 结构契约测试 — 请勿手改。
由 interfaces.py 依据已冻结的公开签名机械生成（P4 §14.3）。
若下游改动破坏了这些已发布接口，此测试会点名失败；
确需变更接口时请提交 interface_change_request 走受控流程。
冻结来源任务：%(task)s    模块：%(rel)s
"""
import importlib
import inspect
import os
import sys

import pytest

# 确保可从工作区根导入被测模块（不依赖 pytest 的 rootdir 推断）。
_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

MODULE = %(module)r
PRESENT = %(present)s
SIGS = %(sigs)s


def _load():
    try:
        return importlib.import_module(MODULE)
    except Exception as e:  # 导入即破坏也算契约失败
        pytest.fail("契约模块 %%s 无法导入（已发布接口可能被破坏）：%%r" %% (MODULE, e))


def _resolve(mod, dotted):
    obj = mod
    for part in dotted.split("."):
        obj = getattr(obj, part, None)
        if obj is None:
            return None
    return obj


def test_contract_%(token)s_symbols_present():
    mod = _load()
    missing = [s for s in PRESENT if _resolve(mod, s) is None]
    assert not missing, (
        "已冻结的公开符号缺失（接口漂移，确需变更请提交 interface_change_request）："
        + ", ".join(missing))


def test_contract_%(token)s_signatures():
    mod = _load()
    problems = []
    for sym, params in SIGS.items():
        obj = _resolve(mod, sym)
        if obj is None:
            problems.append(sym + " 缺失")
            continue
        try:
            got = list(inspect.signature(obj).parameters.keys())
        except (TypeError, ValueError):
            continue
        if got != params:
            problems.append("%%s 冻结参数=%%r 现状=%%r" %% (sym, params, got))
    assert not problems, (
        "已发布接口签名漂移（确需变更请提交 interface_change_request）：\\n"
        + "\\n".join(problems))
'''
    return template % {
        "task": entry.get("task", "?"),
        "rel": rel,
        "module": modname,
        "present": json.dumps(present, ensure_ascii=False),
        "sigs": json.dumps(sigs, ensure_ascii=False),
        "token": token,
    }


def generate_structural_contract_tests(ws, state) -> list:
    """依据 state.frozen_interfaces 重生成全部结构契约测试（幂等）。返回写入的文件列表。"""
    fi = getattr(state, "frozen_interfaces", {}) or {}
    written = []
    keep = set()
    for rel in sorted(fi.keys()):
        entry = fi[rel] or {}
        syms = entry.get("symbols", {}) or {}
        if not syms:
            continue
        token = _safe_mod_token(IG.module_name_from_path(rel))
        out_rel = f"{CONTRACT_TEST_DIR}/test_contract_{token}.py"
        _write(ws, out_rel, _contract_test_source(rel, entry))
        written.append(out_rel)
        keep.add(os.path.basename(out_rel))
    # 清理不再冻结的陈旧契约测试，避免误拦已变更的接口
    cdir = os.path.join(getattr(ws, "root", "."), CONTRACT_TEST_DIR)
    try:
        if os.path.isdir(cdir):
            for fn in os.listdir(cdir):
                if fn.startswith("test_contract_") and fn.endswith(".py") and fn not in keep:
                    try:
                        os.remove(os.path.join(cdir, fn))
                    except OSError:
                        pass
    except OSError:
        pass
    return written


def detect_interface_break(ws, state, changed_files=None) -> list:
    """对比当前签名与冻结签名，返回被破坏项列表。仅供诊断/日志。"""
    fi = getattr(state, "frozen_interfaces", {}) or {}
    want = {_norm(f) for f in changed_files} if changed_files else None
    breaks = []
    for rel, entry in fi.items():
        if want is not None and rel not in want:
            continue
        frozen = (entry or {}).get("symbols", {}) or {}
        if not frozen:
            continue
        cur = extract_public_signatures(_read(ws, rel))
        for sym, spec in frozen.items():
            cspec = cur.get(sym)
            if cspec is None:
                breaks.append({"path": rel, "symbol": sym, "reason": "missing",
                               "frozen": spec.get("sig", ""), "current": None})
                continue
            if spec.get("kind") in ("function", "method"):
                if (cspec.get("params") or []) != (spec.get("params") or []):
                    breaks.append({"path": rel, "symbol": sym, "reason": "signature",
                                   "frozen": spec.get("sig", ""),
                                   "current": cspec.get("sig", "")})
    return breaks


# ---- 受控接口变更申请（interface_change_request，§14.4） ----

def _iter_json_objects(text: str):
    """扫描出文本中的顶层 {...} 子串（处理字符串内的花括号/转义）。"""
    depth = 0
    start = -1
    in_str = False
    esc = False
    quote = ""
    for i, ch in enumerate(text or ""):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == quote:
                in_str = False
            continue
        if ch == '"' or ch == "'":
            in_str = True
            quote = ch
            continue
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}":
            if depth > 0:
                depth -= 1
                if depth == 0 and start >= 0:
                    yield text[start:i + 1]
                    start = -1


def parse_interface_change_request(reply: str):
    """从 Coder 回复中提取 interface_change_request 对象（无则返回 None）。"""
    if not reply or "interface_change_request" not in reply:
        return None
    for chunk in _iter_json_objects(reply):
        if "interface_change_request" not in chunk:
            continue
        try:
            obj = json.loads(chunk)
        except Exception:
            continue
        if isinstance(obj, dict) and obj.get("type") == "interface_change_request":
            return obj
    return None


def _params_from_signature_str(sig: str) -> list:
    if not sig:
        return []
    m = re.search(r"\((.*)\)", sig, re.S)
    inner = m.group(1) if m else sig
    if not inner.strip():
        return []
    parts = []
    depth = 0
    cur = ""
    for ch in inner:
        if ch in "([{":
            depth += 1
            cur += ch
        elif ch in ")]}":
            depth -= 1
            cur += ch
        elif ch == "," and depth == 0:
            parts.append(cur)
            cur = ""
        else:
            cur += ch
    if cur.strip():
        parts.append(cur)
    names = []
    for p in parts:
        p = p.strip()
        if not p:
            continue
        p = p.split("=", 1)[0].strip()
        p = p.split(":", 1)[0].strip()
        if p:
            names.append(p)
    return names


def _find_frozen_path_for_symbol(state, symbol):
    fi = getattr(state, "frozen_interfaces", {}) or {}
    for rel, entry in fi.items():
        if symbol in ((entry or {}).get("symbols", {}) or {}):
            return rel
    return None


def handle_interface_change_request(icr, task, state, ws, logger=None) -> dict:
    """受理接口变更申请（§14.4）：校验 -> 更新冻结签名 -> 重生成契约测试
    -> 自动重开受影响的下游调用方任务。绝不抛异常。"""
    if getattr(state, "frozen_interfaces", None) is None:
        state.frozen_interfaces = {}
    symbol = (icr.get("symbol") or "").strip()
    new_sig = (icr.get("new_signature") or icr.get("new_sig") or "").strip()
    reason = (icr.get("reason") or "").strip()
    affected = [_norm(c) for c in (icr.get("affected_callers") or [])]
    result = {"ok": True, "symbol": symbol, "reopened": [], "observation": "",
              "owner_task": "", "producer_reopened": False}
    if not symbol:
        result["ok"] = False
        result["observation"] = "接口变更申请缺少 symbol，未受理；请直接实现当前任务。"
        return result
    rel = _find_frozen_path_for_symbol(state, symbol)
    owner_id = ""
    if rel:
        try:
            owner_id = (state.frozen_interfaces.get(rel, {}) or {}).get("task", "") or ""
        except Exception:
            owner_id = ""
    result["owner_task"] = owner_id
    if rel and new_sig:
        entry = state.frozen_interfaces.get(rel, {}) or {}
        syms = entry.get("symbols", {}) or {}
        spec = syms.get(symbol, {}) or {}
        spec["sig"] = new_sig if new_sig.startswith("(") else "(" + new_sig + ")"
        spec["params"] = _params_from_signature_str(new_sig)
        if not spec.get("kind"):
            spec["kind"] = "method" if "." in symbol else "function"
        syms[symbol] = spec
        entry["symbols"] = syms
        entry["changed_by"] = getattr(task, "id", "")
        entry["pending_owner_task"] = owner_id
        state.frozen_interfaces[rel] = entry
    # 自动补齐调用方
    if not affected:
        try:
            callers = IG.symbol_callers(ws, symbol, limit=20)
            affected = sorted({_norm(c[0]) for c in callers})
        except Exception:
            affected = []
    requester_id = getattr(task, "id", "")
    producer_id = owner_id or requester_id
    reopened = []
    producer_reopened = False
    note = (f"[接口变更 {symbol} -> {new_sig or '(见申请)'}] "
            f"上游已发布接口变更，请据此更新实现/调用点。原因：{reason}")
    for t in getattr(state, "tasks", []) or []:
        tfiles = {_norm(f) for f in (t.files or [])}
        is_owner = bool(producer_id and t.id == producer_id and t.id != requester_id)
        hit = bool(tfiles & set(affected)) or (producer_id and producer_id in (t.deps or []))
        if (is_owner or hit) and t.status == STATUS_DONE:
            t.status = STATUS_REWORK
            if requester_id and requester_id not in (t.reopened_by or []):
                t.reopened_by = list(t.reopened_by or []) + [requester_id]
            t.feedback = (t.feedback + "\n" + note) if t.feedback else note
            reopened.append(t.id)
            if is_owner:
                producer_reopened = True
    try:
        write_interfaces_md(ws, state)
        generate_structural_contract_tests(ws, state)
    except Exception as e:
        _log(logger, "contract_regen_error", error=repr(e)[:200])
    result["reopened"] = reopened
    result["producer_reopened"] = bool(producer_reopened)
    parts = []
    if rel:
        parts.append(f"已更新 {rel} 中 {symbol} 的冻结签名为 {new_sig or '(未提供，仅登记)'}")
    else:
        parts.append(f"{symbol} 尚未冻结，已登记该变更意图")
    if reopened:
        parts.append(f"已重开受影响任务：{', '.join(reopened)}")
    parts.append("契约测试已按新接口重生成")
    result["observation"] = "；".join(parts) + "。"
    _log(logger, "interface_change_applied", symbol=symbol, path=rel or "",
         reopened=reopened, affected=affected[:12])
    return result


# ---- 依赖调用静态预检（消费者侧接口误用，L0.5，v17 新增） ----
#
# 背景（stress_results_variant_2 数据驱动）：v16 已把"依赖冻结签名"以文本形式注入
# coder（_frozen_interfaces_context / dep_signatures），并生成"生产者侧"结构契约测试
# （断言某模块自己发布的符号未漂移）。但 variant_2 的头号失败（T6 占 53%）是
# **消费者侧**误用依赖接口——例如 `MessageFactory.make(type=...)`（关键字不在冻结签名里）
# 与 `bus.pop_global()`（依赖对象根本没有该方法）。这类错误：
#   - 现有 L0 只做 compile()，语法正确，抓不到；
#   - 结构契约测试只校验"生产者自己"的签名，不校验"调用方怎么调"；
#   - 只有等 pytest 真跑到那一行才炸 AttributeError/TypeError，往往还要烧一整轮 Reviewer。
# 本预检在 L0 之后、L1 之前做确定性 AST 静态检查，把"运行期才炸"的接口误用提前到
# 写盘即拦，并把"正确的冻结签名"直接喂回 coder，将盲猜转成定向修复。


def _frozen_registry(state):
    """把 state.frozen_interfaces 归并成便于查询的注册表。

    返回 (classes, functions, all_public_methods)：
      classes[Cls]  = {"methods": {m: params}, "init": params_or_None, "file": rel}
      functions[fn] = params
      all_public_methods = 所有已冻结类暴露过的公开方法名集合
                           （用于"无任何类暴露过=幻觉名"判定，抑制继承带来的假阳性）
    """
    fi = getattr(state, "frozen_interfaces", {}) or {}
    classes, functions, all_methods = {}, {}, set()
    for rel, entry in fi.items():
        syms = (entry or {}).get("symbols", {}) or {}
        for sym, spec in syms.items():
            kind = (spec or {}).get("kind")
            params = (spec or {}).get("params")
            if kind == "class":
                classes.setdefault(sym, {"methods": {}, "init": None, "file": rel})
            elif kind == "method" and "." in sym:
                cls, m = sym.split(".", 1)
                c = classes.setdefault(cls, {"methods": {}, "init": None, "file": rel})
                if m == "__init__":
                    c["init"] = params
                else:
                    c["methods"][m] = params
                    if _is_public(m):
                        all_methods.add(m)
            elif kind == "function":
                functions[sym] = params
    return classes, functions, all_methods


def _allowed_keywords(params):
    """从冻结参数列表返回 (allowed_kw_set, skip)。params 形如 [self, a, b, *args, **kw]。
    skip=True 表示签名未知或含 **kwargs（放弃关键字校验，避免误报）。"""
    if not params:
        return set(), True  # 未知签名：不做 kw 校验
    allowed = set()
    for p in params:
        if p.startswith("**"):
            return set(), True  # 有 **kwargs：任何关键字都合法
        if p.startswith("*"):
            continue
        allowed.add(p)
    return allowed, False


def _local_defs(tree):
    """收集当前文件里定义的类名与函数名（本地定义优先，跳过对其的冻结校验）。"""
    classes, funcs = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            classes.add(node.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs.add(node.name)
    return classes, funcs


def _receiver_env(tree, classes):
    """轻量数据流：把 `x = Cls(...)` / `self.a = Cls(...)` / `x: Cls = ...` 绑定到类名。
    仅登记"直接以冻结类构造"的接收者，精度高、假阳性低。"""
    env = {}

    def _cls_of_call(value):
        if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) \
                and value.func.id in classes:
            return value.func.id
        return None

    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            cls = _cls_of_call(node.value)
            if not cls:
                continue
            for tgt in node.targets:
                if isinstance(tgt, ast.Name):
                    env[tgt.id] = cls
                elif isinstance(tgt, ast.Attribute) and isinstance(tgt.value, ast.Name) \
                        and tgt.value.id == "self":
                    env["self." + tgt.attr] = cls
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.annotation, ast.Name) and node.annotation.id in classes \
                    and isinstance(node.target, ast.Name):
                env[node.target.id] = node.annotation.id
    return env


def _recv_class(func_value, env, classes):
    """解析属性调用接收者的类名：本地变量 / self.attr / 类名直呼 Cls.method(...)。"""
    v = func_value
    if isinstance(v, ast.Name):
        if v.id in env:
            return env[v.id]
        if v.id in classes:
            return v.id
    elif isinstance(v, ast.Attribute) and isinstance(v.value, ast.Name) and v.value.id == "self":
        key = "self." + v.attr
        if key in env:
            return env[key]
    return None


def _sig_params_str(params):
    return ", ".join(p for p in (params or []) if p != "self")


def _required_params(params):
    """v18: 冻结签名中的必填参数（无默认值、非 self/*args/**kwargs）。

    压测中 `Message.__init__() missing 1 required positional argument: 'payload'`
    一类失败（跨 T6/T7 共 9+ 次）属于“调用冻结接口时漏传必填参数”，v17 的 L0.5
    只查多传关键字，查不到漏传；这里补上。无法判定时返回 None（不判）。
    """
    if not params:
        return None
    req = []
    for p in params:
        s = str(p).strip()
        if not s or s in ("self", "cls", "*", "/"):
            continue
        if s.startswith("*"):
            return None  # *args/**kwargs -> 不判定
        if "=" in s:
            continue
        req.append(s.split(":")[0].strip())
    return req


def _missing_required(sig_params, call_node, drop_self: bool):
    """返回未提供的必填参数列表；无法确定则返回 []。"""
    try:
        req = _required_params(sig_params)
        if req is None:
            return []
        if any(isinstance(a, ast.Starred) for a in call_node.args):
            return []
        if any(kw.arg is None for kw in call_node.keywords):
            return []
        ordered = [p for p in req]
        # 位置实参按声明顺序绑定（保守：只用必填参数序列近似）
        supplied = set(ordered[:len(call_node.args)])
        supplied |= {kw.arg for kw in call_node.keywords if kw.arg}
        return [r for r in req if r not in supplied]
    except Exception:
        return []


def check_dependency_calls(ws, state, changed_files, logger=None) -> list:
    """L0.5 消费者侧接口静态预检（确定、进程内、无 LLM、无 pytest）。

    只针对"当前改动文件调用其依赖的已冻结公开接口"这一场景，捕获两类高置信误用：
      1) unknown_method：调用了依赖对象上不存在的公开方法（幻觉名，如 bus.pop_global()）。
      2) unexpected_kwarg：向已冻结的构造函数/方法/函数传入其签名不接受的关键字参数
         （如 MessageFactory.make(type=...)）。
    仅当能确定接收者是某个已冻结类的实例（或类名直呼）时才判定；本文件本地(重)定义的
    符号一律以本地定义为准（跳过），确保这是纯"消费者侧"检查，不误伤生产者自身演进。
    绝不抛异常：任何解析失败降级为"无违规"。
    """
    violations = []
    try:
        classes, functions, all_methods = _frozen_registry(state)
        if not classes and not functions:
            return []
        frozen_files = set((getattr(state, "frozen_interfaces", {}) or {}).keys())
        for rel in changed_files or []:
            rel = _norm(rel)
            if not rel.endswith(".py") or IG.is_test_path(rel):
                continue
            if rel in frozen_files:
                continue  # 依赖文件本身（生产者产出），不做消费者检查
            full = os.path.join(getattr(ws, "root", "."), rel)
            if not os.path.exists(full):
                continue
            src = _read(ws, rel)
            if not src:
                continue
            try:
                tree = ast.parse(src)
            except SyntaxError:
                continue  # 语法错误交给 L0 compile 闸门
            local_classes, local_funcs = _local_defs(tree)
            env = _receiver_env(tree, classes)
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                kwnames = [kw.arg for kw in node.keywords if kw.arg]
                fn = node.func
                if isinstance(fn, ast.Attribute):
                    cls = _recv_class(fn.value, env, classes)
                    if not cls or cls in local_classes:
                        continue
                    method = fn.attr
                    if method.startswith("_"):
                        continue
                    cinfo = classes.get(cls, {})
                    methods = cinfo.get("methods", {})
                    if method not in methods:
                        if method not in all_methods and method not in local_funcs:
                            avail = ", ".join(sorted(methods.keys())) or "(无)"
                            violations.append({
                                "path": rel, "line": getattr(node, "lineno", 0),
                                "kind": "unknown_method",
                                "detail": (f"{cls}.{method}(...) 调用了 {cls} 未定义的公开方法 "
                                           f"'{method}'（依赖对象无此接口）。{cls} 可用公开方法：{avail}"),
                            })
                        continue
                    allowed, skip = _allowed_keywords(methods.get(method))
                    if not skip:
                        miss = _missing_required(methods.get(method), node, drop_self=True)
                        if miss:
                            violations.append({
                                "path": rel, "line": getattr(node, "lineno", 0),
                                "kind": "missing_required_arg",
                                "detail": (f"{cls}.{method}() 漏传必填参数 {miss}；其冻结签名为 "
                                           f"({_sig_params_str(methods.get(method))})，运行期必报 TypeError。"),
                            })
                        bad = [k for k in kwnames if k not in allowed]
                        if bad:
                            violations.append({
                                "path": rel, "line": getattr(node, "lineno", 0),
                                "kind": "unexpected_kwarg",
                                "detail": (f"{cls}.{method}() 不接受关键字参数 {bad}；其冻结签名参数为 "
                                           f"({_sig_params_str(methods.get(method))})。"),
                            })
                elif isinstance(fn, ast.Name):
                    name = fn.id
                    if name in local_classes or name in local_funcs:
                        continue
                    if name in classes:
                        allowed, skip = _allowed_keywords(classes[name].get("init"))
                        if not skip:
                            miss = _missing_required(classes[name].get("init"), node, drop_self=True)
                            if miss:
                                violations.append({
                                    "path": rel, "line": getattr(node, "lineno", 0),
                                    "kind": "missing_required_arg",
                                    "detail": (f"{name}(...) 构造漏传必填参数 {miss}；其冻结 __init__ 参数为 "
                                               f"({_sig_params_str(classes[name].get('init'))})，运行期必报 TypeError。若该类要求通过工厂创建，请改用已发布的工厂方法。"),
                                })
                            bad = [k for k in kwnames if k not in allowed]
                            if bad:
                                violations.append({
                                    "path": rel, "line": getattr(node, "lineno", 0),
                                    "kind": "unexpected_kwarg",
                                    "detail": (f"{name}(...) 构造不接受关键字参数 {bad}；其冻结 __init__ "
                                               f"参数为 ({_sig_params_str(classes[name].get('init'))})。"),
                                })
                    elif name in functions:
                        allowed, skip = _allowed_keywords(functions[name])
                        if not skip:
                            bad = [k for k in kwnames if k not in allowed]
                            if bad:
                                violations.append({
                                    "path": rel, "line": getattr(node, "lineno", 0),
                                    "kind": "unexpected_kwarg",
                                    "detail": (f"{name}() 不接受关键字参数 {bad}；其冻结签名参数为 "
                                               f"({_sig_params_str(functions[name])})。"),
                                })
    except Exception as e:
        _log(logger, "iface_call_check_error", error=repr(e)[:200])
        return []
    return violations


def render_dependency_call_violations(violations) -> str:
    """把违规列表渲染成回灌给 coder 的失败摘要（含正确的冻结签名，供定向修复）。"""
    if not violations:
        return ""
    lines = ["[L0.5 依赖接口调用静态预检] 检测到对已冻结依赖接口的高置信误用（务必修正后再提交）："]
    for v in violations[:20]:
        lines.append(f"  - {v.get('path')}:{v.get('line')} {v.get('detail')}")
    lines.append("请严格按上面列出的冻结签名调用依赖；确需变更依赖接口，请提交 interface_change_request。")
    return "\n".join(lines)
