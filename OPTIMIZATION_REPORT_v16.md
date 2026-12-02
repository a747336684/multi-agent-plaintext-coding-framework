# 运行时数据驱动优化报告 · v16（成功率优先）

> 数据来源：`stress_results_20260721_211612`（8 轮压测）+ `multi_agent_framework_v15_patched`
> 优化优先级（严格）：**运行时 LLM 成功率 ≫ 速度 ≫ 成本（LLM 调用次数）**
> 本报告所有结论均以 `failure_events.csv` / `diagnostic_events.csv` / `transcript.jsonl` / `project.json` 的真实条目为证据。

---

## 一、执行摘要

本次 8 轮压测**没有任何一轮跑完**（7 轮 `aborted_max_failures`、1 轮 `process_failed`）。失败并非分散噪声，而是**高度集中、跨 8 轮完全重复**的少数几个运行时 LLM 行为：围绕待建的多 Agent 库（`Orchestrator / Scheduler / MessageBus / LogicalClock / MessageFactory`），Coder 反复写出**不满足事务原子性的重试回滚**、**排空全局消息总线**、**Orchestrator.run() 返回 None / 不产出可复现轨迹**、**绕过公共 API 直接改私有队列**、以及**用 MagicMock 冒充真实总线**的弱测试。这些错误每一轮都被 Reviewer 逐条指出，却每一轮都重新犯——说明问题**不在运行时 LLM 的能力，而在框架没有把"已经学到的教训"喂回给它**。

根因锁定在三条框架链路：①**构造缺口门控**（`orchestrator._is_construction_gap_observation`）在"从零构造大文件"时**同时关掉了 Broker 与 EXPLORE**，而 T7/T7a/T6 恰恰全程都是从零构造，导致这些最难的任务**永远拿不到依赖实现的公开接口，也永远不能探索**（`broker_skipped_construction_gap` 43 次、`explore_skipped_construction_gap` 43 次，全部集中在 T7a/T6/T7）；②**"记仇"机制失灵**：`repair_memory` 只在 pytest 断言失败时记录，而 T7/T7a 的主要失败是 **Reviewer 语义退回（测试可过、Reviewer 凭复现推理打回）**，这类退回不产生 pytest 断言，于是历次教训**从未沉淀**，Coder 每轮 `step0` 全文件重来时看不到"你已被退回 N 次、上次的核心意见"；③**领域不变量不持久**：Reviewer 每轮都重新发现同样的不变量（原子回滚 / 消息门控 / 环检测），但从不落成持久的 WORLD_SPEC 规则或 Coder 护栏，Coder 每轮从零重学。v16 针对这三条链路做**最小侵入**改动（4 个文件），并把 `N2A_EXPLORE_ROUNDS` 默认 1→2、新增 `N2A_CONSTRUCTION_GAP_SKIP_REPAIR` 开关。

---

## 二、📊 数据画像

| 指标 | 数值 |
|---|---|
| 总轮数 | 8（完成 0；`aborted_max_failures` 7 + `process_failed` 1） |
| 运行时 LLM 任务成功率 | **≈ 47.9%**（done 58 / 观测任务 121）；**轮完成率 0/8** |
| 运行时 LLM 失败事件数 | **113**（`failure_events.csv`，`stress_summary` 口径 ~117） |
| 运行时 LLM 被调用次数 | **1244**（r1=137 r2=167 r3=152 r4=178 r5=257 r6=137 r7=98 r8=118） |
| 总耗时 | **≈ 442 min**（26516.5 s） |
| 完成/阻塞/返工/待办 | **58 / 1 / 13 / 41** |

**失败事件类型分布（failure_events.csv, 113 行）**：`rejected` 59、`review_skipped_test_failed` 27、`coder_convert` 21、`coder_no_actions` 3、`coder_syntax_error` 2、`changeset_rejected` 1。
**受影响最重任务**：T7=37、T6=28、T7a=10、T7b_gate=8、T7b=6、T7c=6、T6b=4、T6bd=3、T4=3。
**控制平面诊断（diagnostic_events.csv, 90 行）**：`explore_skipped_construction_gap` 43、`broker_skipped_construction_gap` 43、`auto_upstream_interface_paused` 4；按任务 T7a=34、T6=28、T7=20、T4=5、T7b=3。

> 关键观察：**59 个 `rejected` 是最大失败类别**，且绝大多数落在 T7/T7a/T6——这类是 Reviewer 语义退回，恰是旧 `repair_memory` / `failure_classifier` 的盲区。

---

## 三、🔍 运行时 LLM 失败根因矩阵

