"""
v18 新增：L0.6 「本文件自洽性 + 替身滥用」静态预检（确定、进程内、无 LLM、无 pytest）。

为什么需要这一层（数据驱动，来自 stress_results_variant_1_20260725）：
  failure_events.csv 中最高频的运行期错误签名是
    - `TypeError: DummyMessage.__init__() missing 2 required positional arguments: 'payload' and 'tick'`（22 次）
    - `TypeError: Message.__init__() missing 1 required positional argument: 'payload'`（9 次）
    - `TypeError: '_MessageFactory' object is not callable`（15 次）
    - `AttributeError: 'DummyMessage' object has no attribute 'tick'`
    - `TypeError: '<' not supported between instances of 'Mock' and 'Mock'`
  这些错误有三个共同点：
    1) 语法合法 —— L0 编译闸门查不出；
    2) 违规点在 coder **本轮刚写的同一个文件内部**（自造 DummyMessage 后用错参数），
       v17 的 L0.5 明确只做"消费者侧 vs 已冻结依赖"检查，并显式跳过本地(重)定义符号，
       因此这是 v17 的结构性盲区；
    3) 只有 pytest 真跑到那一行才炸，随后还要再烧一整轮 Reviewer 才定位（rejected 48 次的重要来源）。

本层检查三类高置信问题：
  A. local_call_arity     ：调用本文件定义的类/函数时缺少必填位置参数 / 传了签名不接受的关键字参数。
  B. not_callable_instance：把模块级"实例"当函数调用（`MessageFactory = _MessageFactory()` 后 `MessageFactory(...)`）。
  C. frozen_type_stub     ：为已冻结类型自造 Dummy*/Fake*/Stub*/Mock* 替身（如 DummyMessage vs 冻结 Message），
                            这会让测试既抓不到真实回归、又反复因替身自身签名不一致而炸。

设计红线（与 v16/v17 一致）：
- 纯 AST，绝不执行用户代码；任何解析异常一律降级为"无违规"，绝不中断主流程。
- 只在能 100% 确定的情况下判定（本文件内有完整定义、无 *args/**kwargs、无解包实参）。
- 命中后把**正确签名**回灌给 coder，把"盲目重试"转成"定向修复"。
"""
from __future__ import annotations

import ast
import os
import re

_STUB_PREFIXES = ("dummy", "fake", "stub", "mock")


def _log(logger, ev, **kw):
    if logger:
        try:
            logger(ev, **kw)
        except Exception:
            pass


def _norm(p: str) -> str:
    return str(p or "").replace("\\", "/")


def _read(ws, rel: str) -> str:
    try:
        root = getattr(ws, "root", ".")
        with open(os.path.join(root, rel), "r", encoding="utf-8", errors="replace") as f:
            return f.read()
    except Exception:
        return ""


class _FuncSig:
    """一个函数/方法的可判定签名。skip=True 表示存在无法静态判定的成分。"""

    __slots__ = ("name", "required", "allowed", "skip", "max_pos", "params")

    def __init__(self, name, required, allowed, skip, max_pos, params):
        self.name = name
        self.required = required        # 必填位置参数名（去掉 self / 有默认值的）
        self.allowed = allowed          # 允许的关键字名集合
        self.skip = skip                # 有 *args/**kwargs -> 不判定
        self.max_pos = max_pos          # 可接收的最大位置实参数（不含 self）
        self.params = params            # 渲染用参数串


def _sig_from_ast(fn: ast.AST, drop_self: bool) -> _FuncSig:
    a = fn.args
    pos = list(getattr(a, "posonlyargs", []) or []) + list(a.args or [])
    names = [p.arg for p in pos]
    if drop_self and names and names[0] in ("self", "cls"):
        names = names[1:]
        pos = pos[1:]
    defaults = list(a.defaults or [])
    n_req = len(names) - len(defaults)
    required = names[:max(0, n_req)]
    kwonly = [p.arg for p in (a.kwonlyargs or [])]
    kw_defaults = list(a.kw_defaults or [])
    for name, dflt in zip(kwonly, kw_defaults):
        if dflt is None:
            required.append(name)
    allowed = set(names) | set(kwonly)
    skip = bool(a.vararg or a.kwarg)
    rendered = ", ".join(names + (["*"] if kwonly else []) + kwonly)
    return _FuncSig(getattr(fn, "name", "?"), required, allowed, skip, len(names), rendered)


