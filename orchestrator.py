"""
编排器：驱动两个 agent（Lead Coder + Reviewer）完成一个多文件大项目。

主循环：
  1) 若无任务 -> Planner 规划（拆任务 + 写 CONTRACTS.md）。
  2) 取下一个就绪任务 -> Lead Coder 在 ReAct 循环里实现（上下文按需加载）。
  3) 跑测试（pytest）作为客观闸门。
  4) Reviewer 审查 + 看测试结果 -> 批准/退回/新增任务。
  5) 落盘 project.json（可断点续跑）；全部完成或超预算则停。
"""
from __future__ import annotations

import json
import ast
import os
import hashlib
import re
import shutil
import time
import sys
import threading
from concurrent.futures import ThreadPoolExecutor, wait, FIRST_COMPLETED
from typing import Optional

import agents as A
import tools as T
import failure_classifier as FC
import context_index as CI
import changeset as C
import impact_graph as IG
import quality_gates as QG
import interfaces as IFACE
import replanner as RP
import repair_memory as RM
import context_broker as CB
import contracts_model as CM
import metrics as MET
from n2a_client import ChatError, TrustRuleError, looks_like_refusal, looks_like_deliverable
from project import ProjectState, Task, STATUS_DOING, STATUS_DONE, STATUS_REWORK, STATUS_BLOCKED

CONTRACTS_FILE = "CONTRACTS.md"
CONTRACTS_JSON_FILE = "CONTRACTS.json"


