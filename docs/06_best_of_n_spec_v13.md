# Best-of-N 施工规范 · v13 框架集成（Test-Time Scaling / 执行验证选择） (1)

分类: 编码施工文档
备注: Best-of-N 施工规范 v13
最后编辑时间: August 20, 2026 11:00 PM

<aside>
🧭

本规范定义如何在 `multi_agent_framework_v13`（无原生 function call / 无采样参数控制的纯文本接口）之上，落地**验证驱动的 best-of-N（并行采样 + 执行验证选择）**。核心判断：框架的选择器、隔离、并发、回滚四件套已就绪，best-of-N 是**低架构风险的增量**；唯一硬约束是候选多样性（接口不响应 temperature 参数），需用异构模型 + prompt 分叉显式制造。

</aside>

## 0. 背景与判断

best-of-N 的收益不在“多采样”，而在**接近-oracle 的选择器**把已被采样出的正确解挑出来：

$\text{accuracy} \le \Pr[\text{正确解在 N 个候选中}] \times \Pr[\text{选择器能挑出它}]$

- 受限网关**不提供 function call，但支持一定配额内的并发调用** —— 这份预算花在“并行采样 + 执行验证选择”上收益最高（S* / T1）。
- v13 已有**确定性分层测试闸门（L0–L3）**，等于选择器现成，是把“无 FC”劣势反转为优势的最直接手段。

**结论：能“顺畅”加，不能“零工程量完美”加。** 障碍来自网关不响应温度参数（候选易同质化），而非框架本身。

---

## 1. 目标与非目标

### 1.1 目标

- 对**高风险任务**并行生成 N 个候选实现，用 L0–L3 闸门 + tie-breaker 选出赢家 merge，其余丢弃。
- 复用现有 shadow workspace 隔离、changeset 回滚、账号池并发、AIMD 限流。
- 引入**风险触发**与**停机准则**，把 best-of-N 成本控制在预算内。
- 全程无 function call、确定性、可 A/B 度量。

### 1.2 非目标

- 不改网关协议、不尝试发送 temperature/top_p（上游不解析）。
- 不对每个任务无脑开 N（成本不可控）。
- 不用模型自述“测试通过”当裁判（判据污染，沿用本地执行唯一权威原则）。

---

## 2. 现有底座盘点（可直接复用）

| best-of-N 所需能力 | v13 现成件 | 复用方式 |
| --- | --- | --- |
| 接近-oracle 选择器 | `quality_gates.py::run_layered_gates` → `GateResult`（`regressed_nodeids` / `contract_failures` / `passed_nodeids` / `exit_code`） | 直接作为候选排序信号 |
| 候选隔离 | `_run_task` 中 `T.create_shadow_workspace`  • `base_hashes`  • `T.merge_shadow_workspace`  • `_shadow_merge_lock` | “每任务一 shadow” 扩为 “每候选一 shadow” |
| 廉价并发 | `n2a_client.py::_AdaptiveLimiter`（信号量=账号数，AIMD）+ 网关跨账号池分发 | N 候选并发调用摊到不同账号 |
| 确定性取舍/回滚 | `changeset.py` 快照/回滚；shadow 只 merge 赢家、丢弃输家（共享 `base_hashes`，无冲突） | 赢家 merge，输家 `shadow_workspace_discarded` |
| 并行编排先例 | `ab_compare.py`（多 arm 并行 + 子进程隔离）/ `stress_runner.py` | fan-out 层设计参考 |

> 关键洞察：现有 `_run_task` 已是“1 shadow 候选 → 跑闸门 → 过了才 merge”。best-of-N 只是把 **1 → N**，再用闸门结果选赢家。**架构层面几乎不动，只需外套一层 fan-out / select。**
> 

---

## 3. 唯一硬约束：候选多样性

纯文本接口不响应采样参数，同模型同 prompt 的 N 次调用可能近乎一致 → coverage 不涨 → best-of-N 退化为“N 倍配额买同一答案”。因此**多样性必须显式工程化**：

1. **异构模型池（最有效）**：N 个候选分别用不同模型（`opus-4.8 / opus-4.7 / sonnet-5 / gpt-5.x / deepseek / glm …`）。异构模型解法分布差异 ≫ 同模型重采样。具体可用模型以实际端点配置为准。
2. **prompt 变体**：同任务给 2–3 套 skeleton / 实现顺序 / 契约措辞侧重。
3. **repair 路径分叉**：候选 A 走 P2 changeset 局部补丁，候选 B 走整文件重写（复用 `N2A_CHANGESET` 开关）。

<aside>
⚠️

**验收硬指标**：候选多样性必须可观测。记录 N 个候选产物的两两文本差异 / AST 差异；若平均相似度过高（如 >0.95），judged 为“伪 best-of-N”，该任务应告警并回退单候选，避免空烧预算。

