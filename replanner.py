"""
P5 动态重规划（Dynamic Replanning）。

当任务边界本身错了（而不是实现错误）时，继续在同一任务里返工只会反复失败。
本模块提供“局部”重规划：拆分过大的任务、supersede 边界错误的任务、打 DAG 补丁、
自动重开受影响的任务。

遵循项目一贯约束：
- 无 function call：一切走文本/JSON 协议；LLM 只提议 plan_patch，orchestrator 校验后确定性执行。
- 鲁棒：任何解析/应用失败都不抛异常中断主流程，返回 ok=False 让调用方回退到原有 block 行为。
- 局部：只改与当前卡死任务相关的一小块 DAG，不重做整个规划。
- 不污染：应用前做 id 唯一性 + 无环校验；发现会形成环则拒绝该补丁。

触发器（§15.1）：
- 同一任务连续 2 次 unknown 失败
- 同一任务连续 2 次非 format 真实失败且预算即将耗尽（exhausted）
- FailureInfo.kind == planner_boundary（任务边界与文件边界冲突）
- 单任务复杂度超限（oversized_task）
- Reviewer 明确给出 replan_request

每个任务最多重规划一次（避免无限拆分）。
"""
from __future__ import annotations

import os
import shlex
from typing import Optional

from project import Task, ProjectState, STATUS_DONE
import contracts_model as CM


_KNOWN_TASK_FIELDS = set(Task.__dataclass_fields__.keys())  # type: ignore[attr-defined]

_REAL_FAILURE_KINDS = {
    "logic_own", "interface", "integration", "regression",
    "contract", "unknown", "planner_boundary",
}


def _is_test_file(p: str) -> bool:
    norm = (p or "").replace("\\", "/")
    base = norm.rsplit("/", 1)[-1]
    return norm.endswith(".py") and (base.startswith("test_") or "/tests/" in "/" + norm)


def _pytest_target_files(cmd: str) -> list:
    """Return explicit Python test files named by a pytest command.

    Replanning must reason about the files that make a child task independently
    verifiable.  Keeping the parent's command on an implementation-only child
    is unsafe when the parent's rejected shadow is discarded: the command then
    points at a test file that does not exist on mainline.
    """
    if "pytest" not in (cmd or "").lower():
        return []
    try:
        tokens = shlex.split(cmd or "", posix=(os.name != "nt"))
    except ValueError:
        tokens = (cmd or "").replace('"', "").replace("'", "").split()
    out = []
    for token in tokens:
        path = str(token).split("::", 1)[0].replace("\\", "/")
        if path.endswith(".py") and _is_test_file(path) and path not in out:
            out.append(path)
    return out


def _transitive_new_deps(task_id: str, by_id: dict) -> set:
    seen, stack = set(), list(getattr(by_id.get(task_id), "deps", []) or [])
    while stack:
        dep = stack.pop()
        if dep in seen:
            continue
        seen.add(dep)
        if dep in by_id:
            stack.extend(getattr(by_id[dep], "deps", []) or [])
    return seen


def _atomic_testability_error(state, origin_task, new_tasks) -> str:
    """Reject splits whose children cannot be tested in dependency order.

    Files owned by completed tasks are durable.  Files owned only by the
    rejected origin are deliberately *not* considered durable because a shadow
    workspace discards them after replanning.  A child may use a test produced
    by itself or by an earlier new dependency, never by a later sibling.
    """
    by_id = {t.id: t for t in new_tasks}
    producer = {}
    for t in new_tasks:
        for path in t.files or []:
            producer[str(path).replace("\\", "/")] = t.id
    durable = set()
    for t in getattr(state, "tasks", []) or []:
        if t.id == getattr(origin_task, "id", None) or t.id in by_id:
            continue
        if getattr(t, "status", "") == STATUS_DONE:
            durable.update(str(p).replace("\\", "/") for p in (t.files or []))
    errors = []
    for t in new_tasks:
        owned = {str(p).replace("\\", "/") for p in (t.files or [])}
        earlier = _transitive_new_deps(t.id, by_id)
        for path in _pytest_target_files(t.test_cmd or ""):
            owner = producer.get(path)
            if path in owned or path in durable or (owner and owner in earlier):
                continue
            errors.append(f"{t.id}:{path}")
    return ",".join(errors)


def recent_failure_kinds(state: ProjectState, task_id: str, limit: int = 8) -> list:
    """按时间顺序取该任务最近若干次确定性失败归因的 kind。"""
    kinds = []
    for h in getattr(state, "history", []) or []:
        if not isinstance(h, dict):
            continue
        if h.get("event") == "failure_classified" and h.get("task") == task_id:
            kinds.append(str(h.get("kind", "unknown")))
    return kinds[-limit:]


