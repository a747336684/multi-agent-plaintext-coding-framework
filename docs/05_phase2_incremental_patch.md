# 第二阶段增量施工方案 · 优化建议（修订补丁）

<aside>
🛠️

**文档定位**：本文不是另起一套架构，而是对 [多 Agent 编码框架 · 第二阶段独立施工规范（含 Codegen）](%E5%B7%A5%E4%B8%9A%E7%BA%A7%E5%A4%9A%20Agent%20%E7%BC%96%E7%A0%81%E6%A1%86%E6%9E%B6%20%C2%B7%20%E7%AC%AC%E4%BA%8C%E9%98%B6%E6%AE%B5%E7%8B%AC%E7%AB%8B%E6%96%BD%E5%B7%A5%E8%A7%84%E8%8C%83%EF%BC%88%E5%90%AB%20Codegen%EF%BC%89%20110d03e80cc883e7b4458194d08e8da2.md) 的**修订补丁**。目标是把它从“终局能力蓝图”收成“可证伪、可停损、可增量落地”的施工路线，并补齐与基线 [多 Agent 编码框架升级指南 · 面向 LLM coder](../%E5%B7%A5%E4%B8%9A%E7%BA%A7%E5%A4%9A%20Agent%20%E7%BC%96%E7%A0%81%E6%A1%86%E6%9E%B6%E5%8D%87%E7%BA%A7%E6%8C%87%E5%8D%97%20%C2%B7%20%E9%9D%A2%E5%90%91%20LLM%20coder%2050ad03e80cc883a48c568189f08a929c.md) 未裁决的冲突。

</aside>

**适用读者**：编码 LLM / 实施者。按本文修改文档2后再开工；未按本文收敛前，不要把文档2全文当作必须一次做完的任务单。

> **一句话**：保留文档2的机制资产，重写它的**顺序、闸门、MVP 边界、协议裁决、成功定义**。
> 

---

## 0. 问题诊断摘要

文档2机制覆盖高，但作为增量施工方案有五处结构性弱点：

1. **证伪纪律缺失**：测量与实验 A/B/C 被写成附录能力，而非开工前 go/no-go 门。
2. **优先级重排过度**：源文要求“测量 → patch → 状态/契约 MVP → skeleton → 失败动作”，文档2变成“状态 → skeleton → codegen → envelope”。
3. **协议分叉未裁决**：基线保留完整 `FILE:`，源文要求默认 patch；文档2 envelope 含 patch 但未宣布迁移规则。
4. **MVP 过重**：事件回放、generator 平台、L4/mutation 等终局能力前置，编码 LLM 易空壳假完成。
5. **成功定义偏 Build**：DoD 多为“模块是否存在”，缺少运营指标（逃逸缺陷、根因距离、impacted 失败率等）。

### 0.1 修订原则

- **先证伪，后加码**：实验未出结论，禁止开重型子系统。
- **先收影响半径，再加智能**：协议门、scope 门、状态 MVP 先于 Broker/Codegen 平台。
- **与基线单点扩展，不平行重建**：能 hook 就不 rewrite；能 YAML MVP 就不上事件源平台。
- **双层完成标准**：Build DoD 只证明可运行；Operate DoD 不达标则 Phase 不算完成。
- **每 Phase 有杀死开关**：指标不改善就停，改诊断或退回上阶段，不继续堆模块。

---

## 1. 对文档2的总修改策略

| 文档2原内容 | 处理 | 修订后位置 |
| --- | --- | --- |
| INC-01 权威状态实体 | 保留概念，砍首发范围 | Phase 1 MVP：YAML/JSON + 校验；事件源/回放后置 |
| INC-02 Skeleton-first | 保留，延后到状态/契约 MVP 之后 | Phase 3 |
| INC-03 Context Capsule 增量字段 | 保留，先做字段与“缺什么补什么”规则 | Phase 1–2 薄实现 |
| INC-04 Coding Envelope | 保留并**升为协议裁决核心** | Phase 0.5 / Phase 1 最先落地之一 |
| INC-05 SemanticChangeBudget | 保留数字，补“影响半径优先”原则 | 与 envelope 同阶段强制执行 |
| INC-06 EditPlan / L-1 | 保留，中高风险任务启用 | Phase 4；低风险系统代填 |
| INC-07 Codegen 全平台 | 大幅降级为可选加速器 | Phase 5：仅 DTO/serializer/fixture/compat test |
| INC-08/09 架构门与 mutation | 静态门先上；mutation 仅高风险/milestone | Phase 3–6 分期 |
| INC-10/11 Failure policy + Exploration | 保留，提前 | Phase 2 强制动作表 |
| INC-12/13 Root cause + Rebaseline | 保留，后置 | Phase 6，且依赖可重复实验环境 |
| INC-14/15 记忆边界 + Guardian | 机械规则先上，语义审查沿用基线 | Phase 3–6 |
| INC-16 语言适配降级 | 保留为全局约束 | 全文适用，Tier C 也不得放宽安全边界 |
| INC-17 测量与实验 | **前移为 Phase 0 硬门** | 一切重建设之前 |