</aside>

---

## 4. 架构设计

### 4.1 总体数据流

```
claim_ready(task)
   │
   ├─ 风险评估 risk(task)  ──低── ► 现有单候选 _run_task（不变）
   │                         └高─┐
   │                             ▼
   │                    fan-out：N 个 Candidate
   │              （异构 model / prompt 变体 / repair 分叉）
   │                             │
   │        每个 Candidate = 独立 shadow_ws + _work_task + run_layered_gates
   │                             │
   │                    收集 N 个 CandidateResult
   │                             │
   │            selector 排序（见 §4.3）→ 若打平触发 tie-breaker（§4.4）
   │                             │
   │                    winner ──► merge_shadow_workspace（复用 _shadow_merge_lock）
   │                    losers ──► 丢弃 + shadow_workspace_discarded
   ▼
_review_task(winner)
```

### 4.2 候选结构（新增 `best_of_n.py`）

```python
@dataclass
class Candidate:
    idx: int
    model: str              # 异构模型池分配
    prompt_variant: str     # skeleton/顺序/措辞变体 id
    repair_mode: str        # "changeset" | "fullfile"
    shadow_root: str

@dataclass
class CandidateResult:
    cand: Candidate
    gate: "GateResult"      # run_layered_gates 产物
    attempts: int
    llm_calls: int
    diff_hash: str          # 供多样性/去重度量
    reviewer_score: float | None = None
```

### 4.3 selector 排序键（从优到劣，字典序比较）

直接用现有 `GateResult` 结构，无需新裁判：

1. `gate.exit_code == 0 and gate.level == ""`（全部闸门通过）——**硬门槛**，未过者不参与胜出
2. `len(gate.regressed_nodeids)` 最少（回归越少越好）
3. `len(gate.contract_failures)` 最少（契约破坏越少越好）
4. L2 impacted 通过率最高（`len(passed_nodeids)` / impacted 数）
5. `attempts` 与 `llm_calls` 最少（同分选更省的候选）
6. `reviewer_score` 最高（仅在前述全平时计算，见 §4.4）

### 4.4 tie-breaker：打平时造“区分性输入”（对应 S* 短板）

当 top-2 候选在键 1–5 全平（都过 L1，且 L2 无差异），触发一次**区分性裁决**：

1. 让一个裁决 call（reviewer_model）**针对两候选的公共契约/边界，生成 1–N 个区分性测试输入**（只准调用公共接口、纯 pytest 断言、无 function call）。
2. 两候选各自在 shadow 内真实执行这批新测试。
3. 按真实执行结果裁决；仍平则退到 reviewer 打分；再平则选 `llm_calls` 最少者（确定性兜底）。

> 这是把选择器从“够用”推到“接近 oracle”的最后一步：现有闸门只用**已有**测试，tie-breaker 主动**造**能逼出分歧的测试。
> 

### 4.5 风险触发（别无脑全开 N）

`risk(task)` 命中任一即开 best-of-N，否则走单候选：

- `impact_graph` 波及面 ≥ 阈值（改动扩散广）
- 任务改动**冻结接口** / 带 `contract_ids`
- `state.test_history` 中该任务/文件**反复失败**（历史返工 ≥ 阈值）
- 里程碑收尾任务（L3 全量前的关键节点）

N 的取值随风险分档：`N ∈ {2, 3, 5}`。

### 4.6 停机准则（成本闸）

- 一旦出现“通过全部闸门 + 通过 tie-breaker 测试”的候选 → **立即停止其余未完成候选**（尽力取消 future）。
- 否则跑到 `N_max`。
- 全局仍受 `max_llm_calls` 约束；best-of-N 单任务调用数按 ×N 计入预算账，AIMD 并发需与外层 fan-out 并发相乘不超过账号安全并发。

---

## 5. 与现有模块的对接点（精确到文件/函数）