def already_replanned(state: ProjectState, task_id: str) -> bool:
    for h in getattr(state, "history", []) or []:
        if isinstance(h, dict) and h.get("event") == "replan_applied" and h.get("task") == task_id:
            return True
    return False


def _replan_max_depth() -> int:
    """同一血缘允许的最大重规划深度（可用 N2A_REPLAN_MAX_DEPTH 调整，默认 2）。"""
    try:
        return max(1, int(os.environ.get("N2A_REPLAN_MAX_DEPTH", "2")))
    except Exception:
        return 2


def _replan_child_to_parent(state) -> dict:
    """由 history 的 replan_applied 事件构建 {子任务id: origin任务id} 映射。"""
    mapping = {}
    for h in getattr(state, "history", []) or []:
        if isinstance(h, dict) and h.get("event") == "replan_applied":
            origin = h.get("task")
            for nid in h.get("new_tasks", []) or []:
                if nid and origin:
                    mapping[str(nid)] = str(origin)
    return mapping


def lineage_replan_depth(state, task_id: str) -> int:
    """沿重规划血缘上溯，返回该任务所在血缘已发生的重规划次数（深度）。"""
    mapping = _replan_child_to_parent(state)
    depth, cur, seen = 0, str(task_id), set()
    while cur in mapping and cur not in seen:
        seen.add(cur)
        cur = mapping[cur]
        depth += 1
    return depth


def _lineage_task_ids(state, task_id: str) -> set:
    """返回该血缘涉及的全部任务 id（祖先链 + 各层重规划产生的兄弟子任务）。"""
    child2parent = _replan_child_to_parent(state)
    parent2children = {}
    for c, p in child2parent.items():
        parent2children.setdefault(p, []).append(c)
    cur, seen = str(task_id), set()
    while cur in child2parent and cur not in seen:
        seen.add(cur)
        cur = child2parent[cur]
    root = cur
    ids, stack = {root, str(task_id)}, [root]
    while stack:
        n = stack.pop()
        for c in parent2children.get(n, []):
            if c not in ids:
                ids.add(c)
                stack.append(c)
    return ids


def lineage_has_progress(state, task_id: str) -> bool:
    """血缘内是否已有任务完成（DONE）——判断重规划是否在产生实际进展。"""
    for tid in _lineage_task_ids(state, task_id):
        t = state.get(tid)
        if t is not None and getattr(t, "status", "") == STATUS_DONE:
            return True
    return False


def oversized_task(task: Task) -> bool:
    """确定性“大任务”判据：拥有多个实现文件（≥3 个非测试 .py）或文件总数 ≥5。"""
    files = [f for f in (task.files or []) if str(f).endswith(".py")]
    impl = [f for f in files if not _is_test_file(f)]
    return len(impl) >= 3 or len(files) >= 5


def should_replan(state: ProjectState, task: Task,
                  finfo=None, trigger: Optional[str] = None) -> tuple:
    """返回 (是否重规划, 原因)。规则确定性、可解释；每个任务最多重规划一次。"""
    if getattr(task, "superseded_by", ""):
        return False, ""
    if already_replanned(state, task.id):
        return False, ""
    # P5.1 收敛护栏：限制同一血缘的重规划深度，避免同一血缘反复拆分却不收敛（thrashing），
    # 白白消耗 max_failures 预算。超限则不再重规划，直接交回上层按 block 处理。
    _depth = lineage_replan_depth(state, task.id)
    if _depth >= _replan_max_depth():
        try:
            state.log("replan_blocked_convergence", task=task.id,
                      depth=_depth, reason="max_depth")
        except Exception:
            pass
        return False, ""
    # 退化血缘：已至少拆分过一次却毫无产出（无任何 DONE），不再继续拆分。
    if _depth >= 1 and not lineage_has_progress(state, task.id):
        try:
            state.log("replan_blocked_convergence", task=task.id,
                      depth=_depth, reason="no_progress")
        except Exception:
            pass
        return False, ""
    # 显式触发：Reviewer 要求重规划
    if trigger == "reviewer":
        return True, "reviewer_replan_request"
    # 边界失败：分类器判定任务边界与文件边界冲突
    if finfo is not None and getattr(finfo, "kind", "") == "planner_boundary":
        return True, "planner_boundary"
    # 大任务：可拆分
    if oversized_task(task):
        return True, "oversized_task"
    kinds = recent_failure_kinds(state, task.id)
    # 连续 2 次 unknown 失败
    if len(kinds) >= 2 and kinds[-1] == "unknown" and kinds[-2] == "unknown":
        return True, "consecutive_unknown"
    # 预算即将耗尽或提前收敛：若最近 2 次都是“真实（非 format/syntax）失败”，
    # 与其继续在同一边界内烧调用，不如尝试局部重规划。
    if trigger in {"exhausted", "early_failure", "early_reviewer"}:
        tail = kinds[-2:]
        if trigger == "early_reviewer":
            return True, "reviewer_structural_rejections"
        if len(tail) >= 2 and all(k in _REAL_FAILURE_KINDS for k in tail):
            return True, "early_repeated_failure" if trigger != "exhausted" else "exhausted_boundary"
    return False, ""


