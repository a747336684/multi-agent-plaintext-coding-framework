# v18 优化报告 · 基于 stress_results_variant_1_20260725_095328 的数据驱动改造

> 优化优先级：**成功率 >>> 速度 >> 成本**。本轮所有改动均以「让运行时 Coder/Reviewer 下一次跑得更成功」为唯一第一目标。

---

## 一、数据画像（variant_1，2026-07-25T10:36:37）

| 指标 | 数值 |
| --- | --- |
| 总轮数 | 8（parallel=8, max_failures=15） |
| **完整成功轮数** | **0 / 8**（round 1/3/4/5/8 = process_failed；round 2/6/7 = aborted_max_failures） |
| 任务口径 | observed 107：done 54 / blocked 6 / rework 5 / todo 39 |
| 运行时 LLM 调用 | **1265 次**（transcript turns 1266） |
| 失败事件 | failure_events 112 行 |
| 总耗时 | **17835 s ≈ 297 min**（单轮 1780~2590 s） |
| 控制平面事件 | broker_cache_hit 17 / broker_skipped_construction_gap 3 / explore_skipped_construction_gap 3 / interface_change_paused 1 |

失败事件分布：`rejected` 48、`review_skipped_test_failed` 29、`coder_convert` 24、`coder_no_actions` 9、`coder_syntax_error` 2。
按任务：**T7 = 67**（60%）、T4R2 = 17、T6 = 9、其余零散 —— 失败高度集中在 2~3 个「病态任务」上。

---

## 二、运行时 LLM 失败根因矩阵

| # | 失败模式 | 出现次数 | 运行时 LLM 的根因 | 框架的根因 | 可预防？ |
| --- | --- | --- | --- | --- | --- |
| F1 | 自造替身类 `DummyMessage` 后用错参数构造 | 22（+`'DummyMessage' object has no attribute 'tick'`、Mock 无法比较若干） | 测试理解偏差：以为测试可以自造轻量替身 | **无任何闸门检查「本文件内调用 vs 本文件内定义」**：L0 只查语法，L0.5 显式跳过本地重定义符号 → 结构性盲区 | ✅ 完全可预防（L0.6） |
| F2 | `'_MessageFactory' object is not callable` | 15 | 把模块级单例实例当类调用 | 同上，且冻结接口清单未表达「这是实例不是类」 | ✅ |
| F3 | `Message.__init__() missing 1 required positional argument` | 9 | 漏传冻结构造的必填参数 | L0.5 只查「多传关键字/未知方法」，**不查漏传必填参数** | ✅ |
| F4 | Reviewer 反复打回、目标不断移动（T7 连续 7 轮 → blocked） | 48 次 rejected 中 T7 占 67 事件 | Reviewer 每轮提出全新五点要求（环路检测→回滚范围→blocked 可观测→绕过 dispatch_once→resume） | Reviewer **看不到自己的历史意见**，也无范围约束；repair_memory 有记仇能力但从未回灌给 Reviewer | ✅ 部分（范围冻结 + 历史回灌） |
| F5 | 未输出 FILE 协议 / 转换 agent 兜底 | coder_convert 24 + coder_no_actions 9，另有 72 turn 出现「[格式纠正]」 | 输出协议漂移 | 回灌文案只有一句「未检测到文件；请输出 FILE: 路径 + 完整代码块」，**没给具体文件名、没给可照抄骨架** | ✅ |
| F6 | 返工上下文完全相同、学不会 | round_002 T4R2 在 attempts=7/blocked 下连续 9 次 `broker_cache_hit` | — | **broker 缓存键不含 attempts**，越卡越复用同一份不足上下文 | ✅ |
| F7 | 失败分类 65% 落入 `unknown` | 定向上下文 kind 分布：unknown 183 / logic_own 60 / interface 17 / contract 13 | — | 格式类、构造缺口类失败没有对应 kind → 只能给一阶影响面签名（无用上下文），且误点燃 replanner 的「连续 2 次 unknown」触发器 | ✅ |
| F8 | 整轮被少数病态任务拖死 | round 2/6/7 aborted | — | `--max-failures` 全局计数，健康任务被连坐（**本轮不改默认值**：改为治理制造失败的 F1~F7，从源头减少失败计数） | ⚠️ 间接 |

---

## 三、Layer 1 · 成功率改动（第一优先）

### L1-1 新增 L0.6「文件自洽性 + 替身滥用」静态预检（新文件 `static_selfcheck.py`）