| 改动 | 文件 | 说明 |
| --- | --- | --- |
| 新增 fan-out / selector / tie-breaker | `best_of_n.py`（新文件） | `run_best_of_n(orch, task) -> bool`，返回是否成功（对齐 `_run_task` 语义） |
| `_run_task` 分流 | `orchestrator.py::_run_task` | 开头 `if self.best_of_n and self._risk(task): return best_of_n.run_best_of_n(self, task)`；否则走原逻辑 |
| 候选级 shadow | 复用 `T.create_shadow_workspace` / `merge_shadow_workspace` / `workspace_file_hashes` | 每候选独立 `shadow_root`；只对赢家 `merge`（持 `_shadow_merge_lock`） |
| 候选级闸门 | 复用 `quality_gates.run_layered_gates` | 每候选在自己 shadow 内跑，产出 `GateResult` |
| 异构模型注入 | `orchestrator._call` / `agents.py` | 候选执行时以 `candidate.model` 覆盖 `lead_model`（线程内传参，勿改全局） |
| prompt 变体 | `agents.py::coder_messages` | 增加 `variant` 形参：skeleton/顺序/措辞侧重 |
| repair 分叉 | 复用 `N2A_CHANGESET` 语义 | 候选间切换 changeset / 整文件 |
| 预算账 | `orchestrator` 的 `llm_calls` / `_io_lock` | best-of-N 每 call 照常计入；fan-out 并发受 `max_parallel` × 内层约束 |
| 事件日志 | `state.log` | 新增 `bestofn_start / candidate_done / candidate_selected / candidate_discarded / distinguishing_test` |
| 度量 | `metrics.py` / `ab_compare.py` | 新增 coverage(pass@N)、winner 来自哪个模型、候选多样性、每任务 N/停机点 |

<aside>
🔒

**并发安全**：候选并行只写各自 shadow；主线合并仍走 `_shadow_merge_lock` 串行段。N 个候选共享同一 `base_hashes`，只有赢家 merge，输家整目录丢弃 → 无 merge 冲突，语义与现有 shadow 完全一致。

</aside>

---

## 6. 关键伪代码

```python
# best_of_n.py
def run_best_of_n(orch, task) -> bool:
    n = orch._pick_n(task)                      # 依风险分档 2/3/5
    cands = orch._build_candidates(task, n)     # 异构 model + prompt 变体 + repair 分叉
    results, done_event = [], threading.Event()

    def _run_one(cand: Candidate) -> CandidateResult:
        if done_event.is_set():                 # 停机准则：已有赢家则不再起新候选
            return None
        shadow = T.create_shadow_workspace(orch.ws, cand.shadow_root, clean=True)
        prev = orch._push_thread_workspace(shadow)
        try:
            orch._work_task_with(task, model=cand.model, variant=cand.prompt_variant,
                                  repair_mode=cand.repair_mode)
            gate = QG.run_layered_gates(shadow, task, orch.state,
                                        changed_files=task.files,
                                        global_test_cmd=orch.global_test_cmd,
                                        task_test_cmd=orch._test_cmd(task),
                                        run_fn=shadow.run, graph=orch.state.impact_graph)
            r = CandidateResult(cand, gate, task.attempts, orch._task_llm_calls(task),
                                diff_hash=T.workspace_diff_hash(shadow, orch.ws))
            if gate.ok:                          # 命中即置位，触发其余候选早停
                done_event.set()
            return r
        finally:
            orch._pop_thread_workspace(prev)

    with ThreadPoolExecutor(max_workers=orch._bon_workers) as ex:
        futs = [ex.submit(_run_one, c) for c in cands]
        for f in as_completed(futs):
            r = f.result()
            if r: results.append(r)

    ranked = sorted([r for r in results if r], key=orch._selector_key)   # §4.3
    ranked = orch._tie_break(task, ranked)                               # §4.4
    if not ranked or not ranked[0].gate.ok:
        task.status = STATUS_REWORK
        return False
    winner = ranked[0]
    with orch._shadow_merge_lock:
        merge = T.merge_shadow_workspace(winner_shadow, orch.ws, base_hashes)
    orch.state.log("candidate_selected", task=task.id, model=winner.cand.model,
                   n=len(results), regressed=len(winner.gate.regressed_nodeids))
    return orch._review_task(task) if merge.get("ok") else False
```

---

## 7. 配置开关（`run.py` 顶部集中定义）

| 变量 | 默认 | 含义 |
| --- | --- | --- |
| `N2A_BEST_OF_N` | `0` | best-of-N 总开关；`0` 完全走原有单候选路径 |
| `N2A_BON_MAX` | `3` | 单任务最大候选数 N_max |
| `N2A_BON_RISK` | `impact,contract,history,milestone` | 风险触发维度（逗号分隔，可裁剪） |
| `N2A_BON_MODELS` | 空 | 候选模型池（逗号分隔）；空则退化为同模型 + prompt 变体（多样性下降，会告警） |
| `N2A_BON_WORKERS` | `min(N, 账号安全并发)` | 候选内并发；与 `max_parallel` 相乘不得超账号安全并发 |
| `N2A_BON_TIEBREAK` | `1` | 打平时是否造区分性测试 |
| `N2A_BON_MIN_DIVERSITY` | `0.05` | 候选平均差异下限；低于则告警并回退单候选 |

---

## 8. 分阶段施工计划

1. **M0 · 脚手架（不改行为）**
    - 新建 `best_of_n.py`，`N2A_BEST_OF_N=0` 默认关；`_run_task` 加分流但恒走原路径。
    - 验收：全量 smoke 与压测指标与基线**逐字不变**。
