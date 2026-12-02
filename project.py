"""
持久化任务板：把大项目拆成带依赖的任务，落盘到 project.json，支持断点续跑。
这是“两个 agent 扌住大项目”的关键：上下文会溢出，但任务板不会。
"""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass, field, asdict, fields
from typing import List, Optional

STATUS_TODO = "todo"
STATUS_DOING = "doing"
STATUS_REWORK = "rework"
STATUS_DONE = "done"
STATUS_BLOCKED = "blocked"


@dataclass
class Task:
    id: str
    title: str
    detail: str = ""
    files: List[str] = field(default_factory=list)
    deps: List[str] = field(default_factory=list)
    acceptance: str = ""          # 验收标准（自然语言）
    test_cmd: str = ""            # 该任务的测试命令（空则用全局）
    status: str = STATUS_TODO
    attempts: int = 0
    infra_failures: int = 0      # API/账号故障次数；不占用代码返工 attempts
    feedback: str = ""           # Reviewer 退回的意见
    # P0（上下文治理）：让 repair 也能确定性拿到全局规则与契约锚点
    contract_ids: List[str] = field(default_factory=list)    # 本任务需遵守的契约条款 ID（P1/P4 深化）
    world_rule_ids: List[str] = field(default_factory=list)  # 本任务相关的 WORLD_SPEC 规则 ID
    # P3/P4（变更治理与规划）：接口冻结、里程碑、复杂度上限、变更集与重开追踪
    public_symbols: List[str] = field(default_factory=list)   # DONE 后冻结的公开签名（P4）
    owned_symbols: List[str] = field(default_factory=list)    # 本任务拥有/可改的符号
    milestone: str = ""                                       # 所属里程碑 ID（P3 L3 触发）
    bounded_context: str = ""
    max_output_chars: int = 24000
    max_public_symbols: int = 20
    max_change_hunks: int = 8
    changeset_id: str = ""
    reopened_by: List[str] = field(default_factory=list)
    superseded_by: str = ""
    # v11：历次失败记忆（kind/失败用例/断言摘要），返工时回灌以防重复同一改法
    repair_notes: List[dict] = field(default_factory=list)