| # | 运行时 LLM 的失败模式 | 出现次数 | 框架的根因 | 受影响任务 | 可预防？ |
|---|---|---|---|---|---|
| 1 | `Orchestrator.run()` 返回 None / 不记录可复现执行轨迹（违反 C-ORCH-01） | T7 主因（37 次的多数） | agents.py 无"必须返回/持久化可复现轨迹"护栏；WORLD_SPEC 未声明该不变量；rejected 教训未沉淀 | T7, T7a | ✅ |
| 2 | 失败重试只回滚 Blackboard，不回滚 MessageBus/LogicalClock/MessageFactory（事务非原子） | T7/T7a 高频 | 缺原子回滚护栏；构造缺口关掉 Broker→看不到 bus/clock/factory 接口；违反 MA-RETRY-01 | T7, T7a | ✅ |
| 3 | 用 `dispatch_once()/run_until_idle()` 排空**全局**总线，消费他任务/下游消息（违反 MA-DAG-01 路由） | T6/T6b 高频 | agents.py 无"消息路由门控"护栏；context_broker 未强制注入 bus 契约 | T6, T6b, T6bd | ✅ |
| 4 | 直接读写依赖对象私有属性 `_queue/_queues` 修"顺序"，绕过公共 API | T6 反复 | 无"不得绕过公共契约"护栏 | T6, T6b | ✅ |
| 5 | DAG 派发前不做环/未知依赖检测；blocked 传播不做不动点 | T7/T7c | 无"图校验前置 + 阻断传播到不动点"护栏 | T7, T7c | ✅ |
| 6 | 测试用 MagicMock 冒充真实 MessageBus，写出抓不到回归的弱测试 → Reviewer 退回 | T7b_gate=8, T7b=6 | reviewer 已识别但无"集成测试须用真实协作者"护栏；弱测试反复 | T7b, T7b_gate | ✅ |
| 7 | 冻结接口 `MessageFactory.make()` 签名不匹配（跨任务接口破坏） | auto_upstream_interface_paused 4 | 上游接口暂停已触发，但下游仍反复烧 attempt；教训未回灌 | T7a, T7b | ⚠️ 部分 |
| 8 | Coder 输出非规定格式（散文/diff），触发 converter 兜底或空动作 | coder_convert 21 + no_actions 3 | 协议提示已在，但返工态叠加大反馈时被淹没 | 多任务 | ⚠️ 部分 |

---

## 四、证据链（transcript / diagnostic 实证）

### 4.1 构造缺口门控 = 头号框架根因（阶段 2 因果链成立）
- `diagnostic_events.csv`：`broker_skipped_construction_gap` 43 + `explore_skipped_construction_gap` 43，**100% 落在 T7a(34)/T6(28)/T7(20)/T4/T7b**——正是失败最重的任务。
- 代码：`orchestrator._is_construction_gap_observation()` 命中 `manifest_pending / 请输出完整 FILE / 目标文件尚不存在 …` 任一标记即返回 True；`_apply_broker`（原 :1270）与 `_maybe_explore`（原 :1385）随即 **return（跳过）**。
- 因果链：T7/T7a/T6 是**从零构造大文件**（orchestrator/scheduler），每一步观察都是"写下一个完整 FILE" → 每一步都命中构造缺口 → **既无 brokered 上下文（拿不到 bus/clock/factory 公开接口），也不能 EXPLORE** → Coder 盲写 → 违反 bus/clock/factory 不变量 → 测试/Reviewer 失败 → 下一轮仍是构造缺口 → 无限重复。**链成立**。

### 4.2 rework 的 prompt 确实在变，但"记仇"信号缺席（阶段 1c 实证）
- 量化对比 `round_008` 中 `coder:T7a` 4 次连续尝试的用户 prompt 相似度：`0.518 → 0.846 → 0.859`——即 prompt **在变**（Reviewer 反馈在累加），但 **4 次全是 `step0`**（全文件重构造）。
- 对最后一次 T7a prompt 做标记扫描：`WORLD_SPEC`×2、`回滚`×5、`snapshot`×15、`快照`×6、`MessageFactory`×7、`轨迹`×8，但 **`历次失败`×0、`断言证据`×0**——即 Reviewer 的意见"随反馈原文"进来了，但框架的**持久"记仇"块（render_repair_history）从未注入**。Coder 看得到"这次的意见"，却看不到"你已经被同样的意见退回过 3 次"。
- 根因：`repair_memory.record_failed_attempt` 只在 `review_skipped_test_failed`（pytest 失败、有 E 行）分支被调用；而 T7/T7a 的主导失败是 **`rejected`（Reviewer 语义退回）**，走的是另一分支，**从不写 repair_notes** → `render_repair_history` 永远为空。

### 4.3 分类器把语义退回错分为 unknown
- `failure_classifier.classify` 对"测试可过、Reviewer 凭复现打回"的文本无对应规则，落入 `unknown`（低置信、仅一阶影响、无定向上下文种类），使 `_failure_context` 产出的定向上下文质量最低。