class Orchestrator:
    def __init__(self, client, ws: T.Workspace, state: ProjectState,
                 lead_model: str, reviewer_model: str,
                 converter_model: str = None,
                 max_steps_per_task: int = 6, max_attempts: int = 3,
                 max_llm_calls: int = 200, max_parallel: int = 1,
                 prompt_full: bool = False,
                 prompt_full_after_attempts: int = 2,
                 repair_mode: str = "floor",
                 changeset_repair: bool = False,
                 quality_gates: bool = False,
                 interfaces: bool = False,
                 replan: bool = False,
                 task_sandbox: bool = False,
                 structured_contracts: bool = False,
                 broker: bool = False,
                 explore: bool = False,
                 single_file_write: bool = False,
                 shadow_workspace: bool = False,
                 transcript_full_messages: bool = True,
                 disk_logging: bool = True):
        self.client = client
        self._main_ws = ws
        self._thread_ws = threading.local()
        self.control_ws = ws
        self.state = state
        self.lead_model = lead_model
        self.reviewer_model = reviewer_model
        # 转换 agent 默认用审查模型（日志里它只要 6~13s，比 opus 快很多）
        self.converter_model = converter_model or reviewer_model
        self.max_steps_per_task = max_steps_per_task
        self.max_attempts = max_attempts
        self.max_llm_calls = max_llm_calls
        # 并行度：同时并发多少个“依赖已就绪”的任务（受依赖图宽度与账号数限制）
        self.max_parallel = max(1, int(max_parallel))
        # 这些开关由 run.py 统一读取并传入，编排器不再在深层读取环境变量。
        self.prompt_full = bool(prompt_full)
        self.prompt_full_after_attempts = int(prompt_full_after_attempts)
        # A/B 对照开关："floor"=P0 确定性地板（默认）；"legacy"=模拟 P0 之前的 repair
        # （修复步只带目标文件，不注入 WORLD_SPEC/契约/依赖签名）。仅用于隔离变量的对照。
        self.repair_mode = str(repair_mode or "floor").lower()
        # P2：变更集修复开关（正交于 repair_mode）。开启后 step>=1 改用局部补丁 + 快照回滚。
        self.changeset_repair = bool(changeset_repair)
        # P3：分层质量闸门（L0/L1/L2/L3 + ImpactGraph）。正交于其他开关；
        # 开启后任务测试绿后再跑影响测试/契约测试，捕捉 mock 掩盖的跨模块回归。
        self.quality_gates = bool(quality_gates)
        # P4：接口治理（接口冻结 + 结构契约测试 + interface_change_request 受控变更）。
        # 正交于其他开关；开启后任务 DONE 时冻结其公开签名，下游静默破坏会被契约测试点名。
        self.interfaces = bool(interfaces)
        if self.interfaces and getattr(self.state, "frozen_interfaces", None) is None:
            self.state.frozen_interfaces = {}
        # P5：动态重规划。任务反复撞在错误边界（连续 unknown/真实失败、Reviewer 要求、
        # 或大任务即将 blocked）时，局部拆分/supersede 并打 DAG 补丁，而不是直接放弃。
        self.replan = bool(replan)
        # P2：任务级变更集/事务沙箱。任务开始拍快照，DONE 提交，BLOCKED/异常回滚，
        # 阻止“语法对、逻辑错”的半成品污染共享 workspace（原则 P-04/P-05）。
        self.task_sandbox = bool(task_sandbox)
        self._task_snaps = {}
        self._task_snaps_lock = threading.Lock()
        # P4 扩展：结构化契约（clauses）+ 行为契约测试。开启后 Planner 产出/存储结构化
        # 契约条款，按 contract_ids 注入 coder/reviewer，并落 Planner 提供的契约测试。
        self.structured_contracts = bool(structured_contracts)
        # P6：上下文经纪人（只增不减的上下文策展 + 聚焦提示）。任何失败降级为只用地板。
        self.broker = bool(broker)
        self.broker_cache = os.environ.get("N2A_BROKER_CACHE", "1") != "0"
        self._broker_cache = {}
        self._broker_cache_lock = threading.Lock()
        # P2/P1+：有限 EXPLORE / Pull 协议。开启后在修复/返工写入前允许 Coder
        # 只读拉取 grep/signature/caller/test/context；禁止写/跑命令。压测显示
        # 默认 3 轮会在 manifest_pending/接口失败上放大成本，因此默认收敛为 1；
        # 复杂疑难场景仍可显式设 N2A_EXPLORE_ROUNDS=3。
        self.explore = bool(explore)
        # v16: 默认 1 -> 2。压测显示单轮 EXPLORE 常只够确认菜单、来不及真正拉取
        # 关键依赖实现；返工态多给一轮只读探索对成功率收益明显，成本可控。
        self.explore_rounds = int(os.environ.get("N2A_EXPLORE_ROUNDS", "2"))
        # P2/P4：manifest 驱动单文件施工。每轮只允许一个目标 FILE/PATCH，
        # 所有 manifest 文件写完后才进入测试闸门。
        self.single_file_write = bool(single_file_write)
        # P2/P7：任务 shadow workspace。任务在主 workspace 的隔离副本中写入/测试，
        # 通过后再按 base hash 合并回主线；冲突则任务返工且不污染主线。
        self.shadow_workspace = bool(shadow_workspace)
        self._shadow_merge_lock = threading.RLock()
        self.transcript_full_messages = bool(transcript_full_messages)
        # 回放/评测时置 False：跳过 transcript.jsonl 与 .debug/*.md 的每次调用落盘，
        # 上千次调用不产生海量小文件写入（这些日志仅诊断用，回放场景用完即弃）。
        self.disk_logging = bool(disk_logging)
        self.llm_calls = 0
        self.turn = 0
        # 保护 llm_calls 计数与 transcript/日志落盘的锁；网络请求本身在锁外并行
        self._io_lock = threading.Lock()

    # ---- 小工具 ----
    @property
    def ws(self):
        """Active workspace for the current task thread.

        In normal mode this is the main workspace.  In shadow mode, each worker
        thread gets its own task-local workspace via thread-local storage, so
        methods can keep using ``self.ws`` without serializing all tasks through
        a global assignment lock.
        """
        return getattr(self._thread_ws, "ws", None) or self._main_ws

    @ws.setter
    def ws(self, value):
        self._main_ws = value

    def _push_thread_workspace(self, ws):
        prev = getattr(self._thread_ws, "ws", None)
        self._thread_ws.ws = ws
        return prev

    def _pop_thread_workspace(self, prev):
        if prev is None:
            try:
                delattr(self._thread_ws, "ws")
            except AttributeError:
                pass
        else:
            self._thread_ws.ws = prev

    def _path_missing(self, path: str) -> bool:
        if not path:
            return False
        try:
            body = self.ws.read_file(path, max_bytes=1)
            return isinstance(body, str) and body.startswith("[not found]")
        except Exception:
            return True

    def _regenerate_governance_artifacts(self, ws=None, reason: str = ""):
        """Regenerate deterministic governance artifacts on the control/main workspace.

        Shadow workers may generate INTERFACES.md and structural contract tests in
        their private copies.  Those files are derived from ProjectState, so the
        mainline should rebuild them serially instead of merging shadow copies.
        """
        if not self.interfaces:
            return []
        ws = ws or self.control_ws
        written = []
        try:
            IFACE.write_interfaces_md(ws, self.state)
            written.append("INTERFACES.md")
        except Exception as e:
            self.state.log("governance_regen_error", reason=reason, artifact="INTERFACES.md", error=repr(e)[:200])
        try:
            written.extend(IFACE.generate_structural_contract_tests(ws, self.state) or [])
        except Exception as e:
            self.state.log("governance_regen_error", reason=reason, artifact="contract_tests", error=repr(e)[:200])
        if written:
            self.state.log("governance_regenerated", reason=reason, files=written[:20], count=len(written))
        return written

    def _call(self, messages, model, tag: str = "") -> str:
        t0 = time.time()
        try:
            reply = self.client.chat(messages, model=model)  # 网络请求在锁外，允许多任务真正并行
        except Exception as e:
            dt = time.time() - t0
            with self._io_lock:
                self.llm_calls += 1
                n = self.llm_calls
                print(f"  [call#{n}] {tag or 'call'} model={model} 用时{dt:.1f}s FAILED {type(e).__name__}", flush=True)
                self._log_turn(tag or "call", model, messages, "", error=f"{type(e).__name__}: {e}")
            raise
        dt = time.time() - t0
        with self._io_lock:
            self.llm_calls += 1
            n = self.llm_calls
            # 每次调用都打印耗时，让你能直观判断是“上游响应慢”而非“卡死”
            print(f"  [call#{n}] {tag or 'call'} model={model} 用时{dt:.1f}s 回复{len(reply)}字", flush=True)
            self._log_turn(tag or "call", model, messages, reply)
        return reply

    def _mark_task_infra_error(self, task: Task, error: Exception):
        """API/上游异常不能让大型项目整轮崩掉，也不能把任务永久留在 doing。"""
        task.infra_failures += 1
        task.feedback = f"API/上游调用失败，非代码测试失败；可直接重试。错误：{type(error).__name__}: {error}"
        # 信任/网络错误永远不消耗代码 attempts，也不把任务 blocked；只失败当前 call。
        task.status = STATUS_REWORK
        self.state.log("task_api_error", task=task.id, attempts=task.attempts,
                       infra_failures=task.infra_failures,
                       status=task.status, error=str(error)[:800])
        self.state.defer_task(task.id)
        self.state.save()

    def _log_turn(self, tag: str, model: str, messages, reply: str, error: str = ""):
        """完整记录每一次模型回复：
        - transcript.jsonl（与 project.json 同级）：结构化一行一条（默认只含消息摘要与回复全文）
        - .debug/turn_XXX_<tag>.txt：人可读的单次回复（方便直接打开看）
        也便于事后排查“身份漂移拒答”这类回复。"""
        if not getattr(self, "disk_logging", True):
            return
        self.turn += 1
        # 冒号/斜杠等在 Windows 文件名里非法（Errno 22），不得出现在允许集里
        safe = re.sub(r"[^0-9A-Za-z_.-]", "_", tag)[:40]
        # 两处写盘相互独立：per-turn 的 .md 写失败不能连累结构化的 transcript.jsonl（主审计日志）
        try:
            payload = {"turn": self.turn, "tag": tag, "model": model, "reply": reply}
            if error:
                payload["error"] = error
            # 默认完整保存模型输入和输出。仅有输出无法判断是契约、文件快照、反馈裁剪，
            # 还是模型自身导致失败；磁盘体积不影响 API token，诊断价值优先。
            if self.transcript_full_messages:
                payload["messages"] = messages
            else:
                payload["messages_preview"] = [
                    {"role": m.get("role", ""), "chars": len(str(m.get("content", ""))),
                     "preview": str(m.get("content", ""))[:300]}
                    for m in (messages or [])
                ]
            self.control_ws.append_file(
                "transcript.jsonl",
                json.dumps(payload, ensure_ascii=False) + "\n",
            )
        except Exception as e:
            print(f"  [warn] 写 transcript.jsonl 失败（不影响��流程）：{e}")
        try:
            self.control_ws.debug_dump(
                f"turn_{self.turn:03d}_{safe}.md",
                f"# turn={self.turn} tag={tag} model={model}\n\n"
                + (f"ERROR: {error}\n\n" if error else "") + reply,
            )
        except Exception as e:
            print(f"  [warn] 写 turn_{self.turn:03d}.md 失败（不影响主流程）：{e}")

    def _ask_json(self, messages, model, key: str, what: str, reformat_retries: int = 2):
        """调用模型并健壮地抽取含 key 的 JSON；失败则让模型"只输出 JSON"重排重试。
        每次原始回复都落盘到 .debug/ 便于排查。返回 (obj, last_reply)。"""
        msgs = list(messages)
        last_reply = ""
        # what 同时用于日志标签和 Windows 文件名。冒号等字符可用于标签，但不能
        # 直接进入文件名（例如 reviewer:T1:review0 会触������� WinError/Errno 22）。
        safe_what = re.sub(r"[^0-9A-Za-z_.-]", "_", what)[:80] or "json_reply"
        for i in range(reformat_retries + 1):
            last_reply = self._call(msgs, model, tag=f"{what}:attempt{i}")
            if getattr(self, "disk_logging", True):
                try:
                    dbg = self.control_ws.debug_dump(f"{safe_what}_attempt{i}.txt", last_reply)
                except Exception as e:
                    # 调试副本绝不能影响任务主流程；完整回复仍已由 _log_turn 写入审计日志。
                    dbg = f"(debug dump failed: {e})"
                    print(f"  [warn] 写 JSON 调试副本失败（不影响主流程）：{e}")
            else:
                dbg = "(disk logging off)"
            obj = T.find_json_with_key(last_reply, key)
            if obj is not None:
                return obj, last_reply
            print(f"  [warn] {what} 第{i+1}次未���析到含 '{key}' 的 JSON，原始回复见 {dbg}"
                  f"（前120字: {last_reply.strip()[:120]!r}）")
            # 追加一轮：把上次回复回灌，要求严格只输出 JSON
            msgs = list(messages) + [
                {"role": "assistant", "content": last_reply[:4000]},
                {"role": "user", "content": (
                    f"上面的回复无法被解析。请【�����输出一个 JSON 对象（可放在 ```json 代码块里），"
                    f"必须包含顶层键 \"{key}\"，不要任何解释、前言或多余文字。"
                    f"字符串内的换行请用 \\n 转义。")},
            ]
        return None, last_reply


    def _contracts(self) -> str:
        """Return the rendered audit view when structured mode is off.

        Structured mode uses ProjectState.contracts as the source of truth and
        _task_contracts() below renders only the clauses referenced by the task.
        """
        return self.ws.read_file(CONTRACTS_FILE) if os.path.exists(os.path.join(self.ws.root, CONTRACTS_FILE)) else "(尚未定义)"

    def _write_contract_artifacts(self) -> None:
        """Persist both machine-readable CONTRACTS.json and audit markdown."""
        try:
            if isinstance(getattr(self.state, "contracts", None), dict):
                self.ws.write_file(CONTRACTS_JSON_FILE, CM.render_contracts_json(self.state.contracts))
                self.ws.write_file(CONTRACTS_FILE, CM.render_contracts_md(self.state.contracts))
                self.ws.write_file("CONTRACT_TEST_GOVERNANCE.md",
                                   CM.render_contract_test_governance(
                                       CM.contract_test_governance(self.state.contracts)))
        except Exception as e:
            self.state.log("contracts_artifact_error", error=repr(e)[:200])

    def _validate_contract_refs(self, tasks=None, *, strict: bool = True) -> list:
        """Validate task.contract_ids against the canonical contracts map.

        In strict mode unresolved refs are fatal because otherwise a task can
        silently run without the behavior contract it claims to satisfy.
        """
        if not self.structured_contracts:
            return []
        problems = CM.validate_task_contract_refs(tasks or self.state.tasks, self.state.contracts)
        if problems:
            self.state.log("contract_ref_error", problems=problems)
            if strict:
                detail = "; ".join(f"{p.get('task')}: {p.get('unknown')}" for p in problems)
                raise RuntimeError("Planner/任务引用了不存在的 contract_ids：" + detail)
        return problems

    def _use_full_context(self, task: Optional[Task] = None) -> bool:
        """是否回退到“完整上下文”（把依赖任务源码整体塑入）。

        P0（原则 P-03）：attempts 不再决定上下文。上下文由确定性地板 +
        （后续阶段的）失败分类驱动；attempts 只用于预算/熔断/返工判定。
        这里只保留 run.py 顶部的手动全量开关 prompt_full，作为调试/最终手段。
        prompt_full_after_attempts 已弃用，保留字段仅为兼容旧配置。
        """
        return bool(self.prompt_full)

    @staticmethod
    def _clip_text(text: str, limit: int, head: int = 0) -> str:
        """压缩 prompt 片段，避免每轮重复发送整份 goal/contracts/test output。
        head>0 时保留头尾；否则只保留开头。"""
        text = text or ""
        if len(text) <= limit:
            return text
        if head and head < limit:
            tail = max(0, limit - head - 80)
            return text[:head] + f"\n...<省略 {len(text) - head - tail} 字>...\n" + text[-tail:]
        return text[:limit] + f"\n...<省略 {len(text) - limit} 字>"

    def _task_terms(self, task: Task) -> set[str]:
        terms: set[str] = {task.id.lower()}
        for p in task.files or []:
            base = os.path.basename(p).lower()
            stem = os.path.splitext(base)[0]
            if stem:
                terms.add(stem)
            if base:
                terms.add(base)
            for part in re.split(r"[^a-zA-Z0-9_]+", p.lower()):
                if len(part) >= 3:
                    terms.add(part)
        for txt in (task.title, task.detail, task.acceptance):
            for part in re.split(r"[^a-zA-Z0-9_\u4e00-\u9fff]+", (txt or "").lower()):
                if len(part) >= 3:
                    terms.add(part)
        if any("__init__.py" in p or "integration" in p for p in (task.files or [])):
            terms.update({"集成", "integration", "__init__", "导出", "export"})
        for cid in (task.contract_ids or []):
            if cid:
                terms.add(str(cid).lower())
        return terms

    def _task_goal(self, task: Task, limit: int = 4500) -> str:
        """按当前任务切片 goal，减少每个 coder step 反复发送完整长目标。
        设置 N2A_PROMPT_FULL=1 可恢复旧行为。"""
        if self._use_full_context(task):
            return self.state.goal
        goal = self.state.goal or ""
        # 多模块 goal 即使没超过 limit，也不应在每个 Coder 调用中全量重复。
        if len(goal) <= 1200:
            return goal
        terms = self._task_terms(task)
        lines = goal.splitlines()
        keep: list[str] = []
        for i, line in enumerate(lines):
            low = line.lower()
            hit = any(t and t in low for t in terms)
            common = any(k in low for k in ["约束", "要求", "pytest", "标准库", "测试必须", "不允许", "集成任务"])
            if hit or common:
                start, end = max(0, i - 1), min(len(lines), i + 4)
                for ln in lines[start:end]:
                    if ln not in keep:
                        keep.append(ln)
        out = "\n".join(keep).strip() or goal[:limit]
        return self._clip_text(out, limit)

    def _task_contracts(self, task: Task, limit: int = 7000) -> str:
        """Render only contracts relevant to this task.

        CONTRACTS.md may contain the full audit view; coder/reviewer should see
        the task floor: explicit contract_ids plus global/project clauses.
        """
        if self.structured_contracts and isinstance(getattr(self.state, "contracts", None), dict):
            text = CM.render_task_contracts(self.state.contracts, task)
            return self._clip_text(text, limit, head=1800)
        contracts = self._contracts()
        if self._use_full_context(task) or len(contracts) <= limit:
            return contracts
        terms = self._task_terms(task)
        lines = contracts.splitlines()
        keep: list[str] = []
        for i, line in enumerate(lines):
            low = line.lower()
            if any(t and t in low for t in terms) or any(k in low for k in ["公共", "global", "约束", "测试", "pytest", "__all__", "api", "接口"]):
                start, end = max(0, i - 2), min(len(lines), i + 5)
                for ln in lines[start:end]:
                    if ln not in keep:
                        keep.append(ln)
        out = "\n".join(keep).strip() or contracts[:limit]
        return self._clip_text(out, limit)

    def _task_repo_map(self, task: Task) -> str:
        """只给当前任务/依赖任务相关文件清单，避免反复发送全仓 repo_map。"""
        if self._use_full_context(task):
            return self.ws.repo_map()
        paths: list[str] = []
        seen_tasks: set[str] = set()
        def visit(t: Task):
            if t.id in seen_tasks:
                return
            seen_tasks.add(t.id)
            # 集成任务只列依赖文件，不塞内容；普通任务只列自己文件。
            if any("__init__.py" in p or "integration" in p for p in (task.files or [])):
                for dep_id in t.deps:
                    dep = self.state.get(dep_id)
                    if dep:
                        visit(dep)
            paths.extend(t.files or [])
        visit(task)
        rows = []
        for path in dict.fromkeys(paths):
            full = os.path.join(self.ws.root, path)
            if os.path.exists(full):
                try:
                    rows.append(f"  {path} ({os.path.getsize(full)}B)")
                except OSError:
                    rows.append(f"  {path}")
            else:
                rows.append(f"  {path} [missing]")
        return "\n".join(rows) if rows else "  (no related files)"

    def _world_rules(self, task: Task, limit: int = 3000) -> str:
        """确定性抽取本任务相关的 WORLD_SPEC 规则文本（地板项）。

        选择规则：scope=='global' 的规则始终注入；另外注入 task.world_rule_ids
        指定的规则。只给稳定 ID + 标题 + 文本，绝不散文化，避免上下文膨胀。
        """
        spec = self.state.world_spec or {}
        rules = spec.get("rules") or []
        if not rules:
            return "(无)"
        wanted = set(task.world_rule_ids or [])
        picked: list[str] = []
        for r in rules:
            if not isinstance(r, dict):
                continue
            rid = str(r.get("id", "")).strip()
            scope = str(r.get("scope", "")).strip().lower()
            if scope == "global" or (rid and rid in wanted):
                title = str(r.get("title", "")).strip()
                text = str(r.get("text", "")).strip()
                picked.append(f"- [{rid}] {title}：{text}" if title else f"- [{rid}] {text}")
        if not picked:
            return "(无)"
        return self._clip_text("\n".join(picked), limit)

    def _dep_signatures(self, task: Task, limit: int = 4000) -> str:
        """确定性抽取“直接依赖任务”目标文件的公开签名（class/def + 首行 docstring）。

        只给签名不给实现，供 coder 对��接口而不必看依赖全文（P-02 地板项，
        且刻意不更慷慨：不注入依赖实现体）。依赖测试文件不纳入。
        """
        dep_files: list[str] = []
        for dep_id in task.deps or []:
            dep = self.state.get(dep_id)
            if not dep:
                continue
            for p in dep.files or []:
                norm = p.replace("\\", "/")
                base = os.path.basename(norm)
                if base.startswith("test_") or "/tests/" in "/" + norm:
                    continue
                if p not in dep_files:
                    dep_files.append(p)
        if not dep_files:
            return "(无直接依赖或依赖无公开实现文件)"
        blocks: list[str] = []
        used = 0
        for path in dep_files:
            full = os.path.join(self.ws.root, path)
            if not os.path.exists(full):
                continue
            sigs = self._extract_signatures(self.ws.read_file(path, max_bytes=60000))
            if not sigs:
                continue
            block = f"--- {path} ---\n" + "\n".join(sigs)
            if used + len(block) > limit:
                blocks.append("...(依赖签名已截断)")
                break
            blocks.append(block)
            used += len(block)
        return "\n\n".join(blocks) if blocks else "(依赖文件暂无可抽取的公开签名)"

    def _dep_files(self, task: Task) -> list:
        """直接依赖任务的实现文件（非测试）。供 P1 失败定向上下文定位定义点/签名。"""
        out: list = []
        for dep_id in task.deps or []:
            dep = self.state.get(dep_id)
            if not dep:
                continue
            for p in dep.files or []:
                norm = p.replace("\\", "/")
                base = os.path.basename(norm)
                if base.startswith("test_") or "/tests/" in "/" + norm:
                    continue
                if p not in out:
                    out.append(p)
        return out

    def _failure_context(self, text: str, task: Task) -> str:
        """P1：仅 classifier 模式下，把失败文本分类并生成“定向”的最小上下文。
        全程鲁棒：任何异常降级为空串，绝不影响主流程。"""
        if self.repair_mode != "classifier" or not text:
            return ""
        try:
            deps = self._dep_files(task)
            info = FC.classify_output(1, self._test_cmd(task), text,
                                      task_files=list(task.files or []),
                                      dependency_files=deps)
            if info.kind in ("none", "format", "infra"):
                return ""
            blocks = []
            # v11：断言证据置顶——logic_own/契约类失败最关键的 expected vs actual 信号。
            if info.kind in ("logic_own", "contract", "regression", "integration", "unknown"):
                ev = RM.extract_assertion_evidence(text)
                if ev:
                    blocks.append(ev)
            base = CI.build_failure_context(info, task, deps, self.ws)
            if base:
                blocks.append(base)
            # v11：历次失败记忆——回灌“已试过且仍失败，勿重复同一改法”。
            hist = RM.render_repair_history(task)
            if hist:
                blocks.append(hist)
            return "\n\n".join(blocks).strip()
        except Exception:
            return ""

    @staticmethod
    def _extract_signatures(src: str) -> list[str]:
        """抽取顶层 class/def 及类方法签名 + 首行 docstring。AST 优先，正则降级。

        语法错时不得中断主流程（P0 地板必须鲁棒）。
        """
        out: list[str] = []
        try:
            tree = ast.parse(src)
        except SyntaxError:
            for m in re.finditer(r"(?m)^\s*(?:class|def)\s+[A-Za-z_][\w]*.*?:", src):
                line = m.group(0).strip()
                if not (line.startswith("class _") or line.startswith("def _")):
                    out.append(f"- {line}")
            return out[:80]

        def _doc1(node) -> str:
            d = ast.get_docstring(node)
            return d.strip().splitlines()[0].strip() if d else ""

        def _sig(fn) -> str:
            try:
                args = ast.unparse(fn.args)
            except Exception:
                args = "..."
            ret = ""
            if getattr(fn, "returns", None) is not None:
                try:
                    ret = " -> " + ast.unparse(fn.returns)
                except Exception:
                    ret = ""
            kw = "async def" if isinstance(fn, ast.AsyncFunctionDef) else "def"
            return f"{kw} {fn.name}({args}){ret}"

        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name.startswith("_"):
                    continue
                doc = _doc1(node)
                out.append(f"- {_sig(node)}" + (f"  # {doc}" if doc else ""))
            elif isinstance(node, ast.ClassDef):
                if node.name.startswith("_"):
                    continue
                doc = _doc1(node)
                out.append(f"- class {node.name}" + (f"  # {doc}" if doc else ""))
                for sub in node.body:
                    if isinstance(sub, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if sub.name.startswith("_") and sub.name != "__init__":
                            continue
                        out.append(f"    - {_sig(sub)}")
        return out[:120]

    def _compact_observation(self, observation: str, limit: int = 2500) -> str:
        """压缩上一步执行结果，保留 exit/失败尾部，减少返工 prompt 体积。"""
        if not observation:
            return ""
        # 如果测试已过，给极短信号即可，���免模型长篇复述。
        low = observation.lower()
        if "[exit=0]" in low and "failed" not in low and "error" not in low and "traceback" not in low:
            lines = [ln for ln in observation.splitlines() if "[exit=0]" in ln or "passed" in ln.lower() or ln.startswith("wrote ")]
            return "\n".join(lines[-8:]) or "[exit=0] tests passed"
        return self._clip_text(observation, limit, head=600)

    def _test_cmd(self, task: Task) -> str:
        return self._normalize_test_cmd(task.test_cmd.strip() or self.state.global_test_cmd)

    @staticmethod
    def _normalize_test_cmd(cmd: str) -> str:
        """把裸 pytest 改写为当前解释器的 -m pytest，跨平台且不依赖 PATH（Windows 上 pytest 常不在 PATH）。"""
        c = cmd.strip()
        if c == "pytest" or c.startswith("pytest "):
            c = f'"{sys.executable}" -m ' + c
        return c

    @staticmethod
    def _looks_like_missing_pytest(code: int, out: str) -> bool:
        """判断“测试运行器本身不可用”（而非断言失败）。"""
        low = (out or "").lower()
        return (
            "no module named pytest" in low
            or "no module named 'pytest'" in low
            or "is not recognized as an internal or external command" in low  # Windows 裸 pytest
            or code == 127  # POSIX command not found
        )

    def preflight(self):
        """开跑前预检：若任务要���� pytest 但环境未装，立刻停，不进循环烧配额。"""
        resolved = {(t.test_cmd.strip() or self.state.global_test_cmd) for t in self.state.tasks}
        if any("pytest" in c for c in resolved):
            code, out = self.ws.run(f'"{sys.executable}" -m pytest --version')
            if code != 0 or self._looks_like_missing_pytest(code, out):
                raise RuntimeError(
                    "[preflight] 任务需要 pytest，但当前 Python 环境未安装。\n"
                    f"请先安装：\"{sys.executable}\" -m pip install pytest\n"
                    f"装完再重跑 run.py（会从 project.json 续跑，不会从头开始）。\n"
                    f"（检测输出）{(out or '').strip()[:200]}")
            print(f"[preflight] pytest 可用：{(out or '').strip().splitlines()[0] if out.strip() else 'ok'}")

    def _dump_files(self, files) -> str:
        parts = []
        for p in files or []:
            parts.append(f"--- {p} ---\n{self.ws.read_file(p)}")
        return "\n\n".join(parts) if parts else "(无指定文件，参考仓库清单)"

    def _task_context(self, task: Task, max_bytes: int = 24000) -> str:
        """注入当前任务文件快照。

        旧版会把依赖任务文件内容也塞给集成任务，导致 prompt/token 激增。
        现在普通任务只给自己的目标文件；集成任务依赖通过契约和相关文件清单理解，不塞所有依赖源码。
        """
        wanted = []
        if self._use_full_context(task):
            seen_tasks = set()

            def visit(t: Task):
                if t.id in seen_tasks:
                    return
                seen_tasks.add(t.id)
                wanted.extend(t.files or [])
                for dep_id in t.deps:
                    dep = self.state.get(dep_id)
                    if dep:
                        visit(dep)

            visit(task)
        else:
            wanted = list(task.files or [])
        parts, used, seen_paths = [], 0, set()
        for path in wanted:
            if path in seen_paths:
                continue
            seen_paths.add(path)
            body = self.ws.read_file(path, max_bytes=max(1000, max_bytes - used))
            chunk = f"--- {path} ---\n{body}"
            if used + len(chunk) > max_bytes:
                parts.append("...(相关文件快照已截断)")
                break
            parts.append(chunk)
            used += len(chunk)
        return "\n\n".join(parts) if parts else "(无相关文件)"

    # ---- 阶段一：规划 ----
    def _ingest_contracts(self, contracts):
        """Normalize Planner contracts into the canonical structured model.

        In structured mode, ProjectState.contracts + CONTRACTS.json are the
        source of truth.  CONTRACTS.md is a rendered audit view only.  Legacy
        string contracts are converted to a single project-level clause so the
        rest of the pipeline can stay structured.
        """
        try:
            if self.structured_contracts:
                normalized, diagnostics = CM.normalize_contracts(contracts, source="planner")
                self.state.contracts = normalized
                self._write_contract_artifacts()
                self.state.log("contracts_ingested", count=len(normalized), structured=True,
                               diagnostics=diagnostics[:20])
                return
        except Exception as e:
            self.state.log("contracts_ingest_error", error=repr(e)[:200])
        body = contracts if isinstance(contracts, str) and contracts.strip() else None
        if body is None:
            body = str(contracts) if contracts not in (None, "", {}) else "(无)"
        self.ws.write_file(CONTRACTS_FILE, body)

    def _render_contracts_md(self) -> str:
        return CM.render_contracts_md(getattr(self.state, "contracts", {}) or {})

    def _ingest_milestones(self, milestones):
        try:
            if isinstance(milestones, list):
                cleaned = [m for m in milestones if isinstance(m, dict)]
                if cleaned:
                    self.state.milestones = cleaned
                    self.state.log("milestones_ingested", count=len(cleaned))
        except Exception as e:
            self.state.log("milestones_ingest_error", error=repr(e)[:200])

    def _ingest_planner_contract_tests(self, tests):
        """Planner 直接给出的行为契约测试（path->code）落盘，交由 L2 闸门执行。
        行为断言无法从自然语言机械推导，故由 Planner 产出测试体；框架只负责持久化与执行。"""
        try:
            if not (self.structured_contracts and isinstance(tests, list)):
                if self.structured_contracts:
                    self._log_contract_test_governance()
                return
            updated, accepted, diagnostics = CM.attach_contract_tests(self.state.contracts, tests)
            self.state.contracts = updated
            n = 0
            for t in accepted:
                path = t["path"]
                code = t["code"]
                self.ws.write_file(path, code)
                n += 1
            self._write_contract_artifacts()
            if n:
                linked = sum(1 for t in accepted if t.get("contract_ids"))
                self.state.log("planner_contract_tests_written", count=n, linked=linked,
                               diagnostics=diagnostics[:20])
            else:
                self.state.log("planner_contract_tests_written", count=0,
                               diagnostics=diagnostics[:20])
            self._log_contract_test_governance()
        except Exception as e:
            self.state.log("planner_contract_tests_error", error=repr(e)[:200])

    def _log_contract_test_governance(self):
        """Emit non-fatal warnings for behavior/invariant contracts lacking tests."""
        try:
            if not self.structured_contracts or not isinstance(self.state.contracts, dict):
                return
            report = CM.contract_test_governance(self.state.contracts)
            if report.get("missing_count"):
                self.state.log("contract_test_governance_warning",
                               missing=report.get("missing_behavior_tests", [])[:20])
            else:
                self.state.log("contract_test_governance_ok",
                               covered=report.get("covered_count", 0))
            self.ws.write_file("CONTRACT_TEST_GOVERNANCE.md",
                               CM.render_contract_test_governance(report))
        except Exception as e:
            self.state.log("contract_test_governance_error", error=repr(e)[:200])

    def _task_ids_for_contract_modules(self, missing: list) -> dict:
        """Map missing contract ids to implementation task deps by module path.

        Contract-test tasks should normally depend on the task that owns the
        implementation module so generated tests run after code exists.  This is
        deterministic and best-effort; if no owner is found the task remains
        dependency-free so governance is still visible/schedulable.
        """
        module_to_task = {}
        for t in getattr(self.state, "tasks", []) or []:
            for p in getattr(t, "files", []) or []:
                module_to_task.setdefault(str(p).replace("\\", "/"), getattr(t, "id", ""))
        out = {}
        for m in missing or []:
            cid = str(m.get("id", ""))
            mod = str(m.get("module", "") or "").replace("\\", "/")
            if cid and mod and module_to_task.get(mod):
                out[cid] = module_to_task[mod]
        return out

    def _ensure_contract_test_tasks(self, *, reason: str = "governance") -> list:
        """Create deterministic follow-up tasks for missing behavior tests.

        This upgrades governance from a passive warning to a schedulable repair
        path without inventing tests mechanically.  The Coder still writes the
        real pytest body, but the task is now explicit, tracked, and tied to the
        contract_id.
        """
        try:
            if not self.structured_contracts or not isinstance(self.state.contracts, dict):
                return []
            existing_ids = {getattr(t, "id", "") for t in getattr(self.state, "tasks", []) or []}
            existing_files = set()
            for t in getattr(self.state, "tasks", []) or []:
                for p in getattr(t, "files", []) or []:
                    existing_files.add(str(p).replace("\\", "/"))
            # Also avoid scheduling a deterministic generated path that already
            # exists on disk but has not yet been linked into CONTRACTS.json.
            # In that case governance should stay visible in the report instead
            # of silently overwriting a hand-written test file.
            tests_root = os.path.join(getattr(self.ws, "root", "."), "tests")
            if os.path.isdir(tests_root):
                for dp, _dirs, names in os.walk(tests_root):
                    for name in names:
                        if name.endswith(".py"):
                            existing_files.add(os.path.relpath(os.path.join(dp, name),
                                                               getattr(self.ws, "root", "."))
                                               .replace("\\", "/"))
            specs = CM.contract_test_task_specs(self.state.contracts,
                                                existing_task_ids=existing_ids,
                                                existing_files=existing_files)
            if not specs:
                return []
            report = CM.contract_test_governance(self.state.contracts)
            dep_by_contract = self._task_ids_for_contract_modules(report.get("missing_behavior_tests", []))
            tasks = []
            for spec in specs:
                cids = [str(x) for x in (spec.get("contract_ids") or []) if x]
                deps = []
                for cid in cids:
                    dep = dep_by_contract.get(cid)
                    if dep and dep not in deps and dep != spec.get("id"):
                        deps.append(dep)
                spec["deps"] = deps
                tasks.append(Task(**{k: v for k, v in spec.items() if k in Task.__dataclass_fields__}))
            if tasks:
                self.state.add_tasks(tasks)
                self.state.log("contract_test_tasks_created", reason=reason,
                               tasks=[t.id for t in tasks],
                               contracts=[(t.contract_ids or [""])[0] for t in tasks])
                self.state.save()
            return [t.id for t in tasks]
        except Exception as e:
            self.state.log("contract_test_task_error", reason=reason, error=repr(e)[:200])
            return []

    def _link_completed_contract_test_task(self, task: Task) -> list:
        """Attach a completed contract-test task's files to CONTRACTS.json.

        Generated governance tasks create the obligation; this method closes the
        loop when the task passes by recording its pytest file(s) as durable
        test_paths on the referenced behavior/invariant contracts.
        """
        try:
            if not self.structured_contracts or not isinstance(self.state.contracts, dict):
                return []
            cids = [str(x) for x in (getattr(task, "contract_ids", []) or []) if x in self.state.contracts]
            if not cids:
                return []
            paths = [str(p).replace("\\", "/") for p in (getattr(task, "files", []) or [])
                     if str(p).replace("\\", "/").startswith("tests/")]
            if not paths:
                return []
            linked = []
            for cid in cids:
                c = self.state.contracts.get(cid)
                if not isinstance(c, dict):
                    continue
                cur = list(c.get("test_paths") or ([c.get("test_path")] if c.get("test_path") else []))
                changed = False
                for p in paths:
                    if p not in cur:
                        cur.append(p)
                        changed = True
                if changed:
                    c["test_paths"] = cur
                    c["test_path"] = cur[0]
                    linked.append(cid)
            if linked:
                self._write_contract_artifacts()
                self.state.log("contract_test_task_linked", task=task.id,
                               contracts=linked, files=paths)
                self._log_contract_test_governance()
            return linked
        except Exception as e:
            self.state.log("contract_test_task_link_error", task=task.id, error=repr(e)[:200])
            return []

    def _write_run_metrics(self):
        """Persist RUN_METRICS.json/md from the durable project.json state.

        Metrics are best-effort diagnostics: they must never change task outcome
        or mask the original stop reason.
        """
        try:
            self.state.log("run_summary", llm_calls=int(getattr(self, "llm_calls", 0) or 0),
                           tasks=self.state.summary(), all_done=bool(self.state.all_done()))
            self.state.save()
            out = MET.write_run_metrics(self.state.path)
            self.state.log("run_metrics_written",
                           json=os.path.basename(out.get("json", "")),
                           md=os.path.basename(out.get("md", "")))
            self.state.save()
        except Exception as e:
            try:
                self.state.log("run_metrics_error", error=repr(e)[:200])
                self.state.save()
            except Exception:
                pass

    def plan(self):
        if self.state.tasks:
            return  # 已有任务（断点续跑）
        msgs = A.planner_messages(self.state.goal, self.ws.repo_map())
        plan = None
        reply = ""
        last_error = None
        # 规划阶段还没有任务队列可继续；当前 call 失败后发起新的独立 call。
        # 这里固定尝试 5 次，不暴露信任规则配置开关。
        for call_try in range(5):
            try:
                plan, reply = self._ask_json(msgs, self.lead_model, key="tasks", what="planner")
                break
            except ChatError as e:
                last_error = e
                self.state.log("planner_call_failed", try_no=call_try + 1, error=str(e)[:800])
                self.state.save()
                print(f"[planner] 第 {call_try + 1}/5 次调用失败；只判本次 call 失败并重新发起：{e}", flush=True)
        if plan is None and last_error is not None:
            raise ChatError(f"Planner 连续 5 个独立 call 均失败：{last_error}")
        if not plan or not isinstance(plan.get("tasks"), list) or not plan["tasks"]:
            dbg = self.ws.debug_dump("planner_FAILED.txt", reply) if getattr(self, "disk_logging", True) else "(disk logging off)"
            raise RuntimeError(
                "Planner 未返回合法规划 json（已重排重试仍失败）。\n"
                f"原始回复已存到 {os.path.join(self.ws.root, dbg)}，请打开查看模型到底返回了什么。\n"
                f"回复前 300 字：\n{reply.strip()[:300]}")
        self._ingest_contracts(plan.get("contracts"))
        self._ingest_milestones(plan.get("milestones"))
        self._ingest_planner_contract_tests(plan.get("contract_tests"))
        # P0：持久化 WORLD_SPEC（跨模块不变量），供 step0/repair 确定性注入。
        world_spec = plan.get("world_spec") or {}
        if isinstance(world_spec, dict) and world_spec.get("rules"):
            self.state.world_spec = world_spec
            self._write_world_spec_md(world_spec)
        tasks = []
        for t in plan["tasks"]:
            # 只保留 Task 认识的字段，容忍模型多塞键
            allowed = {"id", "title", "detail", "files", "deps", "acceptance",
                       "test_cmd", "contract_ids", "world_rule_ids",
                       "milestone", "bounded_context"}
            task = Task(**{k: v for k, v in t.items() if k in allowed})
            # Normalize ids to strings and preserve order.
            task.contract_ids = list(dict.fromkeys(str(x) for x in (task.contract_ids or []) if x))
            task.world_rule_ids = list(dict.fromkeys(str(x) for x in (task.world_rule_ids or []) if x))
            tasks.append(task)
        self._normalize_task_test_boundaries(tasks, source="planner")
        self._validate_contract_refs(tasks, strict=True)
        self.state.add_tasks(tasks)
        self._ensure_contract_test_tasks(reason="planner_missing_contract_tests")
        n_rules = len((self.state.world_spec or {}).get("rules", []))
        self.state.log("planned", n=len(tasks), world_rules=n_rules)
        self.state.save()
        print(f"[plan] 生成 {len(tasks)} 个任务；契约已写入 {CONTRACTS_FILE}；WORLD_SPEC 规则 {n_rules} 条")

    def _normalize_task_test_boundaries(self, tasks, *, source: str = "runtime") -> list:
        """Make every explicit pytest target constructible before scheduling.

        The planner occasionally names a test in ``test_cmd`` but omits it from
        every task's file manifest.  The coder is then forbidden to create that
        file and every attempt deterministically exits with "file not found".
        Default behavior is to repair this boundary once, before any LLM
        coding calls: attach an unowned target to the task that runs it, or add
        a dependency on the task that owns it.
        """
        tasks = list(tasks or [])
        by_id = {t.id: t for t in tasks}
        owner = {}
        for t in tasks:
            for p in t.files or []:
                owner.setdefault(str(p).replace("\\", "/"), t.id)
        repairs = []
        for t in tasks:
            own = {str(p).replace("\\", "/") for p in (t.files or [])}
            for path in RP._pytest_target_files(t.test_cmd or ""):
                producer = owner.get(path)
                if path in own:
                    continue
                if producer and producer != t.id:
                    if producer not in (t.deps or []):
                        t.deps = list(t.deps or []) + [producer]
                        repairs.append({"task": t.id, "path": path,
                                        "action": "add_dependency", "producer": producer})
                elif not producer:
                    t.files = list(t.files or []) + [path]
                    own.add(path)
                    owner[path] = t.id
                    repairs.append({"task": t.id, "path": path,
                                    "action": "claim_missing_test"})
        if repairs:
            self.state.log("task_test_boundaries_repaired", source=source,
                           repairs=repairs[:30])
        return repairs

    def _write_world_spec_md(self, world_spec: dict) -> None:
        """把 WORLD_SPEC 落一份人可读 markdown，便于审计/replay 对照（不参与注入）。"""
        try:
            lines = ["# WORLD_SPEC（跨模块不变量）\n"]
            for r in world_spec.get("rules", []):
                if not isinstance(r, dict):
                    continue
                lines.append(f"## [{r.get('id','')}] {r.get('title','')}")
                lines.append(f"- scope: {r.get('scope','')}")
                lines.append(f"- {r.get('text','')}\n")
            self.ws.write_file("WORLD_SPEC.md", "\n".join(lines))
        except Exception as e:
            print(f"  [warn] 写 WORLD_SPEC.md 失败（不影响主流程）：{e}")

    # ---- 阶段二：实现单个任务 ----
    def _precheck_syntax(self, actions) -> str:
        """对写入的 .py 做语法预检（仅编译，不导入）。返回报错汇总（空=全部通过）。
        能当场捉住“把终端命令写进 .py”、截断文件等导致的 SyntaxError。"""
        errs = []
        for a in actions:
            if a.get("type") != "write_file":
                continue
            path = a.get("path", "")
            if not path.endswith(".py"):
                continue
            try:
                compile(a.get("content", ""), path, "exec")
            except SyntaxError as e:
                errs.append(f"  - {path}: 第{e.lineno}行 语法错误：{e.msg}")
        return "\n".join(errs)

    def _precheck_test_collection(self, task: Task) -> str:
        """在模型声称 done 时检查目标测试文件至少含可收集测试，���免昂贵的 pytest exit=5 往返。"""
        # 只对 pytest 任务成立。python test_x.py 可能合法地只含顶层 assert，
        # 不能用 pytest 的 test_* 收集规则误判。
        if "pytest" not in self._test_cmd(task).lower():
            return ""
        errs = []
        # Check command targets as well as task.files.  This catches malformed
        # resumed/legacy project.json files before spawning pytest.
        for path in RP._pytest_target_files(task.test_cmd or ""):
            if not os.path.exists(os.path.join(self.ws.root, path)):
                errs.append(f"pytest 目标文件不存在: {path}（必须纳入本任务 files 或由已完成依赖产出）")
        for path in task.files or []:
            norm = path.replace("\\", "/")
            if not (norm.endswith(".py") and ("/test_" in "/" + norm or os.path.basename(norm).startswith("test_"))):
                continue
            full = os.path.join(self.ws.root, path)
            if not os.path.exists(full):
                continue
            try:
                tree = ast.parse(self.ws.read_file(path, max_bytes=200000), filename=path)
            except SyntaxError:
                continue  # 语法预检会给更精确的错误
            collectable = any(
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name.startswith("test_")
                for node in ast.walk(tree)
            )
            if not collectable:
                errs.append(f"{path} 中没有可收集的 test_* 测试函数/方法（可能误写成实现文件）")
        return "\n".join(errs)

    def _target_files_ready(self, task: Task) -> tuple[bool, str]:
        """目标文件是否已齐且测试文件可收集；用于编码循环出环判定。"""
        missing = [p for p in (task.files or [])
                   if not os.path.exists(os.path.join(self.ws.root, p))]
        if missing:
            return False, "missing:" + ",".join(missing)
        collection_err = self._precheck_test_collection(task)
        if collection_err:
            return False, collection_err
        return True, ""

    @staticmethod
    def _observation_needs_repair(observation: str) -> bool:
        """observation 是否包含需要 step>=1 继续修的错误信号。

        纯 wrote 成功、无错误时不应再开无意义 step。
        """
        if not (observation or "").strip():
            return False
        low = observation.lower()
        markers = [
            "[系统-语法预检]", "[系统-完成条件未满足]", "[系统-测试收集预检失败]",
            "[格式纠正]", "[拒绝写入]", "[error",
            "syntax error", "traceback", "failed", "exception",
            "exit=1", "exit=2", "exit=5", "[exit=1]", "[exit=2]", "[exit=5]",
            "请修正", "请立即", "尚未存在", "无法通过编译",
        ]
        if any(m.lower() in low if m.isascii() else m in observation for m in markers):
            return True
        # 仅 wrote / read 成功日志 → 不需要 repair step
        lines = [ln.strip() for ln in observation.splitlines() if ln.strip()]
        if lines and all(
            ln.startswith("wrote ") or ln.startswith("--- ") or ln.startswith("[message")
            for ln in lines
        ):
            return False
        return False

    def _frozen_interfaces_context(self, task: Task, limit: int = 6000) -> str:
        """P4：渲染与当前任务相关的已冻结接口（依赖任务产出文件的公开签名）
        供 coder 注入。关闭 interfaces、无依赖或无冻结时返回 ""（不加噪声）。"""
        if not self.interfaces:
            return ""
        fi = getattr(self.state, "frozen_interfaces", {}) or {}
        if not fi:
            return ""
        dep_ids = set(task.deps or [])
        dep_files = set()
        for t in self.state.tasks:
            if t.id in dep_ids:
                for f in (t.files or []):
                    dep_files.add(f)
        if not dep_files:
            return ""
        text = IFACE.frozen_signatures_for_files(self.state, dep_files)
        if not text:
            return ""
        return text[:limit]

    def _build_coder_messages(self, task: Task, step: int, observation: str) -> list:
        """P6：先按确定性地板构建基础消息，再交上下文经纪人做只增不减的策展。"""
        msgs = self._build_coder_messages_base(task, step, observation)
        return self._apply_broker(task, step, observation, msgs)

    def _short_digest(self, text: str, n: int = 16) -> str:
        return hashlib.sha1((text or "").encode("utf-8", errors="replace")).hexdigest()[:n]

    def _is_construction_gap_observation(self, text: str) -> bool:
        """True when the next action is deterministic construction, not more context search.

        Stress runs showed repeated DONE/manifest_pending cycles burning broker/explore
        calls without adding information.  These observations mean “write the next
        manifest file / full FILE block”, so Broker and EXPLORE are skipped.
        """
        text = text or ""
        markers = (
            "manifest_pending",
            "目标文件尚不存在",
            "目标文件不存在",
            "完成条件未满足",
            "缺少目标文件",
            "禁止 PATCH 缺失文件",
            "请输出完整 FILE",
            "下一轮将强制补第一个缺失文件",
        )
        return any(m in text for m in markers)

    def _construction_is_stalling(self, task: Task, step: int) -> bool:
        """v19 F6: a construction gap is only 'clean first construction' on early steps.

        Skipping Broker/EXPLORE is correct when the next action is simply 'write the
        next manifest file'.  But stress diagnostics show tasks still reporting a
        construction gap at step>=2 of the same attempt (T9 r4/r6, CT-C-CKPT-01a r6,
        T4/T5/T6 r7): those coder calls already happened and did not close the gap,
        so continuing to skip context is pure information starvation.  Success rate
        outranks cost, so from step 2 onward we pay for curation again.
        """
        try:
            if os.environ.get("N2A_CONSTRUCTION_GAP_SKIP_REPAIR", "0") == "1":
                return False
            return int(step or 0) >= int(os.environ.get("N2A_CONSTRUCTION_GAP_STALL_STEP", "2"))
        except Exception:
            return False

    def _is_rework_context(self, task: Task) -> bool:
        """v16 FIX: 返工/修复态判定（带 reviewer 反馈或已有失败尝试即为返工）。

        构造缺口跳过 Broker/EXPLORE 仅对"干净首次施工"安全；一旦进入返工，Coder
        必须拿到 brokered 上下文与既往教训，否则 T7/T7a/T6 这类从零构造的大文件
        每轮都被跳过（stress: broker/explore_skipped_construction_gap 各 43 次，
        集中在 T7a=34/T6=28/T7=20），Coder 永远看不到 bus/scheduler/factory 公开接口。
        设 N2A_CONSTRUCTION_GAP_SKIP_REPAIR=1 可恢复旧行为（返工也跳过），默认关闭。
        """
        if os.environ.get("N2A_CONSTRUCTION_GAP_SKIP_REPAIR", "0") == "1":
            return False
        return bool(getattr(task, "feedback", "")) or int(getattr(task, "attempts", 0) or 0) > 0

    def _infer_upstream_interface_owner(self, task: Task, output: str, finfo=None):
        """Infer whether a test failure is actually a broken frozen dependency API.

        Example from stress: T4a kept editing bus.py while the failing contract
        called MessageFactory.make(...) with the public class-style signature.
        The owner was T1, so continuing T4a only burned attempts.  This detector
        only fires for interface-shaped errors and only for frozen interfaces
        owned by direct dependencies, which keeps ordinary logic failures local.
        """
        text = output or ""
        low = text.lower()
        if not any(k in low for k in ("typeerror", "attributeerror", "nameerror", "importerror", "modulenotfounderror", "missing", "unexpected keyword")):
            return None
        dep_ids = set(task.deps or [])
        if not dep_ids:
            return None
        task_files = {str(f).replace("\\", "/") for f in (task.files or [])}
        fi = getattr(self.state, "frozen_interfaces", {}) or {}
        best = None
        for rel, entry in fi.items():
            reln = str(rel).replace("\\", "/")
            owner = (entry or {}).get("task", "")
            if not owner or owner == task.id or owner not in dep_ids or reln in task_files:
                continue
            for sym, spec in ((entry or {}).get("symbols", {}) or {}).items():
                if not sym:
                    continue
                # Only hand off on exact callable API evidence.  Earlier logic also
                # matched bare class constructor names (e.g. LogicalClock()), which
                # caused false upstream pauses for ordinary downstream behavior
                # failures.  A class name alone is too broad; a Class.method or
                # top-level function symbol in the traceback/source excerpt is strong.
                kind = (spec or {}).get("kind", "")
                if kind == "class":
                    continue
                aliases = [sym]
                if "." in sym:
                    cls, meth = sym.rsplit(".", 1)
                    aliases.append(f"{cls}.{meth}")
                if any(a and a in text for a in aliases):
                    return {"owner": owner, "symbol": sym, "path": reln, "reason": "callable_symbol_in_failure"}
        return best

    def _pause_for_upstream_interface_failure(self, task: Task, output: str, finfo=None) -> bool:
        hit = self._infer_upstream_interface_owner(task, output, finfo=finfo)
        if not hit:
            return False
        owner = self.state.get(hit.get("owner", ""))
        if owner is None or owner.id == task.id:
            return False
        note = (f"[等待上游接口修复] 测试失败指向依赖冻结接口 {hit.get('symbol')} "
                f"({hit.get('path')})，应先由 {owner.id} 修复/重新冻结；当前任务暂停，避免在下游反复烧 attempts。")
        if owner.status == STATUS_DONE:
            owner.status = STATUS_REWORK
        if task.id not in (owner.reopened_by or []):
            owner.reopened_by = list(owner.reopened_by or []) + [task.id]
        owner_note = (f"[下游接口失败指向本任务公开接口] 下游 {task.id} 的失败命中 {hit.get('symbol')} "
                      f"({hit.get('path')})；请修复本任务产物并重新冻结接口。原始摘要："
                      + self._clip_text(output or "", 900, head=250))
        owner.feedback = (owner.feedback + "\n" + owner_note) if owner.feedback else owner_note
        task.status = STATUS_REWORK
        task.feedback = note
        self.state.log("auto_upstream_interface_paused", task=task.id, owner=owner.id,
                       symbol=hit.get("symbol", ""), path=hit.get("path", ""),
                       reason=hit.get("reason", ""))
        self._regenerate_governance_artifacts(self.control_ws, reason="auto_upstream_interface_failure")
        self.state.save()
        return True

    def _broker_failure_info(self, task: Task, observation: str):
        """Best-effort FailureInfo for candidate-menu required IDs.

        This mirrors _failure_context but is deliberately side-effect-free: the
        menu builder needs failure.kind / implicated paths to mark required
        candidates before the Broker runs. Any parser issue simply means the
        menu is built without failure-specific required items.
        """
        text = observation or task.feedback or ""
        if not text:
            return None
        try:
            return FC.classify_output(1, self._test_cmd(task), text,
                                      task_files=list(task.files or []),
                                      dependency_files=self._dep_files(task))
        except Exception:
            return None

    def _apply_broker(self, task: Task, step: int, observation: str, msgs: list) -> list:
        if not self.broker:
            return msgs
        # 控成本：仅在修复步（step>=1）或带反馈时策展；step0 首次实现走地板即可。
        if step < 1 and not task.feedback:
            return msgs
        if self._is_construction_gap_observation(observation or task.feedback or "") \
                and not self._is_rework_context(task) and not self._construction_is_stalling(task, step):
            self.state.log("broker_skipped_construction_gap", task=task.id, step=step)
            return msgs
        with self._io_lock:
            if self.llm_calls >= self.max_llm_calls:
                return msgs
        try:
            finfo = self._broker_failure_info(task, observation)
            menu = self._broker_menu(task, step, observation, finfo=finfo)
            floor_ids = CI.deterministic_floor(task, self.state, self.ws,
                                               failure=finfo,
                                               graph=getattr(self.state, "impact_graph", {}) or {},
                                               menu=menu)
            required_ids = CI.required_context_ids(finfo, menu)
            optional = [m for m in menu if not m.get("floor") and not m.get("required")]
            # Required non-floor items do not need a broker call; inject them directly.
            if not optional and not required_ids:
                return msgs
            stage = "repair" if step >= 1 else "initial"
            res = None
            if optional:
                failure_kind = (getattr(finfo, "kind", "") if finfo else "")
                cache_key = None
                if self.broker_cache:
                    menu_ids = ",".join(str(m.get("id", "")) for m in menu)
                    obs_digest = self._short_digest((observation or task.feedback or "")[-2500:])
                    # Include menu payload digest so upstream code/interface changes cannot reuse
                    # a stale context-selection result for the same task/failure text.
                    menu_payload = "\n".join(str(m.get("id", "")) + ":" + str(m.get("body") or m.get("payload") or m.get("summary") or "")[:4000] for m in menu)
                    # v18: 加入 attempts 分桶。压测 round_002 T4R2 在 attempts=7/blocked 下连续 9 次
                    #      broker_cache_hit，反复复用同一份不足的上下文 -> 永远学不会。
                    #      分桶后，每升一档返工就重新请 broker 选上下文（成本可控，成功率优先）。
                    # v19 F5: the v18 bucket saturated at min(attempts,3), so attempts
                    # 3..7 -- precisely the pathological range -- shared one cached
                    # selection (round_001 CT-C-CKPT-01a: 12 cache hits / 10 identical
                    # coder prompts).  Bucket on the raw attempt count and on the repair
                    # memory digest so every new lesson forces a fresh curation.
                    attempt_bucket = int(getattr(task, "attempts", 0) or 0)
                    try:
                        notes_digest = self._short_digest(repr(getattr(task, "repair_notes", None) or []))
                    except Exception:
                        notes_digest = ""
                    cache_key = (task.id, stage, failure_kind, obs_digest, self._short_digest(menu_ids), self._short_digest(menu_payload), attempt_bucket, notes_digest)
                    with self._broker_cache_lock:
                        res = self._broker_cache.get(cache_key)
                    if res is not None:
                        self.state.log("broker_cache_hit", task=task.id, stage=stage, failure_kind=failure_kind)
                if res is None:
                    res = CB.curate(self._ask_json, self.reviewer_model, task=task, stage=stage,
                                    failure_kind=failure_kind,
                                    menu=menu, floor_ids=floor_ids,
                                    required_ids=required_ids,
                                    logger=lambda ev, **kw: self.state.log(ev, **kw))
                    if cache_key is not None:
                        with self._broker_cache_lock:
                            self._broker_cache[cache_key] = res
            chosen = CB.final_include(menu, floor_ids, required_ids, res)
            extra = [m for m in chosen if not m.get("floor")]
            block = CB.render_focus_block(res, extra)
            if not block:
                return msgs
            self.state.log("context_menu_applied", task=task.id,
                           menu=len(menu), floor=len(floor_ids),
                           required=len(required_ids), extra=len(extra),
                           failure_kind=(getattr(finfo, "kind", "") if finfo else ""))
            insert_at = 1 if msgs and msgs[0].get("role") == "system" else 0
            return msgs[:insert_at] + [{"role": "user", "content": block}] + msgs[insert_at:]
        except Exception as e:
            self.state.log("broker_apply_error", task=task.id, error=repr(e)[:200])
            return msgs

    def _broker_menu(self, task: Task, step: int, observation: str, finfo=None) -> list:
        """P1+ closed candidate menu for Broker / future EXPLORE actions.

        The menu is now owned by context_index.build_candidate_menu(): each item
        has a stable ID, kind, summary and payload. Broker may only add IDs from
        this closed set, while deterministic_floor/required_context_ids protect
        the non-negotiable context.
        """
        try:
            graph = getattr(self.state, "impact_graph", {}) or {}
            menu = CI.build_candidate_menu(task, self.state, self.ws,
                                           failure=finfo, graph=graph)
            self.state.log("context_menu_built", task=task.id, items=len(menu),
                           floor=len([m for m in menu if m.get("floor")]),
                           required=len([m for m in menu if m.get("required")]),
                           failure_kind=(getattr(finfo, "kind", "") if finfo else ""))
            return menu
        except Exception as e:
            self.state.log("context_menu_error", task=task.id, error=repr(e)[:200])
            # Fallback to the old minimal broker menu, preserving runtime safety.
            menu = []
            for path in self._dep_files(task):
                dbody = self.ws.read_file(path, max_bytes=16000)
                if isinstance(dbody, str) and not dbody.startswith("[not found]") and dbody.strip():
                    payload = f"--- {path} (依赖实现全文) ---\n{dbody}"
                    menu.append({"id": f"body:{path}", "kind": "dep_body",
                                 "title": f"依赖实现全文 {path}", "floor": False,
                                 "size": len(payload), "tokens_est": max(1, len(payload)//4),
                                 "body": payload, "payload": payload})
            return menu
    def _explore_menu_text(self, menu: list, limit: int = 9000) -> str:
        """Compact candidate menu for EXPLORE.  No payload bodies here; the coder
        can pull payloads through request_context(ids)."""
        lines, used = [], 0
        for m in menu or []:
            tag = "floor" if m.get("floor") else ("required" if m.get("required") else "optional")
            line = (f"- {m.get('id')} [{tag}/{m.get('kind','')}] "
                    f"{m.get('title','')} :: {m.get('summary','')}")
            if used + len(line) > limit:
                lines.append("...(candidate menu truncated)")
                break
            lines.append(line)
            used += len(line) + 1
        return "\n".join(lines)

    def _maybe_explore(self, task: Task, step: int, observation: str, finfo=None) -> str:
        """Limited read-only pull stage before WRITE/REPAIR.

        EXPLORE is intentionally conservative: it only runs on repair/reviewer
        rework (step>=1 or task.feedback), never on clean first implementation.
        Each round accepts exactly one JSON action and dispatches through
        tools.execute_explore_actions, which denies write/run/done/message.
        """
        if not self.explore:
            return ""
        if step < 1 and not task.feedback:
            return ""
        if self._is_construction_gap_observation(observation or task.feedback or "") \
                and not self._is_rework_context(task) and not self._construction_is_stalling(task, step):
            self.state.log("explore_skipped_construction_gap", task=task.id, step=step)
            return ""
        rounds = max(0, int(getattr(self, "explore_rounds", 1)))
        if rounds <= 0:
            return ""
        try:
            menu = self._broker_menu(task, step, observation, finfo=finfo)
        except Exception:
            menu = []
        if not menu:
            return ""
        observations = []
        current_obs = observation or task.feedback or ""
        for n in range(rounds):
            with self._io_lock:
                if self.llm_calls >= self.max_llm_calls:
                    break
            msgs = A.coder_explore_messages(
                task, self._explore_menu_text(menu),
                observation=(current_obs[-5000:] if current_obs else ""),
                remaining=rounds - n,
            )
            reply = self._call(msgs, self.lead_model, tag=f"explore:{task.id}:round{n}")
            actions = T.parse_actions(reply)
            # FILE/PATCH output in EXPLORE is a protocol violation, not a salvage target.
            if not actions and (re.search(r"(?im)^\s*FILE\s*:", reply or "") or C.looks_like_patch(reply)):
                obs = "[explore-denied] EXPLORE 阶段禁止输出 FILE/PATCH；若信息足够请输出 {\"type\":\"ready_to_write\"}。"
                self.state.log("explore_denied", task=task.id, round=n, reason="file_or_patch")
                observations.append(obs)
                current_obs = obs
                continue
            res = T.execute_explore_actions(self.ws, actions, menu=menu)
            self.state.log("explore_action", task=task.id, round=n,
                           ok=res.ok, done=res.done,
                           action=(actions[0].get("type") if len(actions) == 1 else "invalid"))
            if res.done:
                self.state.log("explore_ready", task=task.id, round=n)
                break
            observations.append(res.observation)
            current_obs = res.observation
            if not res.ok:
                # Protocol errors are fed back once; repeated errors will simply
                # consume the small EXPLORE budget and fall through to WRITE.
                continue
        if len(observations) >= rounds:
            self.state.log("explore_limit_hit", task=task.id, rounds=rounds)
        if not observations:
            return ""
        block = "[EXPLORE 只读观察]\n" + "\n\n".join(observations)
        return self._clip_text(block, 9000, head=2500)

    def _build_coder_messages_base(self, task: Task, step: int, observation: str) -> list:
        """step0 走首次实现上下文；step>=1 走 observation 置顶的瘦身修复上下文。

        Reviewer 返工的 step0 仍用 coder_messages（本改动不改返工包）。
        """
        full_context = self._use_full_context(task)
        legacy = self.repair_mode == "legacy"
        # legacy 基线：不注入任何确定性地板（连 step0 的 WORLD_SPEC 也不注入），
        # 完整复现 P0 之前的上下文行为，供 A/B 对照。
        world_rules = "" if legacy else self._world_rules(task)
        if step >= 1:
            # P0 修复步确定性地板：失败摘要置顶，随后 WORLD_SPEC/契约/依赖签名/目标文件。
            obs = observation if full_context else self._compact_observation(observation, limit=3500)
            dump = self._task_context(task, max_bytes=60000 if full_context else 28000)
            fb = ""
            if task.feedback:
                fb = task.feedback if full_context else self._clip_text(task.feedback, 2200, head=700)
            if legacy:
                # A 组基线：只带目标文件 + 失败摘要 + 反馈（P0 之前的 repair）。
                return A.coder_repair_messages(task, obs, dump, feedback=fb)
            # P1：classifier 模式下用失败摘要/反馈驱动“定向上下文”（空则不发）。
            fctx = self._failure_context(obs or fb or task.feedback, task)
            fro = self._frozen_interfaces_context(task)
            # v19 F2: never hand out the PATCH protocol when the round's target file
            # does not exist yet.  Stress round_002 turn 28 (coder:T6:step1) shows the
            # system prompt demanding "只输出局部补丁" while the single-file block
            # demanded a full FILE block; the coder produced an empty-SEARCH pseudo
            # patch that only the converter model could rescue (coder_convert x19).
            _missing_target = False
            try:
                _tf = self._current_write_target(task, observation)
                _missing_target = bool(_tf) and self._path_missing(_tf)
            except Exception:
                _missing_target = False
            if self.changeset_repair and not _missing_target:
                # P2：同样的上下文地板，但让 Coder 输出局部补丁而非整文件重吐。
                return A.coder_changeset_repair_messages(
                    task, obs, dump, feedback=fb,
                    world_rules=world_rules,
                    contracts=self._task_contracts(task),
                    dep_signatures=self._dep_signatures(task),
                    failure_context=fctx,
                    frozen_interfaces=fro,
                )
            return A.coder_repair_messages(
                task, obs, dump, feedback=fb,
                world_rules=world_rules,
                contracts=self._task_contracts(task),
                dep_signatures=self._dep_signatures(task),
                failure_context=fctx,
                frozen_interfaces=fro,
            )

        original_feedback = task.feedback
        # P1：step0 若带着上一轮测试失败反馈进入（返工循环），也做失败定向上下文。
        fctx = self._failure_context(original_feedback, task)
        if task.feedback and not full_context:
            task.feedback = self._clip_text(task.feedback, 2200, head=700)
        try:
            return A.coder_messages(
                self._task_goal(task), self._task_contracts(task),
                self._task_repo_map(task), task,
                observation if full_context else self._compact_observation(observation),
                relevant_files=self._task_context(
                    task,
                    max_bytes=60000 if full_context else 18000,
                ),
                world_rules=world_rules,
                failure_context=fctx,
                frozen_interfaces=self._frozen_interfaces_context(task),
            )
        finally:
            task.feedback = original_feedback

    def _precheck_paths_syntax(self, paths) -> str:
        """P2：编译磁盘上给定的 .py 文件，返回错误摘要（空串=全部 OK）。"""
        errs = []
        for p in paths or []:
            if not str(p).endswith(".py"):
                continue
            src = self.ws.read_file(p, max_bytes=2_000_000)
            if isinstance(src, str) and src.startswith("[not found]"):
                continue
            try:
                compile(src, p, "exec")
            except SyntaxError as e:
                errs.append(f"{p}:{e.lineno}: {e.msg}")
        return "; ".join(errs)

    def _try_changeset_repair(self, task: Task, reply: str, step: int, target_file: str = ""):
        """P2：尝试把 Coder 回复��作局部补丁应用（带快照回滚）。

        返回 (handled, proceed, observation)：
          handled=False -> 回复不是补丁，交回常规整文件流程；
          handled=True, proceed=True -> 补丁成功应用（可进入测试闸门）；
          handled=True, proceed=False -> 已回滚，observation 含原因，继续下一步。
        """
        if not C.looks_like_patch(reply):
            return False, False, ""
        patches = C.parse_patches(reply)
        if not patches:
            return False, False, ""
        target_paths = [fp.path for fp in patches]
        if self.single_file_write and target_file:
            bad = [p for p in target_paths if p.replace("\\", "/") != target_file.replace("\\", "/")]
            if len(set(target_paths)) != 1 or bad:
                obs = ("[单文件施工违规] 本轮只允许 PATCH 一个目标文件："
                       f"{target_file}。收到补丁文件：{target_paths}。请只给该文件的 PATCH。")
                self.state.log("single_file_patch_violation", task=task.id, step=step,
                               target=target_file, patches=target_paths)
                return True, False, obs
        before_map = {}
        for pth in target_paths:
            try:
                val = self.ws.read_file(pth, max_bytes=2_000_000)
                before_map[pth] = None if isinstance(val, str) and val.startswith("[not found]") else val
            except Exception:
                before_map[pth] = None
        snap = self.ws.snapshot(target_paths)
        result = C.apply_patches(self.ws, patches,
                                 allowed_write_paths=set(task.files or []))
        if not result.ok:
            self.ws.restore(snap)
            self.state.log("changeset_rejected", task=task.id, step=step,
                           reason=result.reason)
            print(f"  [changeset] 补丁应用失败（{result.reason}），已回滚，未改动任何文件", flush=True)
            return True, False, result.observation
        syn = self._precheck_paths_syntax(target_paths)
        if syn:
            self.ws.restore(snap)
            self.state.log("changeset_syntax_error", task=task.id, step=step)
            print("  [changeset] 补丁导致语法错误，已回滚到打补丁前", flush=True)
            return True, False, ("[changeset-语法预检] 打补丁后编译失败，已回滚：\n" + syn)
        for pth in target_paths:
            try:
                after = self.ws.read_file(pth, max_bytes=2_000_000)
                if isinstance(after, str) and after.startswith("[not found]"):
                    after = None
            except Exception:
                after = None
            self._record_write_to_changeset(task, pth, before_map.get(pth), after,
                                            source="patch", step=step, ok=True,
                                            note=result.observation)
        self.state.log("changeset_applied", task=task.id, step=step,
                       files=result.applied)
        print(f"  [changeset] 已应用 {result.applied} 个文件的局部补丁（省去整文件重吐）", flush=True)
        return True, True, result.observation

    # ---- P2：任务级事务沙箱（快照/提交/回滚） ----
    def _sandbox_paths(self, task: Task) -> list:
        """事务快照范围：本任务目标文件。依赖实现文件只读不写，不纳入，避免并发相互覆盖。"""
        paths = []
        for p in (task.files or []):
            if p and p not in paths:
                paths.append(p)
        return paths

    def _begin_task_sandbox(self, task: Task):
        if not self.task_sandbox:
            return
        try:
            with self._task_snaps_lock:
                cur = self._task_snaps.get(task.id)
                if cur is not None and getattr(cur, "status", "") == "open":
                    return  # 返工重入：保留任务开始前的原始快照，最终 blocked 才回到干净���点
                cs = C.begin_task_changeset(self.ws, task.id, self._sandbox_paths(task))
                self._task_snaps[task.id] = cs
                task.changeset_id = getattr(cs, "id", "")
            self._record_changeset(cs)
            self.state.log("task_changeset_begin", task=task.id, changeset=getattr(cs, "id", ""),
                           files=len(cs.paths), manifest=len(getattr(cs, "manifest", []) or []))
        except Exception as e:
            self.state.log("task_changeset_begin_error", task=task.id, error=repr(e)[:200])

    def _commit_task_sandbox(self, task: Task):
        if not self.task_sandbox:
            return
        try:
            with self._task_snaps_lock:
                cs = self._task_snaps.pop(task.id, None)
            if cs is None:
                return
            C.commit_task_changeset(cs)
            self._record_changeset(cs)
            self.state.log("task_changeset_commit", task=task.id, changeset=getattr(cs, "id", ""),
                           files=len(cs.paths), writes=len(getattr(cs, "writes", []) or []),
                           tests=len(getattr(cs, "tests_run", []) or []))
        except Exception as e:
            self.state.log("task_changeset_commit_error", task=task.id, error=repr(e)[:200])

    def _rollback_task_sandbox(self, task: Task, reason: str = "blocked"):
        if not self.task_sandbox:
            return
        try:
            with self._task_snaps_lock:
                cs = self._task_snaps.pop(task.id, None)
            if cs is None:
                return
            did = C.rollback_task_changeset(self.ws, cs, reason=reason)
            self._record_changeset(cs)
            self.state.log("task_changeset_rollback", task=task.id, changeset=getattr(cs, "id", ""),
                           rolled_back=bool(did), files=len(cs.paths), reason=reason,
                           writes=len(getattr(cs, "writes", []) or []),
                           tests=len(getattr(cs, "tests_run", []) or []))
            if did:
                print(f"  [sandbox] {task.id} 最终未通过（{reason}），已回滚其对 workspace 的改动，避免污染下游", flush=True)
        except Exception as e:
            self.state.log("task_changeset_rollback_error", task=task.id, error=repr(e)[:200])

    def _record_changeset(self, cs):
        """Persist ChangeSet metadata into project.json.

        Store by stable changeset id and keep a small _by_task index for resume /
        diagnostics.  Backward readers that expected task_id keys can use
        _by_task[task_id] -> changeset_id.
        """
        try:
            if cs is None:
                return
            if getattr(self.state, "changesets", None) is None:
                self.state.changesets = {}
            if isinstance(self.state.changesets, dict):
                cid = getattr(cs, "id", "") or getattr(cs, "task_id", "")
                self.state.changesets[cid] = cs.to_meta()
                by_task = self.state.changesets.setdefault("_by_task", {})
                if isinstance(by_task, dict):
                    by_task[getattr(cs, "task_id", "")] = cid
        except Exception:
            pass

    def _current_task_changeset(self, task: Task):
        if not self.task_sandbox:
            return None
        try:
            with self._task_snaps_lock:
                return self._task_snaps.get(task.id)
        except Exception:
            return None

    def _record_write_to_changeset(self, task: Task, path: str, before: str,
                                   after: str, source: str, step: int = None,
                                   ok: bool = True, note: str = ""):
        cs = self._current_task_changeset(task)
        if cs is None:
            return
        try:
            C.record_changeset_write(cs, path, before=before, after=after,
                                     source=source, step=step, ok=ok, note=note)
            self._record_changeset(cs)
        except Exception as e:
            try:
                self.state.log("changeset_write_record_error", task=task.id,
                               path=path, error=repr(e)[:200])
            except Exception:
                pass

    def _snapshot_action_writes(self, actions) -> dict:
        before = {}
        for a in actions or []:
            if a.get("type") != "write_file":
                continue
            path = a.get("path")
            if not path or path in before:
                continue
            try:
                val = self.ws.read_file(path, max_bytes=2_000_000)
                before[path] = None if isinstance(val, str) and val.startswith("[not found]") else val
            except Exception:
                before[path] = None
        return before

    def _record_action_writes(self, task: Task, actions, before: dict, step: int, res=None):
        for a in actions or []:
            if a.get("type") != "write_file":
                continue
            path = a.get("path")
            if not path:
                continue
            try:
                after = self.ws.read_file(path, max_bytes=2_000_000)
                if isinstance(after, str) and after.startswith("[not found]"):
                    after = None
            except Exception:
                after = None
            note = (getattr(res, "observation", "") or "")[-300:] if res is not None else ""
            self._record_write_to_changeset(task, path, before.get(path), after,
                                            source="file_protocol", step=step,
                                            ok=bool(getattr(res, "ok", True)), note=note)

    def _record_gate_to_changeset(self, task: Task, gate=None, code: int = 0, out: str = ""):
        cs = self._current_task_changeset(task)
        if cs is None:
            return
        try:
            if gate is not None:
                C.record_changeset_tests(cs, gate=gate)
            else:
                C.record_changeset_tests(cs, level="L1", exit_code=code,
                                         command=self._test_cmd(task), output_tail=out or "")
            self._record_changeset(cs)
        except Exception as e:
            try:
                self.state.log("changeset_test_record_error", task=task.id, error=repr(e)[:200])
            except Exception:
                pass

    def _current_write_target(self, task: Task, observation: str = "") -> str:
        """Pick the single file this WRITE/REPAIR round may modify."""
        if not self.single_file_write:
            return ""
        cs = self._current_task_changeset(task)
        if cs is not None:
            nxt = C.next_manifest_file(cs, task_files=list(task.files or []))
            if nxt:
                return nxt
        # If all manifest files already exist but we are repairing a failure,
        # target the implicated task file when classifier can identify one.
        try:
            if observation:
                finfo = FC.classify_output(1, self._test_cmd(task), observation,
                                           task_files=list(task.files or []),
                                           dependency_files=self._dep_files(task))
                task_files = {p.replace("\\", "/") for p in (task.files or [])}
                for p in getattr(finfo, "implicated_paths", []) or []:
                    pp = str(p).replace("\\", "/")
                    if pp in task_files:
                        return pp
        except Exception:
            pass
        # Prefer missing target files, then fall back to first task file.
        for p in task.files or []:
            try:
                body = self.ws.read_file(p, max_bytes=1)
                if isinstance(body, str) and body.startswith("[not found]"):
                    return p
            except Exception:
                return p
        return (task.files or [""])[0] if getattr(task, "files", None) else ""

    def _append_single_file_instruction(self, msgs: list, task: Task, target_file: str) -> list:
        if not self.single_file_write or not target_file:
            return msgs
        cs = self._current_task_changeset(task)
        manifest_lines = []
        if cs is not None:
            for row in sorted(getattr(cs, "manifest", []) or [], key=lambda r: int(r.get("order") or 0)):
                manifest_lines.append(f"{row.get('order')}. {row.get('path')} [{row.get('status')}]")
        missing_note = ""
        if self._path_missing(target_file):
            missing_note = (f"\n[目标文件不存在] 本轮必须输出完整 FILE: {target_file} 代码块；"
                            "禁止 PATCH 缺失文件，禁止只回复 done。")
        body = ("[单文件施工约束 / ChangeSet Manifest]\n"
                f"本轮只能输出这个目标文件：{target_file}\n"
                "禁止输出其他 FILE；禁止一次输出多个文件；禁止修改非目标文件。\n"
                "如果本轮是 PATCH 修复，也只能 PATCH 这个目标文件。\n"
                "所有 manifest 文件会逐个写完后才统一运行测试。"
                + missing_note + "\n"
                + ("\n当前 manifest：\n" + "\n".join(manifest_lines[:30]) if manifest_lines else ""))
        insert_at = 1 if msgs and msgs[0].get("role") == "system" else 0
        return msgs[:insert_at] + [{"role": "user", "content": body}] + msgs[insert_at:]

    def _enforce_single_file_actions(self, task: Task, actions, target_file: str, step: int):
        """Reject WRITE protocol violations instead of silently accepting multi-file output."""
        if not self.single_file_write or not target_file:
            return True, actions, ""
        writes = [a for a in (actions or []) if a.get("type") == "write_file"]
        if not writes:
            return True, actions, ""
        bad = [a.get("path") for a in writes if (a.get("path") or "").replace("\\", "/") != target_file.replace("\\", "/")]
        if len(writes) != 1 or bad:
            try:
                cs = self._current_task_changeset(task)
                if cs is not None:
                    C.mark_manifest_status(cs, target_file, "retry")
                    self._record_changeset(cs)
            except Exception:
                pass
            obs = ("[单文件施工违规] 本轮只允许输出一个目标文件："
                   f"{target_file}。收到 {len(writes)} 个 write_file，越界文件：{bad or '无'}。"
                   "请重新只输出该目标文件的完整 FILE 块；不要输出其他文件。")
            self.state.log("single_file_violation", task=task.id, step=step,
                           target=target_file, writes=[a.get("path") for a in writes], bad=bad)
            return False, actions, obs
        return True, actions, ""

    def _single_file_done_allowed(self, task: Task) -> bool:
        """Whether all manifest files have been written and final gate may run."""
        if not self.single_file_write:
            return True
        cs = self._current_task_changeset(task)
        if cs is not None:
            return C.manifest_all_written(cs, task_files=list(task.files or []))
        # Fallback when sandbox is off: require every task file to exist.
        for p in task.files or []:
            body = self.ws.read_file(p, max_bytes=1)
            if isinstance(body, str) and body.startswith("[not found]"):
                return False
        return True

    def _work_task(self, task: Task):
        task.status = STATUS_DOING
        self.state.save()
        self._begin_task_sandbox(task)
        observation = ""
        empty_streak = 0
        for step in range(self.max_steps_per_task):
            # step0：按任务切 goal/contracts；step>=1：repair 瘦身（observation 置顶）。
            # 连续失败达到阈值后自动扩大上下文；也可用 N2A_PROMPT_FULL=1 强制完整。
            target_file = self._current_write_target(task, observation)
            finfo_for_explore = self._broker_failure_info(task, observation)
            explore_obs = self._maybe_explore(task, step, observation, finfo=finfo_for_explore)
            msgs = self._build_coder_messages(task, step, observation)
            if explore_obs:
                observation = (observation + "\n\n" + explore_obs).strip() if observation else explore_obs
                msgs = self._build_coder_messages(task, step, observation)
            msgs = self._append_single_file_instruction(msgs, task, target_file)
            reply = self._call(msgs, self.lead_model, tag=f"coder:{task.id}:step{step}")
            # P4：受控接口变更申请优先于任何落盘/补丁处理。coder 若判定必须改动某个
            # 已冻结接口，应提交 interface_change_request 而非静默破坏；此处校验、更新
            # 冻结契约并自动重开受影响的调用方任务，然后让 coder 按新签名继续实现本任务。
            if self.interfaces:
                icr = IFACE.parse_interface_change_request(reply)
                if icr:
                    outcome = IFACE.handle_interface_change_request(
                        icr, task, self.state, self.ws,
                        logger=lambda ev, **kw: self.state.log(ev, **kw))
                    self.state.log("interface_change_request", task=task.id, step=step,
                                   symbol=icr.get("symbol", ""),
                                   reopened=outcome.get("reopened", []),
                                   owner_task=outcome.get("owner_task", ""),
                                   producer_reopened=outcome.get("producer_reopened", False),
                                   ok=outcome.get("ok"))
                    # The request changed an upstream frozen interface.  Continuing
                    # the downstream task in the same attempt caused repeated
                    # T4/T6 failures; pause it and let the owner task repair first.
                    owner = outcome.get("owner_task", "")
                    if owner and owner != task.id:
                        task.status = STATUS_REWORK
                        task.feedback = ("[等待上游接口修复] " + outcome.get("observation", "")
                                         + f" 请等待 {owner} 完成后再继续当前任务。")
                        setattr(task, "_pause_for_upstream_interface", True)
                        self._regenerate_governance_artifacts(self.control_ws, reason="interface_change_request")
                        self.state.log("interface_change_paused", task=task.id, owner=owner,
                                       reopened=outcome.get("reopened", []))
                        self.state.save()
                        return
                    self._regenerate_governance_artifacts(self.control_ws, reason="interface_change_request")
                    self.state.save()
                    observation = ("[接口变更已受理] " + outcome.get("observation", "")
                                   + " 现在请按新签名实现当前任务（输出完整 FILE）。")
                    empty_streak = 0
                    continue
            if self.changeset_repair and step >= 1:
                if target_file and self._path_missing(target_file) and C.looks_like_patch(reply):
                    observation = ("[missing-file recovery] 目标文件不存在，不能使用 PATCH："
                                   f"{target_file}。请输出完整 FILE: {target_file} 代码块。")
                    self.state.log("missing_file_patch_blocked", task=task.id, step=step, target=target_file)
                    empty_streak = 0
                    continue
                handled, proceed, cs_obs = self._try_changeset_repair(task, reply, step, target_file=target_file)
                if handled:
                    observation = cs_obs
                    empty_streak = 0
                    if proceed:
                        ready, ready_err = self._target_files_ready(task)
                        manifest_ready = self._single_file_done_allowed(task)
                        if ready and not manifest_ready:
                            ready = False
                            ready_err = "manifest_pending: ChangeSet manifest 仍有未逐个写入的目标文件"
                        if ready:
                            print("  [changeset] 补丁已应用且目标就绪，进入测试闸门", flush=True)
                            self.state.log("coder_implicit_done", task=task.id, step=step)
                            break
                        observation = cs_obs + "\n\n[系统-完成条件未满足] " + ready_err
                    continue
            actions = T.parse_actions(reply)
            if not actions and looks_like_refusal(reply) and not looks_like_deliverable(reply):
                # 纯工具/身份拒答没有任何可落盘内容；再喂给 converter 通常只会得到
                # {"actions": []}，白白多烧一次调用。本轮压力测试中 converter_empty
                # 基本都来自这里，所以直接把“runner 只需要 JSON 数据”的指令回灌给 Coder。
                empty_streak += 1
                observation = (
                    "[格式纠正] 禁止讨论身份、工具或权限；立即按 FILE: 路径 + 完整代码块输出全部目标文件。"
                )
                self.state.log("coder_refusal", task=task.id, step=step)
                if empty_streak >= 2:
                    print("  [refusal] 连续工具拒答，提前结束编码轮，交给测试闸门/审查", flush=True)
                    break
                continue
            if not actions:
                # FILE 块是当前首选协议；普通 Markdown 路径代码块仍作为兼容兜底。
                salvaged = T.salvage_file_blocks(reply)
                if salvaged:
                    explicit_file_protocol = bool(re.search(r"(?im)^\s*FILE\s*:", reply or ""))
                    if explicit_file_protocol:
                        salvaged.append({"type": "done", "summary": "FILE 协议文件已接收"})
                        print(f"  [files] 已接收首选 FILE 协议的 {len(salvaged) - 1} 个文件", flush=True)
                        self.state.log("coder_file_protocol", task=task.id, step=step,
                                       files=len(salvaged) - 1)
                    else:
                        salvaged.append({"type": "done", "summary": "（兼容）从 markdown 代码块提取并落盘"})
                        print(f"  [salvage] 已从兼容 Markdown 代码块提取 {len(salvaged) - 1} 个文件", flush=True)
                        self.state.log("coder_salvage", task=task.id, step=step,
                                       files=len(salvaged) - 1)
                    actions = salvaged
            if not actions and ("```" in (reply or "") or "FILE:" in (reply or "")):
                # 最后防线：正则也抢救不出时，才花一次（快速模型）调用让转换 agent 把非协议输出转成协议。
                # v18：若回复里根本没有任何代码围栏/FILE 标记（纯文字商讨、拒绝语），
                # 转换 agent 也无米下锅，直接省掉这次调用（压测中 convert 共 94 次）。
                conv = self._call(A.converter_messages(reply), self.converter_model,
                                  tag=f"convert:{task.id}:step{step}")
                conv_actions = T.parse_actions(conv) or T.salvage_file_blocks(conv)
                n_files = sum(1 for a in conv_actions if a.get("type") == "write_file")
                if n_files:
                    if not any(a.get("type") == "done" for a in conv_actions):
                        conv_actions.append({"type": "done", "summary": "（转换 agent）已转协议并落盘"})
                    print(f"  [convert] 正则抢救失败，已用转换 agent 转出 {n_files} 个文件", flush=True)
                    self.state.log("coder_convert", task=task.id, step=step, files=n_files)
                    actions = conv_actions
            if not actions:
                empty_streak += 1
                observation = A.format_retry_observation(task, target_file)
                self.state.log("coder_no_actions", task=task.id, step=step)
                if empty_streak >= 2:
                    print("  [stop-steps] 连续多步无有效输出，提前结束编码轮，交给测试闸门/审查", flush=True)
                    break
                continue
            ok_single, actions, single_obs = self._enforce_single_file_actions(task, actions, target_file, step)
            if not ok_single:
                observation = single_obs
                empty_streak = 0
                print(f"  [single-file] {task.id} 本轮输出违反单文件约束，已拒绝��盘", flush=True)
                continue
            empty_streak = 0
            # 先编译候选内容再落盘，避免坏语法覆盖上一版可工���的文件。
            syntax_errs = self._precheck_syntax(actions)
            if syntax_errs:
                observation = ("[系统-语法预检] 以下候选文件无法通过编译，本批动作未执行，"
                               "请修正后重写（注意：不要把终端命令写进 .py ��件）：\n" + syntax_errs)
                self.state.log("coder_syntax_error", task=task.id, step=step)
                print("  [precheck] 写入文件语��错误，已回灌 coder 重写（省去一次测试+审查）", flush=True)
                continue
            # write + run + done 会与阶段三的权威测试重复。省掉 Coder 批次里的 run，
            # 写入后直接进入统一测试闸门；若没有 done，则仍执行 run 以便继续 ReAct。
            if (any(a.get("type") == "done" for a in actions)
                    and any(a.get("type") == "write_file" for a in actions)):
                actions = [a for a in actions if a.get("type") != "run"]
            # 当前任务拥有自己的目标文件，可合法完整重写；非目标文件继续防跨任务覆盖。
            before_writes = self._snapshot_action_writes(actions)
            res = T.execute_actions(self.ws, actions, allowed_write_paths=set(task.files or []))
            self._record_action_writes(task, actions, before_writes, step, res=res)
            observation = res.observation
            self.state.log("coder_step", task=task.id, step=step, done=res.done)
            wrote_any = any(a.get("type") == "write_file" for a in actions)

            def _reject_done(reason_obs: str, log_type: str, **log_kw):
                nonlocal observation
                observation = reason_obs
                self.state.log(log_type, task=task.id, step=step, **log_kw)

            # 显式 done，或「已成功写入且目标齐备、无错误信号」→ 尝试出环，避免纯 wrote 后再开 step1。
            ready, ready_err = self._target_files_ready(task)
            manifest_ready = self._single_file_done_allowed(task)
            if ready and not manifest_ready:
                ready = False
                ready_err = "manifest_pending: ChangeSet manifest 仍有未逐个写入的目标文件"
            implicit_done = (
                (not res.done)
                and wrote_any
                and res.ok
                and ready
                and not self._observation_needs_repair(res.observation)
            )
            if res.done or implicit_done:
                if not ready:
                    if ready_err.startswith("missing:"):
                        missing = ready_err.split(":", 1)[1].split(",") if ":" in ready_err else []
                        try:
                            cs = self._current_task_changeset(task)
                            if cs is not None:
                                for mp in missing:
                                    C.mark_manifest_status(cs, mp, "retry")
                                self._record_changeset(cs)
                        except Exception:
                            pass
                        _reject_done(
                            res.observation + "\n\n[系统-完成条件未满足] 以下目标文件尚不存在："
                            + ", ".join(missing)
                            + "。下一轮将强制补第一个缺失文件；请输出完整 FILE，禁止 PATCH，禁止只回复 done。",
                            "coder_done_missing_files", files=missing,
                        )
                        print(f"  [gate] done 被拒：缺少目标文件 {missing}", flush=True)
                    else:
                        _reject_done(
                            res.observation + "\n\n[系统-测试收集预检失败] " + ready_err
                            + "。请完整重写本任务测试文件后再 done。",
                            "coder_done_no_tests", error=ready_err,
                        )
                        print(f"  [gate] done 被拒：{ready_err}", flush=True)
                    continue
                if implicit_done:
                    print("  [gate] 写入成功且目标文件就绪，跳过无意义续步，交给测试闸门", flush=True)
                    self.state.log("coder_implicit_done", task=task.id, step=step)
                break
            # 未 done：仅当 observation 含错误/未完成信号时才进入 step+1 repair
            if wrote_any and res.ok and not self._observation_needs_repair(res.observation):
                # 写了但目标未齐：把缺口写进 observation，下一步 repair 补文件
                if not ready:
                    if ready_err.startswith("missing:"):
                        missing = ready_err.split(":", 1)[1].split(",")
                        try:
                            cs = self._current_task_changeset(task)
                            if cs is not None:
                                for mp in missing:
                                    C.mark_manifest_status(cs, mp, "retry")
                                self._record_changeset(cs)
                        except Exception:
                            pass
                        observation = (res.observation + "\n\n[系统-完成条件未满足] 以下目标文件尚不存在："
                                       + ", ".join(missing)
                                       + "。下一轮请输出完整 FILE 补齐第一个缺失文件；禁止 PATCH。")
                    else:
                        observation = (res.observation + "\n\n[系统-测试收集预检失败] " + ready_err
                                       + "。请完整重写本任务测试文件。")
                else:
                    # 目标已齐却未标 done、也无错误 → 直接出环
                    print("  [gate] 目标已就绪，结束编码轮", flush=True)
                    self.state.log("coder_implicit_done", task=task.id, step=step)
                    break
        self.state.save()

    # ---- 阶段三：测试闸门 + 审查 ----
    def _run_quality_gates(self, task: Task):
        """P3：跑分层质量闸门。返回 (code, out, gate)；gate=None 表示未启用。
        未启用时退回旧行为（只跑 task.test_cmd）。任何异常降级为旧行为。"""
        if not self.quality_gates:
            code, out = self.ws.run(self._test_cmd(task))
            return code, out, None
        try:
            graph = IG.build_impact_graph(
                self.ws, contracts=self.state.contracts,
                frozen_interfaces=(self.state.frozen_interfaces if self.interfaces else None))
            self.state.impact_graph = graph
            is_ms = self._should_run_l3(task)
            gate = QG.run_layered_gates(
                self.ws, task, self.state,
                changed_files=list(task.files or []),
                global_test_cmd=self.state.global_test_cmd,
                task_test_cmd=self._test_cmd(task),
                run_fn=self.ws.run, graph=graph,
                run_l2=True, is_milestone=is_ms,
                milestone_test_cmd=self._milestone_test_cmd(task),
                logger=lambda ev, **kw: self.state.log(ev, **kw),
            )
            if gate.ok:
                return 0, (gate.l1_output or ""), gate
            return (gate.exit_code or 1), (gate.output or gate.l1_output or ""), gate
        except Exception as e:
            self.state.log("quality_gates_error", task=task.id, error=repr(e)[:200])
            code, out = self.ws.run(self._test_cmd(task))
            return code, out, None

    def _should_run_l3(self, task: Task) -> bool:
        """L3 触发：本任务完成将使全部任务完成（最终验收），或为所属里程碑的最后一个任务。"""
        others = [t for t in self.state.tasks if t.id != task.id]
        if others and all(t.status == STATUS_DONE for t in others):
            return True
        ms = getattr(task, "milestone", "") or ""
        if ms:
            mates = [t for t in self.state.tasks
                     if t.id != task.id and (getattr(t, "milestone", "") or "") == ms]
            if mates and all(t.status == STATUS_DONE for t in mates):
                return True
        return False

    def _milestone_test_cmd(self, task: Task):
        """若任务所属里程碑定义了 test_cmd 则用之，否则回退全局命令。"""
        ms = getattr(task, "milestone", "") or ""
        for m in getattr(self.state, "milestones", []) or []:
            if isinstance(m, dict) and m.get("id") == ms and m.get("test_cmd"):
                return self._normalize_test_cmd(m["test_cmd"])
        return self.state.global_test_cmd

    def _dump_failure(self, task, observation, exit_code, finfo, gate=None):
        """评测回路：把一次权威失败冻结成可回放语料——当前工作区 .py
        全快照 + 失败摘要 + 归因，供 replay_bench 单步回放不同上下文策略。
        默认开启，可用 N2A_FAILURE_DUMP=0 关闭；任何异常降级为不 dump，绝不影响主流程。"""
        if os.environ.get("N2A_FAILURE_DUMP", "1") == "0":
            return
        try:
            files = {}
            root = self.ws.root
            for dp, dirs, fs in os.walk(root):
                dirs[:] = [d for d in dirs
                           if d not in ("__pycache__", ".git", ".pytest_cache", ".debug", ".n2a_shadow", ".n2a")]
                for name in fs:
                    if not name.endswith(".py"):
                        continue
                    full = os.path.join(dp, name)
                    rel = os.path.relpath(full, root).replace("\\", "/")
                    try:
                        with open(full, "r", encoding="utf-8", errors="replace") as fh:
                            files[rel] = fh.read()
                    except OSError:
                        pass
            rec = {
                "id": f"{task.id}#a{task.attempts}",
                "task": task.id,
                "kind": getattr(finfo, "kind", "unknown"),
                "confidence": getattr(finfo, "confidence", ""),
                "test_cmd": task.test_cmd or "",
                "exit": exit_code,
                "attempts": task.attempts,
                "task_files": list(getattr(task, "files", []) or []),
                "deps": list(getattr(task, "deps", []) or []),
                "contract_ids": list(getattr(task, "contract_ids", []) or []),
                "world_rule_ids": list(getattr(task, "world_rule_ids", []) or []),
                "changeset_id": getattr(task, "changeset_id", ""),
                "gate": ({
                    "level": getattr(gate, "level", ""),
                    "ran_levels": list(getattr(gate, "ran_levels", []) or []),
                    "failed_nodeids": list(getattr(gate, "failed_nodeids", []) or []),
                    "regressed_nodeids": list(getattr(gate, "regressed_nodeids", []) or []),
                    "contract_failures": list(getattr(gate, "contract_failures", []) or []),
                    "impacted_files": list(getattr(gate, "impacted_files", []) or []),
                } if gate is not None else {}),
                "observation": (observation or "")[-8000:],
                "files": files,
            }
            self.control_ws.append_file("failure_dump.jsonl",
                                json.dumps(rec, ensure_ascii=False) + "\n")
        except Exception as e:
            try:
                self.state.log("failure_dump_error", task=task.id, error=repr(e)[:200])
            except Exception:
                pass

    def _review_task(self, task: Task) -> bool:
        code, out, gate = self._run_quality_gates(task)
        self._record_gate_to_changeset(task, gate=gate, code=code, out=out)
        self.state.log("tested", task=task.id, exit=code,
                       gate_level=(gate.level if gate else ""),
                       gate_levels=(gate.ran_levels if gate else []))
        # 死循环/卡死：run() 超时会杀掉整棵进程树并返回 124，这里显式记一个可观测事件，
        # 随后走下方 code != 0 分支，把「本次 attempt」判定为失败（attempts+=1，REWORK/BLOCKED）。
        if code == 124 and "[timeout after" in (out or ""):
            self.state.log("test_timeout", task=task.id, exit=code)
        # 运行器本身坏了（pytest 缺失/不在 PATH）——这不是���码问题，Coder 也修不了，直接中止避免白烧配额
        if self._looks_like_missing_pytest(code, out):
            raise RuntimeError(
                "[harness] 测试运行器不可用（pytest 未安装或不在 PATH），已中止。\n"
                f"请安装：\"{sys.executable}\" -m pip install pytest\uff0c然后重跑。\n"
                f"（测试输出）{(out or '').strip()[-300:]}")
        # 测试失败已经是确定性结论：��再浪费一次 Reviewer 调用。把完整失败摘要直接
        # 回灌给 Coder；Reviewer 只审查“测���已���但可能仍违约”的情况。
        # v19 F1: finfo must exist on BOTH branches.  When tests are green (code==0)
        # and the Reviewer rejects semantically, the replan trigger below reads finfo
        # and raised UnboundLocalError, which the shadow-workspace wrapper swallowed as
        # "shadow workspace error" -> attempts+=1 with ZERO actionable feedback.
        # 21/113 stress failure events (T6=14, T8=7) came from this single bug.
        finfo = None
        if code != 0:
            extra = ""
            if code == 5 or "no tests ran" in (out or "").lower() or "collected 0 items" in (out or "").lower():
                extra = ("\n[系统诊断] pytest 没有收集到测试。检查任务测试文件是否存在、是否被误写成实现代码，"
                         "并确保至少包含可收集的 test_* 函数或 Test* 类。请完整重写本任务测试文件。\n")
            verdict = {
                "approved": False,
                "feedback": "本地测试未通过，请根据下面的真实输出修复。\n" + extra + out[-4000:],
                "new_tasks": [],
            }
            self.state.log("review_skipped_test_failed", task=task.id, exit=code)
            # P1：确定性失败归因写入 transcript/metrics（不调 LLM，所有模式都记录，
            # 供 A/B 观测各失败类型占比；上下文注入仍仅在 classifier 模式生效）。
            try:
                finfo = FC.classify_output(code, self._test_cmd(task), out or "",
                                           task_files=list(task.files or []),
                                           dependency_files=self._dep_files(task),
                                           previously_passing_tests=list(
                                               QG.previously_passing_from_history(self.state)))
                self.state.log("failure_classified", task=task.id, kind=finfo.kind,
                               confidence=finfo.confidence,
                               paths=finfo.implicated_paths[:6],
                               symbols=finfo.implicated_symbols[:6])
                # v11：把本次失败（kind/失败用例/断言摘要）记入 task.repair_notes，
                # 供下次返工回灌，抑制反复同一改法（logic_own 长尾）。
                RM.record_failed_attempt(task, finfo.kind, out or "",
                                         nodeids=getattr(finfo, "failed_nodeids", None))
                self._dump_failure(task, out or "", code, finfo, gate=gate)
            except Exception:
                pass
            if self.interfaces and self._pause_for_upstream_interface_failure(task, out or "", finfo=finfo):
                return False
        else:
            dump = self._clip_text(self._dump_files(task.files), 26000, head=12000)
            # v18：Reviewer 也要看到自己历次的退回意见，否则会“移动球门”；返工 3 次起开启范围冻结。
            try:
                prior_rej = RM.render_repair_history(task)
            except Exception:
                prior_rej = ""
            msgs = A.reviewer_messages(self._task_goal(task, limit=3500), self._task_contracts(task, limit=6000),
                                       task, dump, self._clip_text(out, 3500, head=800), code,
                                       prior_rejections=self._clip_text(prior_rej, 1800, head=1200),
                                       scope_freeze=bool(getattr(task, "attempts", 0) >= 3))
            verdict, _ = self._ask_json(
                msgs, self.reviewer_model, key="approved",
                what=f"reviewer:{task.id}:review{task.attempts}", reformat_retries=1,
            )
            verdict = verdict or {"approved": False, "feedback": "Reviewer 两次均未给出合法裁决"}
        # 客观闸门：测试不过一律不通过，不信任模型主观判断
        approved = bool(verdict.get("approved")) and code == 0
        # ���理新增任务
        for nt in verdict.get("new_tasks", []) or []:
            try:
                new_task = Task(**nt)
                self._normalize_task_test_boundaries([new_task], source="reviewer")
                self.state.add_tasks([new_task])
            except Exception:
                pass
        # P4：处理 Reviewer 的接口/契约/重规划信号（仅记录与最小应用，不改判裁决）。
        if self.interfaces:
            if verdict.get("interface_change_required"):
                self.state.log("reviewer_interface_change_required", task=task.id,
                               note=(verdict.get("feedback") or "")[:300])
            cu = verdict.get("contract_updates") or []
            if cu:
                try:
                    if isinstance(self.state.contracts, dict):
                        raw = []
                        for i, c in enumerate(cu):
                            if isinstance(c, dict):
                                cc = dict(c)
                                cc.setdefault("id", f"REV-{task.id}-{i}")
                            else:
                                cc = {"id": f"REV-{task.id}-{i}", "text": str(c)}
                            cc.setdefault("source", "reviewer")
                            cc.setdefault("scope", "task")
                            raw.append(cc)
                        normalized, diagnostics = CM.normalize_contracts({"clauses": raw}, source="reviewer")
                        self.state.contracts.update(normalized)
                        self._write_contract_artifacts()
                        if normalized:
                            self.state.log("contract_updated", task=task.id, count=len(normalized),
                                           diagnostics=diagnostics[:20])
                            self._ensure_contract_test_tasks(reason="reviewer_contract_update")
                    else:
                        self.state.log("contract_update_skipped", task=task.id, count=len(cu))
                except Exception as e:
                    self.state.log("contract_update_error", task=task.id, error=repr(e)[:200])
            if verdict.get("replan_request"):
                self.state.log("replan_request", task=task.id,
                               note=str(verdict.get("replan_request"))[:300])
        if approved:
            task.status = STATUS_DONE
            task.feedback = ""
            task.infra_failures = 0
            self.state.log("approved", task=task.id)
            self._link_completed_contract_test_task(task)
            # P2：任务最终通过 -> 提交事务（保留磁盘实现，丢弃快照）。
            self._commit_task_sandbox(task)
            # P4：审查通过即冻结本任务的公开接口��并（重）生成 INTERFACES.md 与结构契约测试。
            # 失败不得影响主流程（已通过的任务仍算完成）。
            if self.interfaces:
                try:
                    fr = IFACE.freeze_task_interface(
                        task, self.state, self.ws,
                        logger=lambda ev, **kw: self.state.log(ev, **kw))
                    self.state.log("interface_frozen", task=task.id,
                                   files=fr.get("frozen_files", []),
                                   symbols=fr.get("public_symbols", [])[:20],
                                   contract_tests=fr.get("contract_tests", []))
                except Exception as e:
                    self.state.log("interface_freeze_error", task=task.id, error=repr(e)[:200])
        else:
            task.attempts += 1
            task.feedback = verdict.get("feedback") or ""
            task.status = STATUS_REWORK if task.attempts < self.max_attempts else STATUS_BLOCKED
            self.state.log("rejected", task=task.id, attempts=task.attempts, status=task.status)
            # v16 FIX (失败模式 A/B): reviewer 语义退回（exit==0 也会发生）同样要"记仇"。
            # 否则从零构造的 T7/T7a 每轮都是 step0 全文件重来，Coder 永远看不到
            # "你已被退回 N 次、上次的核心意见是什么"，只能重复同一错法。
            try:
                RM.record_reviewer_rejection(task, task.feedback)
            except Exception:
                pass
            # P5：Reviewer 明确要求重规划，或任务预算耗尽（即将 blocked）时，尝试局部重���划：
            # 拆分/替换边界错误的任务并展开为新子任务，避免整块工作卡死在同一个错误边界上。
            if self.replan:
                trigger = ("reviewer" if verdict.get("replan_request")
                           else ("exhausted" if task.status == STATUS_BLOCKED else None))
                # v18：格式/语法/构造缺口类失败不是“任务边界划错了”，不应触发重规划；
                # 压测中每轮 replanner 被调 6~9 次，大量是被这类失败误点燃（纯浪费调用与时间）。
                _fk = (getattr(finfo, "kind", "") if finfo else "")
                if trigger is None and task.attempts >= 2 and _fk not in ("format", "syntax", "construction", "infra"):
                    trigger = "early_failure" if code != 0 else "early_reviewer"
                if trigger and self._maybe_replan(task, trigger):
                    # 原任务已被 supersede（superseded_by 置位，调度自动跳过），职��由新子任务接管。
                    task.status = STATUS_REWORK
                    self.state.save()
                    return approved
            # P2：任务预算耗尽最终 blocked（且未被重规划接管）-> 回滚半成品，避免污染下游。
            if task.status == STATUS_BLOCKED:
                self._rollback_task_sandbox(task, reason="blocked")
        self.state.save()
        return approved

    def _replan_context(self, task: Task, limit: int = 3000) -> str:
        """为 REPLANNER 拼一小段局部上下文：最近失败/反馈 + 直接依赖任务。"""
        parts = []
        if task.feedback:
            parts.append("[最近失败/反馈]\n" + self._clip_text(task.feedback, 1800, head=1200))
        dep_ids = set(task.deps or [])
        deps = [t for t in self.state.tasks if t.id in dep_ids]
        if deps:
            parts.append("[依赖任务] " + "; ".join(f"{t.id}:{t.title}" for t in deps))
        return self._clip_text("\n\n".join(parts), limit, head=limit)

    def _maybe_replan(self, task: Task, trigger: str) -> bool:
        """P5：判断是否需要局部重规划；需要则请 LLM 提议 plan_patch，校验后确定性应用。
        返回是否已应用（应用后原任务被 supersede）。任何异常均降级为不重规划。"""
        try:
            do_it, reason = RP.should_replan(self.state, task, trigger=trigger)
            if not do_it:
                return False
            patch = None
            try:
                with self._io_lock:
                    budget_left = self.llm_calls < self.max_llm_calls
                if budget_left:
                    msgs = A.replanner_messages(task, self.state, None, self._replan_context(task))
                    verdict, _ = self._ask_json(
                        msgs, self.reviewer_model, key="plan_patch",
                        what=f"replanner_{task.id}", reformat_retries=1)
                    patch = verdict
            except Exception as e:
                self.state.log("replan_llm_error", task=task.id, error=repr(e)[:200])
                patch = None
            res = RP.apply_replan(
                patch, self.state, task, ws=self.ws, reason=reason,
                logger=lambda ev, **kw: self.state.log(ev, **kw))
            if res.get("ok"):
                print(f"  [replan] {task.id} 触发局部重规划（{reason}）：新增 {res.get('new_tasks')}"
                      f"，supersede {res.get('superseded')}", flush=True)
                self.state.save()
                return True
            return False
        except Exception as e:
            self.state.log("replan_error", task=task.id, error=repr(e)[:200])
            return False

    def _run_task(self, task) -> bool:
        """一个任务的完整生命周期：编码 -> 测试闸门 + 审查。供线程池并发调用。
        不同任务的 LLM 调用并行发出，服务端网关会自动分发并行请求。"""
        if not self.shadow_workspace:
            self._work_task(task)
            if getattr(task, "_pause_for_upstream_interface", False):
                try:
                    delattr(task, "_pause_for_upstream_interface")
                except Exception:
                    pass
                return False
            return self._review_task(task)

        # Shadow implementation: every worker thread gets a task-local workspace
        # via thread-local storage, so independent tasks can run concurrently
        # without a global self.ws swap/lock.  Control-plane logs still go to
        # control_ws; project reads/writes/tests in this thread use shadow_ws.
        main_ws = self.ws
        safe_id = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(task.id or "task"))[:80]
        shadow_root = os.path.join(main_ws.root, ".n2a_shadow", safe_id)
        base_hashes = T.workspace_file_hashes(main_ws)
        shadow_ws = T.create_shadow_workspace(main_ws, shadow_root, clean=True)
        self.state.log("shadow_workspace_begin", task=task.id,
                       files=len(base_hashes), root=os.path.relpath(shadow_root, main_ws.root))
        ok = False
        merge = None
        try:
            prev_ws = self._push_thread_workspace(shadow_ws)
            try:
                self._work_task(task)
                if getattr(task, "_pause_for_upstream_interface", False):
                    try:
                        delattr(task, "_pause_for_upstream_interface")
                    except Exception:
                        pass
                    ok = False
                else:
                    ok = self._review_task(task)
            finally:
                self._pop_thread_workspace(prev_ws)
            if ok:
                # Serialize check+copy into main workspace.  Task work/tests run
                # concurrently in shadows; only the final mainline merge needs
                # this short critical section to avoid two shadows both seeing
                # the same pre-merge hash and racing to overwrite one file.
                with self._shadow_merge_lock:
                    merge = T.merge_shadow_workspace(shadow_ws, main_ws, base_hashes)
                if not merge.get("ok"):
                    try:
                        cid = getattr(task, "changeset_id", "") or (self.state.changesets.get("_by_task", {}) or {}).get(task.id, "")
                        if cid and isinstance(self.state.changesets, dict) and isinstance(self.state.changesets.get(cid), dict):
                            C.apply_merge_artifacts_to_meta(self.state.changesets[cid], merge)
                            self.state.changesets[cid]["status"] = "merge_conflict"
                            self.state.changesets[cid]["reason"] = "shadow merge conflict: " + ", ".join(merge.get("conflicts") or [])[:500]
                            self.state.changesets[cid]["merge_conflicts"] = list(merge.get("conflicts") or [])
                    except Exception:
                        pass
                    task.status = STATUS_REWORK
                    task.feedback = ("shadow merge conflict: "
                                     + ", ".join(merge.get("conflicts") or [])[:500])
                    self.state.log("shadow_workspace_merge_conflict", task=task.id,
                                   conflicts=merge.get("conflicts", []),
                                   skipped=merge.get("skipped", []))
                    self.state.save()
                    return False
                try:
                    cid = getattr(task, "changeset_id", "") or (self.state.changesets.get("_by_task", {}) or {}).get(task.id, "")
                    if cid and isinstance(self.state.changesets, dict) and isinstance(self.state.changesets.get(cid), dict):
                        C.apply_merge_artifacts_to_meta(self.state.changesets[cid], merge)
                except Exception:
                    pass
                if any(T.is_governance_shadow_path(p) for p in (merge.get("skipped", []) or [])):
                    self._regenerate_governance_artifacts(main_ws, reason="shadow_merge_skipped")
                self.state.log("shadow_workspace_merged", task=task.id,
                               merged=merge.get("merged", []), skipped=merge.get("skipped", []))
                self.state.save()
            else:
                self.state.log("shadow_workspace_discarded", task=task.id,
                               status=getattr(task, "status", ""))
            return ok
        except Exception as e:
            self.state.log("shadow_workspace_error", task=task.id, error=repr(e)[:200])
            task.attempts += 1
            task.feedback = f"shadow workspace error: {type(e).__name__}: {e}"
            task.status = STATUS_REWORK if task.attempts < self.max_attempts else STATUS_BLOCKED
            self.state.save()
            return False
        finally:
            if os.environ.get("N2A_KEEP_SHADOW", "0") == "0":
                shutil.rmtree(shadow_root, ignore_errors=True)

    # ---- 主循环 ----
    def run(self):
        try:
            self.plan()
            self.preflight()
            k = self.max_parallel
            print(f"[parallel] 并行度={k}（无依赖任务跨账号并发；线性依赖链无法并行）", flush=True)
            with ThreadPoolExecutor(max_workers=k) as ex:
                futures = {}
                while True:
                    with self._io_lock:
                        over_budget = self.llm_calls >= self.max_llm_calls
                    if over_budget:
                        print(f"[stop] 达到 LLM 调用预算 {self.max_llm_calls}")
                        break
                    if self.state.all_done():
                        break
                    # 填满空闲槽位：原子领取尽可能多的就绪任务并发执行
                    while len(futures) < k:
                        task = self.state.claim_ready()
                        if task is None:
                            break
                        print(f"\n=== 派发任务 {task.id}: {task.title} (attempt {task.attempts}) ===", flush=True)
                        futures[ex.submit(self._run_task, task)] = task
                    if not futures:
                        # 既无在跑的，也领不到新的 -> 全完成或遭遇阻塞/环依赖
                        if not self.state.all_done():
                            blocked = [t.id for t in self.state.tasks if t.status == STATUS_BLOCKED]
                            print(f"[stop] 无就绪任务（可能有阻塞/环依赖）blocked={blocked}")
                        break
                    done, _ = wait(list(futures.keys()), return_when=FIRST_COMPLETED)
                    for fut in done:
                        task = futures.pop(fut)
                        try:
                            ok = fut.result()  # ChatError 会在此重新抛出 -> 交给外层优雅停��
                        except ChatError:
                            err = sys.exc_info()[1]
                            ok = False
                            print(f"  [任务 {task.id}] API/上游调用失败，已保存并退回队列：{err}")
                            self._mark_task_infra_error(task, err)
                        except Exception as e:
                            ok = False
                            print(f"  [任务 {task.id}] 执行异常：{e}")
                            # 任何未预期异常都不能把任务永久遗留在 doing，否则本轮无法
                            # 再领取、依赖任务也全部被锁死。记录后进入返工或最终 blocked。
                            task.attempts += 1
                            task.feedback = f"编排器执行异常：{type(e).__name__}: {e}"
                            task.status = (STATUS_REWORK if task.attempts < self.max_attempts
                                           else STATUS_BLOCKED)
                            self.state.log("task_exception", task=task.id,
                                           attempts=task.attempts, status=task.status,
                                           error=repr(e))
                            self.state.save()
                        # Windows 非 UTF-8 控制台/管道常是 GBK，emoji 会触发 UnicodeEncodeError。
                        # 这里故意用纯 ASCII 状态，避免压力测试子进程因打印符号崩溃。
                        if ok:
                            status = "PASS"
                        elif (task.feedback or "").startswith("[等待上游接口修复]"):
                            # Intentional dependency handoff, not a coding failure.  Avoid
                            # printing REWORK so stress_runner does not count this as a
                            # max-failures abort trigger.
                            status = "WAIT_UPSTREAM: " + task.feedback[:80]
                        else:
                            status = "REWORK: " + (task.feedback[:80] if task.feedback else "")
                        print(f"  -> [{task.id}] {status}")
        except ChatError as e:
            # 网络/5xx 多次重试仍失败：不再招 traceback，保存进度优雅停止。
            # 当前任务可能停在 doing，下次加载时会自动重置为 todo 并续跑。
            self.state.log("chat_error_stop", error=str(e))
            self.state.save()
            print(f"\n[stop] API 调用失败（网络/5xx，已重试多次）：{e}")
            print("       进度已保存到 project.json。等 API 恢复后直接重跑 run.py 即可从当前任务续跑（不会从头开始）。")
            print(f"\n[done] 任务板: {self.state.summary()}; LLM 调用={self.llm_calls}")
            self._write_run_metrics()
            return False
        print(f"\n[done] 任务板: {self.state.summary()}; LLM 调用={self.llm_calls}")
        self._write_run_metrics()
        return self.state.all_done()