---

## 2. 必须先写入文档2的“硬裁决”

### 2.1 输出协议裁决（解决与基线冲突）

在文档2开篇新增一节，原文级写死：

```
协议层级（唯一合法）：
1. 探索/只读：既有 JSON 动作协议（grep/signature/request_context/...）
2. 写码：coding-action/v3
   - 已存在文件：只允许 unified diff / 自定义 patch
   - 新文件：允许 full file content
   - 禁止第三种自由格式
3. 兼容期（最多 N 个 milestone）：
   - 可接受旧 FILE: 完整文件，但必须经 adapter 转为 envelope
   - adapter 失败 = format failure，只做一次格式修复
4. 废弃：
   - 让模型同时混输出 FILE + patch + 解释
   - 无 base_revision/file hash 的裸写入
```

校验顺序固定为：

```
protocol version
→ task active
→ base_revision 匹配
→ EditPlan 已批准（若该任务需要）
→ path 在 allowed_scope
→ file base hash（旧文件）
→ diff 行数/文件数预算
→ generated ownership
→ claimed requirement/contract 存在
→ 再进入既有 ChangeSet 写入与测试
```

### 2.2 上下文扩充裁决

```
失败后禁止默认“塞更多文件”。
必须先打标签再补上下文：
- missing_contract
- missing_symbol
- missing_example
- missing_test
- missing_decision
- wrong_boundary（转 replan/exploration）
每次只追加一类，并记录是否提升单步成功率。
```

### 2.3 milestone 失败裁决

纠正文档2把 milestone fail 只导向 Rebaseline 的滑移：

```
milestone fail：
1) rollback 污染中的开放 ChangeSet
2) 跑 root-cause 候选（若工具已就绪）
3) 同时开两条补丁，而不是二选一空想：
   - plan_patch：重新切分阶段/任务边界（回 Planner/Replanner）
   - model_patch：Rebaseline 世界模型/覆盖/决策一致性
4) 未完成 plan_patch 前，不得继续原 milestone 下游任务
```

### 2.4 放弃项（源文有、文档2缺）

明确写入“禁止作为主优化方向”：

- 继续堆提示词细则指望一次对齐
- 失败就无限扩大上下文
- 增加同质 Reviewer 投票
- 测试绿直接等同 Requirement verified
- 用生成/手写 LOC 当主成功指标

---

## 3. 重排后的实施路线（替换文档2 §21）

### Phase 0 — 测量工装 + 判别实验（硬门，不可跳过）

**只做这些：**

- 仪表盘最小集：
    - 单步成功率 p
    - 失败分类分布
    - first-pass rate / mean attempts
    - rollback rate
    - impacted failure rate
    - parse/format failure rate
    - 根因距离（先人工标注也行）
- 固定回放环境：initial revision、seed、依赖 lock、测试顺序、模型参数快照
- 实验：
    - **A Oracle Context**（最关键）
    - **B Human Decomposition**
    - **C Empirical p / pⁿ 解释力**
    - D Failure-position Replay（可选但推荐）

**退出条件（满足其一主路径即可继续）：**

- A 显示 Oracle 上下文使目标失败类成功率**明显上升** → 主攻上下文/契约/装配（系统问题）
- B 显示人工细拆后稳定可完成 → 主攻任务分解与 budget（协调问题）
- A/B 都弱且局部任务仍稳定失败 → **停止大建控制系统**，先评估模型/域难度/测试是否错误
- C 显示整体失败可由 pⁿ 解释 → 强制更小步长 + 纠错结构，而不是换更长 prompt

**杀死开关：**