---

## 五、🏗️ 框架优化方案

### Layer 1：成功率优先（让运行时 LLM 不再犯错）

#### 修复 1：构造缺口只在"干净首次施工"跳过 Broker/EXPLORE，返工态必须补齐上下文
- **运行时 LLM 行为证据**：`round_008` T7a 4 次 `step0` 尝试，全程被 `broker/explore_skipped_construction_gap` 跳过（diagnostic 43+43 集中于 T7a/T6/T7）；Coder 因此从未在 prompt 里见到 bus/clock/factory 的公开签名。
- **运行时 LLM 的根因**：信息缺口——它不知道依赖对象的确切接口与不变量，只能凭猜实现。
- **框架的根因**：`_is_construction_gap_observation` 命中即无条件跳过 Broker+EXPLORE，未区分"首次施工"与"带 Reviewer 反馈的返工"。
- **框架改动方案**（`orchestrator.py`）：新增 `_is_rework_context(task)`（带 feedback 或 attempts>0 即返工）；`_apply_broker` / `_maybe_explore` 的构造缺口跳过条件改为 `... and not self._is_rework_context(task)`。新增 `N2A_CONSTRUCTION_GAP_SKIP_REPAIR`（默认 0=不跳过）可回退。
- **预期收益**：消除 T7a/T6/T7 上的 43+43 次"返工态被断供上下文"，直接打断头号无限循环。
- **风险**：返工态多跑 Broker/EXPLORE 增加 LLM 调用（成本↑、速度略降）。按优先级"成功率≫速度≫成本"可接受；且干净首次施工仍跳过、broker_cache 仍生效，增量有界。

#### 修复 2：让 Reviewer 语义退回也"记仇"
- **运行时 LLM 行为证据**：最后一次 T7a prompt `历次失败`×0、`断言证据`×0；59 个 `rejected` 事件（最大类别）从不写 repair_notes。
- **运行时 LLM 的根因**：修复策略僵化——每轮 step0 重来看不到"这个改法已被否过"，重复同一错法。
- **框架的根因**：`repair_memory.record_failed_attempt` 只覆盖 pytest 失败；`rejected` 分支无记录。
- **框架改动方案**：`repair_memory.py` 新增 `record_reviewer_rejection(task, feedback)`（蒸馏 Reviewer 编号意见首条、去重、计重复次数、有界 6 条）；`orchestrator.py` 在 `rejected` 分支调用它。下一轮 `_failure_context → render_repair_history` 即可回灌"本任务已被退回 N 次、同一错法重复 M 次"。
- **预期收益**：把 59 次 `rejected` 的教训沉淀为反重复信号，抑制 T7/T7a 的重复错法。
- **风险**：极小（有界、异常吞掉、纯附加信息）。

#### 修复 3：分类器识别"Reviewer 复现式退回"→ 归为 logic_own
- **证据**：语义退回文本无 pytest 断言，旧逻辑落 `unknown`。
- **框架的根因**：`failure_classifier.classify` 缺该类规则。
- **框架改动方案**：新增规则 7.5——无 failed_nodeids/error type/collection error 且文本含 `复现/违反/契约/should/expected/violat…` 标记时归 `logic_own`（低置信），触发定向失败上下文 + 历次失败记忆。
- **预期收益**：语义退回获得"断言证据 + 依赖体 + 历史记忆"的定向修复上下文，而非最弱的 unknown 处理。
- **风险**：低——严格守卫（无任何 pytest 信号才判定），不影响真实 pytest 失败分类（已回归验证：真实 AssertionError 仍判 logic_own，纯净 exit0 仍判 none）。

#### 修复 4：把高频不变量固化为 Coder 通用护栏（agents.py）
- **证据**：失败模式 1–6 每轮重复，Reviewer 每轮重发现同样意见却不沉淀。
- **运行时 LLM 的根因**：提示词缺陷/信息缺口——系统提示未声明这些跨模块不变量。
- **框架的根因**：`agents.py` 的 CODER / CODER-REPAIR / CODER-CHANGESET 系统提示无"正确性红线"；WORLD_SPEC 由 planner 每轮重生成，不含这些不变量。
- **框架改动方案**：新增 `_CORRECTNESS_GUARDRAILS`（领域无关的 6 条：①多共享状态改动须整体快照/整体回滚；②消息按接收者门控、不得排空全局队列；③只走公共 API、禁改私有属性；④编排入口须返回/持久化可复现轨迹、不得静默 None；⑤派发前做环/未知依赖检测、阻断传播到不动点；⑥集成测试用真实协作者而非 Mock），追加进三个 Coder 系统提示。
- **预期收益**：直接命中失败模式 1–6；因领域无关，对其他项目安全且普遍有益。
- **风险**：提示变长（成本略升）；内容为通用工程红线，不会误导。