def _fresh_id(base: str, existing: set) -> str:
    if base not in existing:
        return base
    i = 2
    while f"{base}{i}" in existing:
        i += 1
    return f"{base}{i}"


def _coerce_task(raw: dict, existing: set) -> Optional[Task]:
    if not isinstance(raw, dict) or not raw.get("title"):
        return None
    data = {k: v for k, v in raw.items() if k in _KNOWN_TASK_FIELDS}
    tid = str(data.get("id") or "").strip()
    if not tid:
        return None
    if tid in existing:
        tid = _fresh_id(tid, existing)
    data["id"] = tid
    try:
        return Task(**data)
    except Exception:
        return None


def _has_cycle(dep_map: dict) -> bool:
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {k: WHITE for k in dep_map}

    def dfs(u):
        color[u] = GRAY
        for v in dep_map.get(u, []):
            if v not in color:
                continue
            if color[v] == GRAY:
                return True
            if color[v] == WHITE and dfs(v):
                return True
        color[u] = BLACK
        return False

    for k in list(dep_map.keys()):
        if color[k] == WHITE and dfs(k):
            return True
    return False


def _apply(state, origin_task, new_tasks, supersede_ids, dep_changes,
           contract_changes, reason, logger=None) -> dict:
    """确定性应用一个 plan_patch。先在内存里模拟依赖图做无环校验，通过后才提���。"""
    def log(ev, **kw):
        if logger:
            try:
                logger(ev, **kw)
            except Exception:
                pass

    supersede_ids = [s for s in (supersede_ids or []) if state.get(s) is not None]
    if not new_tasks and not supersede_ids and not dep_changes:
        return {"ok": False, "reason": "empty_patch"}

    new_ids = [t.id for t in new_tasks]

    # Default guard: every replacement child must be objectively
    # verifiable at the point it is scheduled.  This prevents the stress-run
    # failure where T6a/T7a owned only implementation files but repeatedly ran
    # pytest against a missing test file for all nine attempts.
    atomic_error = _atomic_testability_error(state, origin_task, new_tasks)
    if atomic_error:
        log("replan_rejected", task=origin_task.id,
            reason="non_atomic_test_boundary", detail=atomic_error[:500])
        return {"ok": False, "reason": "non_atomic_test_boundary",
                "detail": atomic_error}

    # 模拟最终依赖图
    m = {t.id: list(t.deps or []) for t in state.tasks}
    for t in new_tasks:
        m[t.id] = list(t.deps or [])
    for sid in supersede_ids:
        for k in list(m.keys()):
            if k == sid:
                continue
            if sid in m[k]:
                m[k] = [d for d in m[k] if d != sid]
                for nid in new_ids:
                    if nid != k and nid not in m[k]:
                        m[k].append(nid)
    for dc in dep_changes or []:
        if not isinstance(dc, dict):
            continue
        tid = dc.get("task")
        if tid not in m:
            continue
        for d in dc.get("add_deps", []) or []:
            if d != tid and d not in m[tid]:
                m[tid].append(d)
        for d in dc.get("remove_deps", []) or []:
            m[tid] = [x for x in m[tid] if x != d]

    # 引用完整性：new_tasks 的 deps 只能指向已知任务或本补丁新任务
    known = set(m.keys())
    for t in new_tasks:
        m[t.id] = [d for d in m[t.id] if d in known]

    if _has_cycle(m):
        log("replan_rejected", task=origin_task.id, reason="cycle")
        return {"ok": False, "reason": "cycle"}

    # ---- 提交 ----
    state.add_tasks(new_tasks)
    for t in state.tasks:
        if t.id in m:
            t.deps = m[t.id]
    superseded = []
    for sid in supersede_ids:
        st = state.get(sid)
        if st is None:
            continue
        st.superseded_by = new_ids[-1] if new_ids else "replan"
        superseded.append(sid)
    if isinstance(getattr(state, "contracts", None), dict):
        raw = []
        for i, cc in enumerate(contract_changes or []):
            if isinstance(cc, dict):
                c = dict(cc)
                c.setdefault("id", f"REPLAN-{origin_task.id}-{i}")
            else:
                c = {"id": f"REPLAN-{origin_task.id}-{i}", "text": str(cc)}
            c.setdefault("source", "replanner")
            c.setdefault("scope", "task")
            raw.append(c)
        normalized, _diagnostics = CM.normalize_contracts({"clauses": raw}, source="replanner")
        state.contracts.update(normalized)
    log("replan_applied", task=origin_task.id, reason=reason,
        new_tasks=new_ids, superseded=superseded)
    return {"ok": True, "reason": reason, "new_tasks": new_ids, "superseded": superseded}