- 测不了 p 与失败分类，不得进入 Phase 1 以外的“架构升级”宣传性开发。

### Phase 1 — 传输层收敛 + 状态/契约 MVP

**1A 协议与预算门**

- coding-action/v3 envelope
- 旧文件 patch-only
- allowed_scope / forbidden_scope
- SemanticChangeBudget：默认 `max_files=3`, `max_diff_lines=250`，可按任务类型收紧
- 超预算只许：拆任务 / codegen或codemod / RFC
- format failure：同上下文一次纯格式修复，不混推理

**1B 权威状态 MVP（刻意做瘦）**

先不要完整事件源平台。最小可用：

```
requirements.yaml
decisions.yaml
components.yaml
contracts.yaml   # 可与基线 contracts 合并索引
state_index.json # version + ids + statuses
```

实体先支持源文字段子集：

- Requirement：id / statement / acceptance_criteria / status / component_ids / test_ids
- Decision：id / statement / rationale / alternatives_rejected / affected_component_ids / supersedes
- Component：id / responsibility / contract_ids / invariants / dependencies / owned_paths / tests
- ChangeSet 追加：claimed_requirement_ids / evidence_ids / base_revision
- Failure 追加：category / suspected_origin_ids / minimal_reproduction

硬规则先只启用 4 条：

1. LLM 输出只是 proposal，校验后才写状态
2. Requirement 无有效 Evidence 不得 `verified`
3. Decision 不可原地覆盖，只能 supersede
4. 悬空 ID 拒绝提交

**1C Contract Registry MVP**

- 先为 3–5 个核心模块手写契约
- 任务必须引用 contract_id / requirement_id
- Capsule 自动注入相关契约与禁止文件

**Phase 1 Operate DoD：**

- parse/format failure 显著下降
- 越权文件改动 ≈ 0
- type/interface mismatch 与 impacted 失败率下降
- “模型称完成但无证据”被状态层拒绝（有测试用例）

### Phase 2 — 失败分类绑定固定动作 + 只读 Exploration

把文档2 INC-10/11 提前，并改成强制表：

| 失败类型 | 禁止 | 强制动作 |
| --- | --- | --- |
| format/parse | 自由重答/扩上下文 | 一次格式修复 |
| syntax/compile/import | 塞更多无关文件 | 补精确 symbol/定义点后 LOCAL_REPAIR |
| type/interface | 让 coder 猜签名 | 加载 contract + callers；必要时 interface RFC |
| logic_own / unit | 全局重规划 | 局部实现修复 |
| contract | 为过测试而改坏契约 | 契约误解审查 / 契约修订流程 |
| impacted / regression | 在污染分支继续叠 patch | 先 rollback，再 cross-module repair 或 root-cause |
| 同类非格式失败 ×2 | 继续 WRITE | 创建只读 Exploration Task，产出带 Evidence 的 RepairPlan |
| milestone | 只修最后一个任务 | plan_patch + model_patch（见 §2.3） |

**Phase 2 Operate DoD：**

- 同错死循环次数下降
- 平均 attempts 下降
- Exploration Task 零写码（有护栏测试）
- RepairPlan 缺 evidence_id 被拒绝

### Phase 3 — Skeleton-first + 静态架构门

启用文档2 INC-02，但范围收敛：

```
Planner 完成
→ CONTRACT_DESIGN（可薄）
→ SKELETON_PLAN
→ SKELETON_GENERATE
→ SKELETON_ARCH_GATE（import/type/无环/layer）
→ PRE_IMPLEMENTATION_FREEZE
→ 既有任务执行
```

本阶段静态门（先机械后智能）：

- cycle / layer direction
- public API growth default deny
- schema compatibility（若已有 schema）
- generated ownership（若尚未 codegen，先占位规则）

**Phase 3 Operate DoD：**

- 无业务体也可 import/type-check
- 实现任务改冻结签名在写入前被拦
- 后期 import/type 失败与大规模回滚下降（对一个 3k–5k 目标做 A/B）

### Phase 4 — EditPlan + Envelope 闭环

启用 INC-06，并与 Phase 1 协议合并为闭环：

- 中高风险：先 `edit-plan/v1`，L-1 过了才写码
- 低风险机械任务：系统生成 EditPlan，不额外耗模型
- Coder 只能实现已批准 plan
- expected tests 必须追溯 claimed requirements