def _dataclass_init_sig(cls: ast.ClassDef) -> _FuncSig | None:
    """@dataclass 生成的 __init__：字段顺序 = 类体中带注解的赋值顺序。"""
    is_dc = False
    for d in cls.decorator_list or []:
        tgt = d.func if isinstance(d, ast.Call) else d
        name = getattr(tgt, "attr", None) or getattr(tgt, "id", None)
        if name == "dataclass":
            is_dc = True
    if not is_dc:
        return None
    required, allowed, order = [], set(), []
    for stmt in cls.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            fname = stmt.target.id
            if fname.startswith("__"):
                continue
            # ClassVar / InitVar 不参与 __init__ 的常规判定 -> 保守跳过整类
            ann = ast.unparse(stmt.annotation) if hasattr(ast, "unparse") else ""
            if "ClassVar" in ann or "InitVar" in ann:
                return None
            allowed.add(fname)
            order.append(fname)
            if stmt.value is None:
                required.append(fname)
    if not order:
        return None
    return _FuncSig("__init__", required, allowed, False, len(order), ", ".join(order))


def _collect_local_defs(tree: ast.AST):
    """收集本文件顶层定义的类（含 __init__ 签名与公开方法）与函数。"""
    classes, funcs = {}, {}
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            # 有基类（继承外部实现）时构造签名不可静态判定 -> 跳过该类
            external_base = any(
                not (isinstance(b, ast.Name) and b.id in ("object",)) for b in (node.bases or [])
            )
            init_sig = None
            methods = {}
            for stmt in node.body:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    if stmt.name == "__init__":
                        init_sig = _sig_from_ast(stmt, drop_self=True)
                    else:
                        methods[stmt.name] = _sig_from_ast(stmt, drop_self=True)
            if init_sig is None:
                init_sig = _dataclass_init_sig(node)
            classes[node.name] = {
                "init": None if external_base else init_sig,
                "methods": methods,
                "external_base": external_base,
                "lineno": node.lineno,
            }
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs[node.name] = _sig_from_ast(node, drop_self=False)
    return classes, funcs


def _module_level_instances(tree: ast.AST, classes: dict) -> dict:
    """`NAME = SomeLocalClass(...)` 形式的模块级实例（用于 not_callable 判定）。"""
    out = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 \
                and isinstance(node.targets[0], ast.Name) \
                and isinstance(node.value, ast.Call) \
                and isinstance(node.value.func, ast.Name) \
                and node.value.func.id in classes:
            cls = classes[node.value.func.id]
            if "__call__" not in (cls.get("methods") or {}):
                out[node.targets[0].id] = node.value.func.id
    return out


def _has_unpacking(call: ast.Call) -> bool:
    if any(isinstance(a, ast.Starred) for a in call.args):
        return True
    return any(kw.arg is None for kw in call.keywords)


def _check_call_against(sig: _FuncSig, call: ast.Call, label: str):
    """返回 (kind, detail) 或 None。"""
    if sig is None or sig.skip or _has_unpacking(call):
        return None
    given_kw = {kw.arg for kw in call.keywords if kw.arg}
    bad_kw = sorted(k for k in given_kw if k not in sig.allowed)
    if bad_kw:
        return ("local_unexpected_kwarg",
                f"{label} 不接受关键字参数 {bad_kw}；其（本文件内定义的）签名参数为 ({sig.params})。")
    n_pos = len(call.args)
    if n_pos > sig.max_pos:
        return ("local_call_arity",
                f"{label} 最多接收 {sig.max_pos} 个位置参数，实际传入 {n_pos} 个；签名为 ({sig.params})。")
    supplied = set(given_kw)
    # 前 n_pos 个位置参数按顺序绑定
    ordered = [p for p in sig.params.split(", ") if p and p != "*"]
    supplied |= set(ordered[:n_pos])
    missing = [r for r in sig.required if r not in supplied]
    if missing:
        return ("local_call_arity",
                f"{label} 缺少必填参数 {missing}；其（本文件内定义的）签名为 ({sig.params})。"
                f" 请补齐参数，或修改该定义使这些字段有默认值——两处必须一致。")
    return None


def _frozen_class_names(state) -> set:
    names = set()
    try:
        fi = getattr(state, "frozen_interfaces", {}) or {}
        for _rel, entry in fi.items():
            for sym in ((entry or {}).get("symbols", {}) or {}):
                head = str(sym).split(".")[0]
                if head and head[:1].isupper():
                    names.add(head)
    except Exception:
        return set()
    return names