def mechanical_split(state, task, reason="mechanical_split", logger=None) -> dict:
    """Deterministic fallback that preserves independently testable children.

    A one-implementation/one-test task is already the smallest safe unit and is
    not split.  For larger tasks, implementation and matching test files stay
    together; this is intentionally more conservative than the old impl/tests
    split because final success is more important than creating smaller tasks.
    """
    files = [f for f in (task.files or []) if str(f).endswith(".py")] or list(task.files or [])
    if len(files) < 2:
        return {"ok": False, "reason": "too_small_to_split"}
    impl = [f for f in files if not _is_test_file(f)]
    tests = [f for f in files if _is_test_file(f)]
    if len(impl) < 2 or len(tests) < 2:
        return {"ok": False, "reason": "cannot_split_atomically"}
    half = max(1, len(impl) // 2)
    impl_groups = [impl[:half], impl[half:]]
    test_groups = [[], []]
    for test in tests:
        tst = os.path.splitext(os.path.basename(test))[0].lower().removeprefix("test_")
        scores = []
        for group in impl_groups:
            score = max((len(set(tst.split("_")) & set(os.path.splitext(os.path.basename(p))[0].lower().split("_")))
                         for p in group), default=0)
            scores.append(score)
        idx = 0 if scores[0] >= scores[1] else 1
        test_groups[idx].append(test)
    if not all(test_groups):
        return {"ok": False, "reason": "cannot_pair_tests_atomically"}
    existing = {t.id for t in state.tasks}
    id_a = _fresh_id(f"{task.id}a", existing)
    existing.add(id_a)
    id_b = _fresh_id(f"{task.id}b", existing)
    cmd_a = "pytest -q " + " ".join(shlex.quote(p) for p in test_groups[0])
    cmd_b = "pytest -q " + " ".join(shlex.quote(p) for p in test_groups[1])
    a = Task(id=id_a, title=f"{task.title}（子域 A）", detail=task.detail,
             files=impl_groups[0] + test_groups[0], deps=list(task.deps or []),
             acceptance=task.acceptance, test_cmd=cmd_a,
             contract_ids=list(task.contract_ids or []),
             world_rule_ids=list(task.world_rule_ids or []),
             milestone=task.milestone, bounded_context=task.bounded_context)
    b = Task(id=id_b, title=f"{task.title}（子域 B 与集成）", detail=task.detail,
             files=impl_groups[1] + test_groups[1], deps=list(task.deps or []) + [id_a],
             acceptance=task.acceptance, test_cmd=cmd_b,
             contract_ids=list(task.contract_ids or []),
             world_rule_ids=list(task.world_rule_ids or []),
             milestone=task.milestone, bounded_context=task.bounded_context)
    return _apply(state, task, [a, b], [task.id], [], [], reason, logger=logger)


def apply_replan(patch, state, task, ws=None, reason="", logger=None) -> dict:
    """校验并应用 LLM 提议的 plan_patch；不可用时回退到 mechanical_split。"""
    pp = None
    if isinstance(patch, dict):
        inner = patch.get("plan_patch")
        pp = inner if isinstance(inner, dict) else patch
    if isinstance(pp, dict):
        existing = {t.id for t in state.tasks}
        new_tasks = []
        for raw in pp.get("new_tasks") or []:
            nt = _coerce_task(raw, existing)
            if nt:
                existing.add(nt.id)
                new_tasks.append(nt)
        supersede_ids = [str(s) for s in (pp.get("supersede") or []) if s]
        dep_changes = pp.get("dependency_changes") or []
        contract_changes = pp.get("contract_changes") or []
        if new_tasks or supersede_ids or dep_changes:
            res = _apply(state, task, new_tasks, supersede_ids, dep_changes,
                         contract_changes, reason or "llm_plan_patch", logger=logger)
            if res.get("ok"):
                return res
    # 回退：确定性机械拆分
    return mechanical_split(state, task, reason=reason or "mechanical_split", logger=logger)