2. **M1 · 单候选等价路径**
    - `run_best_of_n` 以 N=1 复用 shadow + gate + merge，跑通与 `_run_task` 等价。
    - 验收：Golden Path smoke 通过；merge/回滚事件一致。
3. **M2 · 多候选 + selector**
    - 接异构模型池 + prompt 变体；实现 §4.3 排序与赢家 merge、输家丢弃。
    - 验收：coverage(pass@N) > pass@1；`candidate_selected` 事件完整。
4. **M3 · tie-breaker + 停机 + 风险触发**
    - 实现区分性测试裁决、早停、`risk(task)` 分档、预算账。
    - 验收：打平场景能被区分；高相似候选触发多样性告警;预算不超 `max_llm_calls`。
5. **M4 · 度量与 A/B 固化**
    - `ab_compare.py` 增加 arm 维度：best-of-N on/off；`metrics.py` 输出 coverage、winner 模型分布、每任务 N、停机点。
    - 验收：A/B 报告显示成功率/返工数显著改善且成本可接受。

---

## 9. 测试与验收

### 9.1 新增 smoke（离线，`python3` 断言，无需联网）

- `tests_smoke/test_bestofn_selector.py`：构造多个 `CandidateResult`，断言排序键 §4.3 正确（回归少者胜、契约破坏少者胜、同分选省者）。
- `tests_smoke/test_bestofn_shadow_merge.py`：N 候选共享 base_hashes，仅赢家 merge，输家目录清理，主 workspace 无残留。
- `tests_smoke/test_bestofn_tiebreak.py`：两候选 L1/L2 全平 → 造区分性测试 → 真实执行裁决出唯一赢家。
- `tests_smoke/test_bestofn_budget.py`：早停置位后不再起新候选；`llm_calls` 计入且不超预算。
- `tests_smoke/test_bestofn_diversity_guard.py`：候选相似度过高触发告警并回退单候选。

### 9.2 回归

- `N2A_BEST_OF_N=0` 时，全部既有 smoke（Golden Path / stress / success-first 等）**逐字不变**。

### 9.3 发布前命令

```bash
python3 -m py_compile *.py best_of_n.py
python3 tests_smoke/test_bestofn_selector.py
python3 tests_smoke/test_bestofn_shadow_merge.py
python3 tests_smoke/test_bestofn_tiebreak.py
python3 tests_smoke/test_bestofn_budget.py
python3 tests_smoke/test_bestofn_diversity_guard.py
python3 tests_smoke/test_golden_path_e2e.py   # 回归：行为不变
```

---

## 10. 度量指标

| 指标 | 定义 | 目的 |
| --- | --- | --- |
| `pass@N`（coverage） | N 候选中至少一个过全部闸门的任务占比 | 采样上限，验证多样性是否有效 |
| `selector_yield` | 实际胜出率 / pass@N | 选择器把 coverage 兑现成准确率的效率 |
| `winner_model_dist` | 赢家来自各模型的分布 | 指导模型池配置 |
| `avg_candidate_diversity` | 候选两两 diff/AST 平均差异 | 伪 best-of-N 告警 |
| `bon_cost_ratio` | best-of-N 任务的 llm_calls / 单候选基线 | 成本核算 |
| `rework_delta` | 开/关 best-of-N 的返工数差 | A/B 收益 |

---

## 11. 风险与回滚

| 风险 | 缓解 |
| --- | --- |
| 候选同质化（无温度） | 异构模型池优先 + prompt 分叉 + 多样性告警回退 |
| 成本膨胀（×N 调用） | 风险触发 + 停机准则 + 预算账 + `N2A_BON_MAX` |
| 选择器被弱测试骗（过拟合 L1） | tie-breaker 造区分性测试 + L2 回归/契约门 + mutation（后续） |
| 并发放大账号容量压力 | `N2A_BON_WORKERS × max_parallel ≤ 账号安全并发`；AIMD 冷却 |
| 合并竞态 | 仅赢家 merge，持 `_shadow_merge_lock`；输家整目录丢弃 |
| 整体故障 | `N2A_BEST_OF_N=0` 一键回退到 v13 原行为（M0 保证等价） |

---

## 12. 一句话总纲

> best-of-N 的杠杆不在“多采样”，而在**用真实执行结果当接近-oracle 的选择器**。v13 的分层闸门（选择器）、shadow（隔离）、账号池（并发）、changeset（回滚）四件套已就绪 —— 把 `_run_task` 从“1 shadow”扩成“N shadow + 闸门选赢家”即可。距离“完美”只差两点：**异构模型/prompt 显式造多样性**（弥补接口不响应温度参数的限制），与**打平时造区分性测试的 tie-breaker**（补 S* 短板）。
>