**Phase 4 Operate DoD：**

- 方向性错误更多死在计划期而非测试期
- 越 component / 改 generated / 未声明 public API 变更一律预拦截

### Phase 5 — 轻量 Codegen（可选加速器，不是主线平台）

仅当 Phase 0/1 数据证明机械代码占比高、手写 DTO/serdes 失败或耗时高时启用。

**首发只准 4 类：**

1. DTO / typed model
2. serializer/deserializer
3. fixture/builder
4. schema behavior / compatibility / round-trip tests

刻意不做（除非前 4 类已稳定赚到收益）：

- 完整 CRUD/router/DI/migration 框架
- 多语言 generator 生态
- 复杂 template 市场

硬约束保留文档2精华：确定重放、manifest hash、禁止手改 generated、破坏性 schema 走 RFC。

**Phase 5 Operate DoD：**

- 同输入二次生成 hash 一致
- 手改 generated 双层拒绝
- handwritten_verified_loc 下降或同等功能 attempts 下降
- codegen_ratio 进入仪表盘，但不作为唯一功勋

### Phase 6 — 归因、Rebaseline、Release 证据

在前序指标改善后，再启用：

- 最小复现 + bisect + 反事实验证（INC-12）
- milestone / N changesets / release 前 Rebaseline（INC-13）
- Requirement→Evidence release verdict
- 高风险组件定向 mutation + property tests
- Architecture Guardian 机械违规 ID 与强制动作

**Phase 6 Operate DoD：**

- 延迟缺陷能指到 confirmed origin 的比例上升
- flaky 不得 confirmed
- release 时无有效 Evidence 的 Requirement 被阻断
- escaped_defects_per_milestone 下降

---

## 4. 建议替换的“增量集成伪代码”

用下面这段替换文档2 §19 中“一上来就 skeleton/codegen”的倾向：

```python
def run_with_revised_hooks(task, state, base_flow):
    # Phase 门：未满足 Phase 0 退出条件则只允许测量与最小修复模式
    assert measurement_harness_ready(state)

    capsule = extend_context_pack_min(task, state)  # contracts/reqs/decisions/budget
    if task.needs_edit_plan:
        edit_plan = build_and_validate_edit_plan(task, capsule)
        if not edit_plan.ok:
            return reject_or_split(edit_plan)

    if task.implementation_mode == "generated":
        # 仅当 codegen MVP 已解锁
        run_codegen_mvp(task)
    else:
        envelope = ask_coder_envelope(task, edit_plan)
        validate_protocol_scope_hash_budget(envelope)
        base_flow.apply_existing_changeset_protocol(envelope)

    gate = run_gates_incremental(task, base_flow)  # L-1/static → L0-L3
    if not gate.ok:
        action = failure_policy(gate.failure_info)
        return enforce_transition(action)  # 含 rollback / exploration / replan

    run_mechanized_architecture_checks(task)
    attach_evidence_and_update_requirements(task)
    maybe_rebaseline(state)  # 仅 milestone/release/阈值触发
```

---

## 5. 文档2各 INC 的改写说明书

### 5.1 INC-01 改写要点

- 标题改为：`INC-01a State MVP` + `INC-01b Event-sourced Store（后置）`
- 首发删除硬依赖：完整 event replay 平台、全量并发乐观锁复杂实现
- 保留：实体、ID 关系、proposal 校验、verified 证据规则
- 验收先用夹具测试 5 个假完成/悬空 ID/覆盖 decision 场景

### 5.2 INC-02 改写要点

- 前置条件写明：Phase 1 契约 registry 可用
- skeleton 阶段不得偷偷引入 codegen 平台依赖
- experimental API 必须带到期 milestone

### 5.3 INC-03 改写要点

- 增加 `context_gap_kind` 字段与补齐策略
- 增加负面验收：失败后一次性追加 >K 个文件应告警/拒绝
- `expected_patch_shape` 必须来自预算或 EditPlan，不得由 coder 自扩

### 5.4 INC-04 改写要点

- 升级为“唯一写码入口”
- 写明与基线 `FILE:` 的 adapter 兼容期
- 增加 max_diff_lines / max_files 与无关路径检查的红线测试

### 5.5 INC-05 改写要点

- 补充原则句：`限制影响半径，而不是迷信文件数`
- 允许“1 文件但跨 3 个责任域”也被判超预算
- Planner 输出必须含 semantic_change / preconditions / preserved_invariants