def check_file_self_consistency(ws, state, changed_files, logger=None) -> list:
    """L0.6 主入口。返回违规列表；任何异常降级为 []。"""
    violations = []
    try:
        frozen = _frozen_class_names(state)
        for rel in changed_files or []:
            rel = _norm(rel)
            if not rel.endswith(".py"):
                continue
            src = _read(ws, rel)
            if not src:
                continue
            try:
                tree = ast.parse(src)
            except SyntaxError:
                continue  # 交给 L0 编译闸门
            classes, funcs = _collect_local_defs(tree)
            instances = _module_level_instances(tree, classes)
            if not classes and not funcs and not instances:
                continue

            # C. 为冻结类型自造替身
            for cname, cinfo in classes.items():
                low = cname.lower()
                if not low.startswith(_STUB_PREFIXES):
                    continue
                bare = re.sub(r"^(dummy|fake|stub|mock)", "", low)
                for fz in frozen:
                    if bare and bare == fz.lower():
                        violations.append({
                            "path": rel, "line": cinfo.get("lineno", 0),
                            "kind": "frozen_type_stub",
                            "detail": (f"本文件自造替身类 {cname}，但依赖侧已有冻结类型 {fz}。"
                                       f"请直接用 {fz} 的已发布构造/工厂创建真实对象，删除 {cname}："
                                       f"自造替身既掩盖真实跨模块回归，又反复因替身自身签名不一致而抛 "
                                       f"TypeError/AttributeError（压测头号失败）。"),
                        })
                        break

            # A/B. 调用点检查
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                fn = node.func
                if isinstance(fn, ast.Name):
                    name = fn.id
                    if name in instances:
                        violations.append({
                            "path": rel, "line": getattr(node, "lineno", 0),
                            "kind": "not_callable_instance",
                            "detail": (f"{name} 是 {instances[name]} 的模块级实例，不是可调用对象，"
                                       f"{name}(...) 运行期必抛 TypeError: '{instances[name]}' object is not callable。"
                                       f" 请改调它的公开方法（如 {name}.make(...) / {name}.create(...)）。"),
                        })
                        continue
                    if name in classes and not classes[name].get("external_base"):
                        hit = _check_call_against(classes[name].get("init"), node, f"{name}(...) 构造")
                        if hit:
                            violations.append({"path": rel, "line": getattr(node, "lineno", 0),
                                               "kind": hit[0], "detail": hit[1]})
                    elif name in funcs:
                        hit = _check_call_against(funcs[name], node, f"{name}()")
                        if hit:
                            violations.append({"path": rel, "line": getattr(node, "lineno", 0),
                                               "kind": hit[0], "detail": hit[1]})
                elif isinstance(fn, ast.Attribute) and isinstance(fn.value, ast.Name):
                    holder = fn.value.id
                    cls = holder if holder in classes else instances.get(holder)
                    if not cls or cls not in classes:
                        continue
                    sig = (classes[cls].get("methods") or {}).get(fn.attr)
                    if sig is None:
                        continue
                    hit = _check_call_against(sig, node, f"{cls}.{fn.attr}()")
                    if hit:
                        violations.append({"path": rel, "line": getattr(node, "lineno", 0),
                                           "kind": hit[0], "detail": hit[1]})
    except Exception as e:
        _log(logger, "self_consistency_check_error", error=repr(e)[:200])
        return []
    # 去重（同文件同行同类）
    seen, out = set(), []
    for v in violations:
        key = (v["path"], v["line"], v["kind"])
        if key in seen:
            continue
        seen.add(key)
        out.append(v)
    return out


def render_self_consistency_violations(violations) -> str:
    """渲染成回灌给 coder 的失败摘要（含正确签名，供定向修复）。"""
    if not violations:
        return ""
    lines = ["[L0.6 文件自洽性静态预检] 本轮写入的文件内部存在必然在运行期抛错的调用（务必修正后再提交）："]
    for v in violations[:20]:
        lines.append(f"  - {v.get('path')}:{v.get('line')} {v.get('detail')}")
    lines.append("修复原则：调用点与定义点二选一改到一致；测试数据一律用真实/冻结类型构造，禁止自造 Dummy/Fake/Stub 替身。")
    return "\n".join(lines)


def check_source(path: str, source: str, frozen_names=None) -> list:
    """便于测试/工具直接对一段源码做 L0.6 检查（不经过 workspace）。"""
    import tempfile

    class _WS:
        def __init__(self, root):
            self.root = root

    class _State:
        def __init__(self, names):
            self.frozen_interfaces = {
                "__frozen__.py": {"symbols": {n: {} for n in (names or [])}}
            }

    tmp = tempfile.mkdtemp(prefix="l06_")
    rel = _norm(path)
    dest = os.path.join(tmp, rel)
    os.makedirs(os.path.dirname(dest) or tmp, exist_ok=True)
    with open(dest, "w", encoding="utf-8") as f:
        f.write(source)
    return check_file_self_consistency(_WS(tmp), _State(frozen_names), [rel])