- **行为证据**：F1/F2 合计 37+ 个失败事件，全部是语法合法、pytest 跑到才炸、再烧一整轮 Reviewer 才定位。
- **LLM 根因**：先写调用点、后写定义点（或反之），且倾向自造 `DummyMessage` 绕开真实类型。
- **框架根因**：L0（编译）与 L0.5（消费者 vs 冻结依赖，显式跳过本地定义）之间存在盲区。
- **改动**：新增纯 AST 检查层，命中 `local_call_arity` / `local_unexpected_kwarg` / `not_callable_instance` / `frozen_type_stub` 时在**写盘后、跑测试前**直接失败，并把**正确签名**回灌给 Coder。开关 `N2A_SELF_CONSISTENCY_CHECK=1`。
- **预期收益**：把「盲目重试」变成「定向修复」，直接消解压测中头号失败簇；每次命中还省下一次 pytest + 一次 Reviewer。
- **风险**：误报会挡住合法代码 → 只在能 100% 静态判定时告警（有 `*args/**kwargs`、解包实参、外部基类一律跳过），异常一律降级为无违规。

### L1-2 `interfaces.py` 增加 `missing_required_arg` 判定

- 对应 F3（`Message.__init__() missing 1 required positional argument: 'payload'`）。L0.5 原来只查多传关键字，现在同时查漏传必填位置参数，并在提示中给出冻结签名与「应改用工厂方法」的引导。

### L1-3 Reviewer 历史回灌 + 范围冻结

- 对应 F4。`reviewer_messages(..., prior_rejections, scope_freeze)`：
  - 每轮把 `repair_memory.render_repair_history(task)` 的历次退回意见交给 Reviewer，要求逐条确认是否已修复；
  - `attempts >= 3` 起启用**范围冻结**：只能针对既往未修复项或明确违反验收标准的缺陷打回，禁止新增验收标准未要求的工程学要求；超边界的缺口只能走 `new_tasks` / `replan_request`。
- **预期收益**：终结 T7 式「移动球门」死循环（该单一任务贡献了 60% 的失败事件）。

### L1-4 格式纠正模板化（`agents.format_retry_observation`）

- 对应 F5。回灌内容改为带**本任务真实目标文件名 + 可逐字照抄的 FILE/代码块骨架 + 4 条硬规则**。

### L1-5 broker 缓存键加入 attempts 分桶

- 对应 F6。`cache_key += min(task.attempts, 3)`：每升一档返工就重新策展上下文，杜绝「越卡越复用同一份不足上下文」。成本略增，但成功率优先。

### L1-6 失败分类新增 `self_consistency` / `format` / `construction`

- 对应 F7。消除 unknown 主体，使定向上下文（definition_site / caller_site / target_files）真正对得上根因。

---

## 四、Layer 2 · 速度

| 改动 | 依据 | 预期 |
| --- | --- | --- |
| 回复中无任何代码围栏/`FILE:` 时跳过 converter LLM 调用 | 94 次 `convert:` 调用，其中相当部分输入根本无代码 | 直接砍掉一整轮 LLM 往返 + 网络等待 |
| `format`/`syntax`/`construction` 类失败不触发 replanner | 每轮 replanner 被调 6~9 次，多为误点燃 | 每轮省数次重规划长上下文调用 |
| L0.6 在 pytest 之前拦截 | 头号失败簇原本要跑完整 pytest 才暴露 | 每次命中省一次测试执行 + 一次 Reviewer |

## 五、Layer 3 · 成本

- converter 跳过与 replanner 抑制同时降低调用次数（两者都是纯浪费调用）。
- L0.6 完全本地、零 LLM 成本。
- 注意：L1-5（缓存分桶）**会增加** broker 调用，这是按优先级刻意用成本换成功率的取舍。

---

## 六、配置变更建议

| 变量 | 建议值 | 说明 |
| --- | --- | --- |
| `N2A_SELF_CONSISTENCY_CHECK` | `1` | v18 新增 L0.6 开关 |
| `stress_runner --max-failures` | **维持 `3`（不改）** | 不用放宽失败配额掩盖问题；靠 F1~F7 治理减少失败本身 |
| `N2A_MAX_ATTEMPTS` | **维持 `7`（不改）** | 病态循环的根因是「每轮上下文不变」，已由 L1-3/L1-5 处理，不靠加轮数 |
| `N2A_MAX_LLM_CALLS` | `200` → `280` | round_006 因预算 200 被截停；L2 改动已省出空间 |
| `N2A_BROKER_CACHE` | 维持 `1` | 键已含 attempts 分桶，不再有陈旧复用 |

---

## 七、验证

- 全模块 `py_compile` 通过。
- `tests_smoke` 全绿：**23 passed / 0 failed**（v16 基线 6 passed，新增 `test_static_selfcheck.py` 7 项 + `test_v18_regressions.py` 10 项）。
- 完整改动见 `v18_patches.diff`。