### 5.6 INC-06 改写要点

- 默认仅 medium/high risk 强制
- L-1 增加“补精确符号”失败回流，不只 reject

### 5.7 INC-07 改写要点

- 拆成 `Codegen MVP` 与 `Codegen Platform`
- Platform 全部后置；MVP 仅 4 类产物
- Planner 集成字段保留，但 feature flag 默认关闭

### 5.8 INC-08/09 改写要点

- L0+ 静态门可早挂
- mutation 默认 milestone/release/高风险组件
- 普通 ChangeSet 全量 mutation 明确禁止

### 5.9 INC-10/11 改写要点

- 实施顺序前移到 Phase 2
- 补齐 compile/import → Symbol Index 精确补充
- milestone 走 §2.3 双补丁

### 5.10 INC-12/13 改写要点

- 依赖“可重复运行”前提清单，不满足则只输出 non_reproducible
- Rebaseline 输出必须能转任务，禁止只产报告

### 5.11 INC-17 改写要点（最重要）

- 改名为 `Phase 0 Gate`
- 每个实验给最低样本数与解释规则
- 增加“实验结果 → 允许解锁的 Phase”映射表：

| 实验结果 | 解锁 | 禁止 |
| --- | --- | --- |
| A 大幅改善 | Phase 1 上下文/契约/capsule | 先上重型 codegen |
| B 大幅改善 | Budget/拆任务/EditPlan | 先怪模型能力 |
| A/B 都无改善 | 小步验证测试/域问题/模型上限 | 继续堆 P2 平台 |
| C 符合 pⁿ | 更小步长+强制纠错结构 | 只换更大模型当主策略 |
| D 总在里程碑炸 | Skeleton/契约/集成门 | 只做局部 unit 优化 |

---

## 6. 双层 Definition of Done（替换文档2 §23）

### 6.1 Build DoD（能跑）

- [ ]  Phase 0 仪表盘与实验脚本可重复运行
- [ ]  envelope + scope/hash/budget 门可拦截越权
- [ ]  状态 MVP 拒绝无证据 verified 与悬空 ID
- [ ]  失败动作表可强制 migration（含 exploration 只读）
- [ ]  skeleton freeze 可拦截签名被实现任务修改
- [ ]  （可选）codegen MVP 四类产物可确定重放
- [ ]  （后置）bisect/rebaseline/release verdict 可执行

### 6.2 Operate DoD（真有用）

- [ ]  interface/integration/regression 失败率下降
- [ ]  parse failure 与无关文件改动接近 0
- [ ]  平均 attempts、同错循环下降
- [ ]  verified_requirement_count / verified_vertical_slice_count 上升
- [ ]  escaped_defects_per_milestone 下降
- [ ]  root_cause_distance_changesets 下降（或 confirmed_origin_rate 上升）
- [ ]  rollback 后主线不被污染
- [ ]  mutation_score 在核心组件不下降（若已启用）
- [ ]  单次 coder 调用上下文以“相关数百行 + 少量契约”为主，而非全仓倾泻

### 6.3 阶段完成规则

```
只有 Build DoD ∧ Operate DoD 同时满足，才允许宣称该 Phase 完成并解锁下一 Phase。
只有 Build、没有 Operate = 假完成，必须停在本 Phase 修测量与护栏。
```

---

## 7. 给编码 LLM 的最小施工指令（可粘贴）

```
你在修订“第二阶段增量施工方案”，不是重写基线，也不是一次实现全部 INC。

强制顺序：
Phase 0 测量与实验A/B/C
→ Phase 1 patch envelope + 状态/契约 MVP
→ Phase 2 失败动作表 + 只读 exploration
→ Phase 3 skeleton-first + 静态门
→ Phase 4 EditPlan 闭环
→ Phase 5 轻量 codegen（可选）
→ Phase 6 归因 / rebaseline / release evidence

硬约束：
1. 未完成 Phase 0，不得实现 codegen 平台、完整 event store、mutation 全链路。
2. 旧文件只 patch；新文件才 full file；旧 FILE: 仅能经 adapter 进入 envelope。
3. 失败后先标 context_gap_kind，禁止无分类扩上下文。
4. Requirement verified 必须有 Evidence；测试绿不等于完成。
5. 每 Phase 先写 Operate 指标夹具，再写功能模块。
6. 能复用基线 ChangeSet/FailureClassifier/ImpactGraph/L0-L3/RFC 就复用，禁止平行第二套。
7. 任何“平台化”设计若不能在本 Phase Operate DoD 证明收益，降级为 TODO，不得先行抽象。

交付物：
- 对文档2的补丁式修改（章节重排、INC 降级、协议裁决、双层 DoD）
- 每 Phase 的测试夹具与杀死开关
- 明确的 feature flag / 解锁条件
```