@dataclass
class ProjectState:
    goal: str
    global_test_cmd: str = "pytest -q"
    tasks: List[Task] = field(default_factory=list)
    history: List[dict] = field(default_factory=list)
    path: str = "project.json"
    # P0（项目知识层）：全局世界规则（跨模块不变量），由 Planner 产出并常驻
    world_spec: dict = field(default_factory=dict)
    # P3/P4（项目知识层）：契约、冻结接口、影响图、测试历史、变更集、里程碑
    contracts: dict = field(default_factory=dict)
    frozen_interfaces: dict = field(default_factory=dict)
    impact_graph: dict = field(default_factory=dict)
    test_history: list = field(default_factory=list)
    changesets: dict = field(default_factory=dict)
    milestones: list = field(default_factory=list)

    def __post_init__(self):
        # 并发锁：保护 history/tasks 变更与 project.json 落盘（可重入）
        self._lock = threading.RLock()

    # ---- 持久化 ----
    def save(self):
        with self._lock:
            data = {
                "goal": self.goal,
                "global_test_cmd": self.global_test_cmd,
                "world_spec": self.world_spec,
                "contracts": self.contracts,
                "frozen_interfaces": self.frozen_interfaces,
                "impact_graph": self.impact_graph,
                "test_history": self.test_history[-400:],
                "changesets": self.changesets,
                "milestones": self.milestones,
                "tasks": [asdict(t) for t in self.tasks],
                "history": self.history[-200:],
            }
            # 原子写：先写临时文件再替换，避免并发/中断时 project.json 写到一半损坏
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)

    @classmethod
    def load_or_create(cls, path: str, goal: str, global_test_cmd: str = "pytest -q") -> "ProjectState":
        if os.path.exists(path):
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
            # 容忍 schema 演进：只保留 Task 已知字段，避免旧/新 project.json 互相加载崩溃
            _task_fields = {f.name for f in fields(Task)}
            st = cls(
                goal=data.get("goal", goal),
                global_test_cmd=data.get("global_test_cmd", global_test_cmd),
                world_spec=data.get("world_spec", {}) or {},
                contracts=data.get("contracts", {}) or {},
                frozen_interfaces=data.get("frozen_interfaces", {}) or {},
                impact_graph=data.get("impact_graph", {}) or {},
                test_history=data.get("test_history", []) or [],
                changesets=data.get("changesets", {}) or {},
                milestones=data.get("milestones", []) or [],
                tasks=[Task(**{k: v for k, v in t.items() if k in _task_fields})
                       for t in data.get("tasks", [])],
                history=data.get("history", []),
                path=path,
            )
            # 断点续跑修复：上次被中断时某个任务可能卡在 doing，
            # 它既不会被 next_ready 选中，又会阻塞所有依赖它的任务。
            # 这里把遗留的 doing 重置为 todo，下次重跑该任务（有测试闸门兑底）。
            reopened = [t.id for t in st.tasks if t.status == STATUS_DOING]
            for t in st.tasks:
                if t.status == STATUS_DOING:
                    t.status = STATUS_TODO
            if reopened:
                st.log("resume_reset_doing", tasks=reopened)
                print(f"[resume] 重置中断遗留的 doing 任务为 todo：{reopened}")
                st.save()
            return st
        return cls(goal=goal, global_test_cmd=global_test_cmd, path=path)

    # ---- 任务调度 ----
    def add_tasks(self, tasks: List[Task]):
        with self._lock:
            existing = {t.id for t in self.tasks}
            for t in tasks:
                if t.id not in existing:
                    self.tasks.append(t)

    def get(self, task_id: str) -> Optional[Task]:
        return next((t for t in self.tasks if t.id == task_id), None)

    def next_ready(self) -> Optional[Task]:
        """按顺序取第一个依赖已完成、且待做/待返工的任务。"""
        done_ids = self._resolved_ids()
        for t in self.tasks:
            if getattr(t, "superseded_by", ""):
                continue  # P5：被重规划 supersede 的任务不再调度
            if t.status in (STATUS_TODO, STATUS_REWORK) and all(d in done_ids for d in t.deps):
                return t
        return None

    def claim_ready(self) -> Optional[Task]:
        """原子地领取一个就绪任务并立即标记为 doing，避免并发下被重复领取。"""
        with self._lock:
            done_ids = self._resolved_ids()
            for t in self.tasks:
                if getattr(t, "superseded_by", ""):
                    continue  # P5：被重规划 supersede 的任务不再被领取
                if t.status in (STATUS_TODO, STATUS_REWORK) and all(d in done_ids for d in t.deps):
                    t.status = STATUS_DOING
                    self.save()
                    return t
            return None

    def defer_task(self, task_id: str):
        """把基础设施失败的任务移到队尾，优先继续其他就绪任务，避免坏账号拖住同一任务反复抢占。"""
        with self._lock:
            for i, task in enumerate(self.tasks):
                if task.id == task_id:
                    self.tasks.append(self.tasks.pop(i))
                    return

    def has_active(self) -> bool:
        return any(t.status == STATUS_DOING for t in self.tasks)

    def _resolved_ids(self) -> set:
        """已完成或已被重规划 supersede 的任务 id：其依赖对下游而言均视为已满足。"""
        return {t.id for t in self.tasks
                if t.status == STATUS_DONE or getattr(t, "superseded_by", "")}

    def all_done(self) -> bool:
        # P5：被 supersede 的任务已由其拆分出的新子任务接管，不计入未完成。
        active = [t for t in self.tasks if not getattr(t, "superseded_by", "")]
        return len(active) > 0 and all(t.status == STATUS_DONE for t in active)

    def summary(self) -> str:
        by = {}
        for t in self.tasks:
            by[t.status] = by.get(t.status, 0) + 1
        return ", ".join(f"{k}={v}" for k, v in sorted(by.items())) or "(no tasks)"

    def reopen_blocked(self, reset_attempts: bool = False) -> List[str]:
        """将上次运行耗尽预算的 blocked 任务重新开放，便于修复 runner 后续跑。"""
        with self._lock:
            reopened = []
            for task in self.tasks:
                if task.status == STATUS_BLOCKED:
                    task.status = STATUS_REWORK
                    if reset_attempts:
                        task.attempts = 0
                    reopened.append(task.id)
            if reopened:
                self.log("reopen_blocked", tasks=reopened, reset_attempts=reset_attempts)
                self.save()
            return reopened

    def log(self, event: str, **kw):
        with self._lock:
            self.history.append({"t": time.strftime("%H:%M:%S"), "event": event, **kw})