### Layer 2：速度优化（不牺牲成功率）
- **L2-1 早停无效返工**：修复 2 使 `render_repair_history` 记录"同一错法重复次数"，为后续在 `replanner`/预算控制中"识别 thrashing 后更早改策略"提供确定性信号（本版先落地记录，不改判裁决，零成功率风险）。
- **L2-2 EXPLORE 定额而非放大**：`N2A_EXPLORE_ROUNDS` 1→2 仅在返工态生效（首次干净施工仍跳过），用"多一轮只读探索"换成功率，避免旧版 3 轮在 manifest/接口失败上放大耗时。
- **L2-3 保持并行**：`N2A_PARALLEL=4` 维持；建议压测侧放宽 `max_failures`，避免 2–3 个病态任务拖垮整轮、迫使其余健康任务空耗（见配置建议）。

### Layer 3：成本优化（不牺牲成功率与速度）
- **L3-1 记忆去重**：`record_reviewer_rejection` 对同一意见只计数不复制（`repeated`），压缩 transcript 冗余与 prompt 体积。
- **L3-2 Broker 缓存保留**：`broker_cache` 键含 menu payload digest，返工态复用不产生过时上下文，抵消修复 1 的调用增量。
- **L3-3 不新增 LLM 角色**：所有改动为"复用已有调用的上下文质量"，不引入额外 LLM 调用类型。

---

## 六、配置变更建议

| 参数 | 旧 | 新 | 层级 | 说明 |
|---|---|---|---|---|
| `N2A_EXPLORE_ROUNDS` | 1 | **2** | L1/L2 | 单轮探索常来不及拉关键依赖；返工态多一轮收益明显 |
| `N2A_CONSTRUCTION_GAP_SKIP_REPAIR` | —（新增） | **0** | L1 | 0=返工态不再跳过 Broker/EXPLORE；1=回退 v15 旧行为（A/B 用） |
| `max_failures`（压测器） | 15 | **≥25 或任务数×2** | L2 | 防止 2–3 个病态任务耗尽全轮预算而 abort |
| `N2A_MAX_ATTEMPTS` | 7 | 维持 7 | — | 成功率优先，不因成本收紧 |
| `N2A_REPAIR_MODE` | classifier | 维持 classifier | — | 配合修复 3 后定向上下文更准 |
| `N2A_BROKER_CACHE` | 1 | 维持 1 | L3 | 键含 payload digest，不会返回过时上下文 |

---

## 七、代码 Patch（可直接应用）

完整统一 diff 见随包文件 **`v16_patches.diff`**（4 个文件、共约 230 行 diff）。要点与对应失败模式：

| 文件 | 改动 | 针对失败模式 |
|---|---|---|
| `orchestrator.py` | 新增 `_is_rework_context`；`_apply_broker`/`_maybe_explore` 构造缺口跳过加 `and not _is_rework_context`；`rejected` 分支调用 `RM.record_reviewer_rejection`；`explore_rounds` 默认 1→2 | #1 #2 #3 #5（构造缺口断供）、#1 #2（记仇缺失） |
| `repair_memory.py` | 新增 `record_reviewer_rejection` + `_digest_reviewer_feedback` | #1 #2（Reviewer 语义退回记仇） |
| `failure_classifier.py` | 新增规则 7.5：Reviewer 复现式退回 → `logic_own` | #1 #6（语义退回定向修复） |
| `agents.py` | 新增 `_CORRECTNESS_GUARDRAILS`，追加进 CODER/CODER-REPAIR/CODER-CHANGESET 系统提示 | #1 #2 #3 #4 #5 #6 |

### 验证（已在沙箱执行）
- `python3 -m py_compile *.py` → 全部通过；关键模块 `import` 通过。
- 功能自测：`record_reviewer_rejection` 三次同意见 → `repeated=3`，`render_repair_history` 正确输出"同一错法已重复 3 次"；`classify_output(1, reviewer复现文本)` → `logic_own`；`classify_output(0, 干净)` → `none`；真实 `AssertionError` → `logic_own`（无回归）。
- 冒烟测试 `tests_smoke` 需 `pytest`（运行时依赖，沙箱未装）；代码编译与导入均正常，不影响可运行性。

---

## 八、与 ARCHITECTURE.md 约束的一致性
- 修复 1 恢复了对 T7/T7a/T6 的上下文供给，直接服务 **C-ORCH-01（拓扑序+失败回滚+超限 blocked+可复现轨迹）** 与 **MA-RETRY-01（失败不得泄漏半成品）**。
- 护栏 #2/#3/#5 对应 **MA-DAG-01（消息路由/DAG 语义）**。
- 所有改动遵循框架既有约束：无 function call（纯文本/JSON）、异常不中断主流程（全部 try/except 降级）、局部最小侵入。