---

## 8. 建议直接改动的文档2目录骨架

```
0. 修订说明与非目标
1. 硬裁决（协议/上下文/milestone/放弃项）
2. Phase 0 测量与判别实验（原 INC-17 前移）
3. Phase 1 协议 + 状态/契约 MVP（INC-04/05/01a/03 瘦身）
4. Phase 2 失败政策与 Exploration（INC-10/11）
5. Phase 3 Skeleton + 静态门（INC-02/08 部分）
6. Phase 4 EditPlan 闭环（INC-06 + INC-04 闭环）
7. Phase 5 Codegen MVP（INC-07 降级）
8. Phase 6 归因/Rebaseline/Guardian/Release（INC-12/13/15/09 后置）
9. 全局约束：语言降级、三层记忆、集成 hook（INC-16/14/19）
10. 双层 DoD + 必测场景（修订 §22/§23）
附录 A. 终局完整数据模型（原 INC 详细 schema，仅参考）
附录 B. 与基线文件映射与 feature flag 表
```

说明：

- **正文只放当前可施工增量**
- **原文档2的大而全 schema/生成器细节移附录**，避免编码 LLM 把终局当首发。

---

## 9. 风险清单（修订后仍要盯）

| 风险 | 信号 | 应对 |
| --- | --- | --- |
| 假完成 | 模块很多但 p/impacted 不变 | 卡住 Phase，只追 Operate 指标 |
| 协议双轨 | 日志里同时存在裸 FILE 与 envelope | adapter 强制；超期关旧路径 |
| 状态中枢过重 | StateStore 开发超过两周仍无任务引用契约 | 退回 YAML MVP |
| codegen 诱惑 | 未证机械代码占比就搭框架 | feature flag 关闭；只留 MVP 四类 |
| 实验被跳过 | 无 A/B 记录却已合并 Phase 3+ | CI/发布门拒绝 |
| 与基线重复建设 | 新 FailureClassifier/ChangeSet 出现 | code review 直接拒 |

---

## 10. 建议的立即动作（人工/LLM 都行）

1. 将本文作为 [多 Agent 编码框架 · 第二阶段独立施工规范（含 Codegen）](%E5%B7%A5%E4%B8%9A%E7%BA%A7%E5%A4%9A%20Agent%20%E7%BC%96%E7%A0%81%E6%A1%86%E6%9E%B6%20%C2%B7%20%E7%AC%AC%E4%BA%8C%E9%98%B6%E6%AE%B5%E7%8B%AC%E7%AB%8B%E6%96%BD%E5%B7%A5%E8%A7%84%E8%8C%83%EF%BC%88%E5%90%AB%20Codegen%EF%BC%89%20110d03e80cc883e7b4458194d08e8da2.md) 的修订控制页。
2. 先改文档2的三处正文，不先写代码：
    - 开篇加入 §硬裁决
    - §21 实施顺序整章替换为本文 Phase 0–6
    - §23 DoD 替换为双层 DoD
3. 把 INC-07/12/13/完整事件源标成 `deferred`，附解锁条件。
4. 开 Phase 0 工单：只做 metrics + 实验 A/B/C 夹具。
5. Phase 0 出结论后，再解锁 Phase 1 代码改动。

---

## 11. 修订后的成功判语

若优化成功，文档2应满足：

> 编码 LLM 即使只读正文，也会先测量、先收协议、先做瘦状态与失败动作，而不会一上来搭 codegen 平台或事件源中枢；任一 Phase 都能因 Operate 指标不达标被合法停止，且不破坏基线 P0–P6 已有能力。
> 

最终要的不是“第二阶段名词更全”，而是：

> **系统在数百个隔离小变更中持续推进；LLM 可错、可忘、可被替换，但状态不丢、协议不歧、缺陷可定位、范围不漂移。**
>