# OPTIMIZATION REPORT v19

数据来源: stress_results_variant_2_20260725_121134 (8 轮并行压测, variant=2, workers=8)
基线: multi_agent_framework_v18_optimized
约束: 未修改 N2A_MAX_ATTEMPTS / N2A_MAX_STEPS_PER_TASK / --max-failures

---

## 1. 执行摘要

本轮压测 8 轮全军覆没 (0 轮完成, 6 轮 aborted_max_failures, 2 轮 process_failed), 1185 次 LLM 调用, 221 分钟, 产出 113 条失败事件。逐条回溯 transcript.jsonl 后可以确认: 失败的主体不是运行时 LLM 的能力, 而是框架把它锁进了三种信息真空循环。

最刺眼的是一个纯框架 bug: orchestrator._review_task 中 finfo 只在 `if code != 0` 分支内绑定, 而"测试全绿 + Reviewer 语义退回"这条路径会在 replan 触发点读它, 抛 UnboundLocalError。异常被 shadow-workspace 包装层吞掉, 变成 task.feedback = "shadow workspace error: ...": attempt 被烧掉一次、Reviewer 的真实退回意见被丢弃、record_reviewer_rejection 永远不执行, 下一轮 Coder 收到的"修复依据"是一句框架内部报错。21/113 = 19% 的失败事件由这一行代码造成。

另外两类是: L2 影响测试门的失败文本不含 FAILED 前缀, 导致 failure_classifier 归为 unknown, Coder 从未看到自己打破的契约测试源码 (T6 循环 18 次); 以及 broker 缓存桶 min(attempts,3) 在 attempts>=3 后饱和, 让卡死的任务反复收到逐字节相同的 prompt (round_001 CT-C-CKPT-01a 24 次 coder 调用中 10 次 prompt 完全一致, 对应 12 次 broker_cache_hit)。

v19 的思路是先止血再补信息: 修掉崩溃、让协议自洽、让失败分类认得 L2 文本、把被打破的测试源码直接摊到 Coder 面前、并保证返工循环中缓存永不复用同一份上下文。共 18 处锚定编辑、5 个文件, 无一处触碰 attempts/failures 上限。

---

## 2. 数据画像

| 指标 | 数值 |
|---|---|
| 总轮数 | 8 (0 完成 / 6 aborted_max_failures / 2 process_failed) |
| 运行时 LLM 成功率 (任务级 done/总任务) | 68/99 = 68.7% (轮级完成率 0%) |
| 运行时 LLM 失败事件数 | 113 (CSV 数据行) / 105 (terminal 计数) |
| 运行时 LLM 被调用次数 | 1185 |
| 总耗时 | 13263 s = 221 min |
| 完成/阻塞/返工/待办 | 68 / 4 / 7 / 15 (另 doing=5) |

调用构成 (8 轮合计): coder 382, explore 314, broker 273, convert 87, reviewer 91, planner 8。
explore+broker (587) 已超过 coder (382) — 这是 Layer 2/3 的主战场。convert 87 次全部是协议违规后的抢救调用, 属于纯浪费。

失败事件类型: rejected 46, review_skipped_test_failed 39, coder_convert 19, coder_no_actions 9
受影响任务: T6=32, T8=30, T9=17, CT-C-CKPT-01=15, CT-C-CKPT-01a=8, CT-C-ORCH-01=8
控制平面诊断事件: broker_cache_hit 29, broker_skipped_construction_gap 6, explore_skipped_construction_gap 6

---

## 3. 运行时 LLM 失败根因矩阵

| # | 运行时 LLM 的失败模式 | 出现次数 | 框架的根因 | 受影响任务 | 可预防 |
|---|---|---|---|---|---|
| 1 | 收到 shadow workspace error: UnboundLocalError 'finfo' 当作修复依据, 无从下手, 空转到 blocked | 21 | _review_task 的 finfo 只在 code!=0 分支绑定; code==0+未通过 路径读它即崩; 异常被 shadow 包装层吞成 feedback, Reviewer 真实意见丢失 | T6(14), T8(7) | 是 |
| 2 | 系统提示词要求只输出 PATCH, 注入块要求必须输出完整 FILE, 模型输出空 SEARCH 的畸形混合体, 需 converter 抢救 | 19 (+9 no_actions) | _build_coder_messages_base 仅按 step>=1 选 PATCH 协议, 不看目标文件是否存在; _append_single_file_instruction 再贴一条互相矛盾的 FILE 指令 | T6, T8, T9 | 是 |
| 3 | 反复改 scheduler.py, 却始终不知道自己打破的 test_scheduler_clock_advancement 断言了什么 | 18 (+5 回归) | L2 门文本无 FAILED 前缀 -> _FAILED_RE 空 -> 分类 unknown -> 只发一阶影响面签名, 契约测试源码从未注入 | T6(18), T9(5) | 是 |
| 4 | 在 rework 循环里逐字节收到同一份 prompt, 只能重复同一个错误改法 | 10 组相同 prompt / 29 cache_hit | broker 缓存桶 min(attempts,3) 在 attempts>=3 后饱和; key 不含 repair_memory 修订 | CT-C-CKPT-01a(14), T8(14) | 是 |
| 5 | CheckpointManager 三套互不兼容形状 (静态 vs 实例, pickle vs 显式字段), 契约测试断言 'orchestrator' in state 恒假 | 10 collect_error + 6 AssertionError | WORLD_SPEC/契约未钉死 save/load 返回结构; 契约测试任务与生产者任务被 broker 分别供给上下文, 无共享形状契约 | T8, CT-C-CKPT-01(a) | 是 |
| 6 | 用 pickle.dumps + base64 实现 checkpoint, 被 Reviewer 判为任意代码执行漏洞退回 (测试全绿的语义退回) | 计入 46 rejected | agents.py 红线 1-9 无状态序列化禁用 pickle 条款; 且该退回路径正好触发 #1 崩溃, 意见被吞 | T8 | 是 |
| 7 | 构造缺口下被跳过 EXPLORE/broker, 同一 attempt 内 step>=2 仍在盲写 | 6+6 | _is_rework_context 只看 feedback/attempts, 同一 attempt 内的多步停滞不算返工 | T9,T4,T5,T6,CT-C-CKPT-01a | 是 |

---

## 4. Layer 1: 成功率优先 (让运行时 LLM 不再犯错)

### 修复 F1: _review_task 的 finfo 未绑定崩溃 — 最高价值单点
- 运行时 LLM 的行为证据: round_003 project.json -> T8 blocked attempts=8, feedback 全文为 "shadow workspace error: UnboundLocalError: cannot access local variable 'finfo' where it is not associated with a value"。failure_events 中该签名 21 条。round_008 turn=91 reviewer:T8:review0:attempt0 给出了一份高质量的 pickle 安全性退回意见 — 而它被吞了。
- 运行时 LLM 的根因: 它收到的失败摘要是一句框架内部 Python 报错, 零可操作信息。它既不知道测试其实是绿的, 也不知道 Reviewer 真正反对什么, 只能把上一版代码原样再交一次。
- 框架的根因: orchestrator.py _review_task (2184-2347) 中 finfo = None 写在 if code != 0: 内部 (2203), 但 2334 行 _fk = (getattr(finfo,"kind","") if finfo else "") 位于 else (测试绿+未通过) 分支的 replan 触发点。异常冒泡到 2475 行 shadow 包装层, 被转写成 feedback, RM.record_reviewer_rejection 永不执行。
- 框架改动方案: 把 finfo = None 提升到 _review_task 函数体顶层 (分支之外)。
- 预期收益: 直接消除 19% 的失败事件; 恢复测试绿+语义退回路径, Reviewer 意见得以落进 repair_memory。
- 风险评估: 极低。单行提升, 语义等价, verify_v19.py 用 AST 证明所有 finfo 读取均被无条件绑定支配。

### 修复 F2: PATCH / FILE 协议自相矛盾
- 运行时 LLM 的行为证据: round_002 turn=28 coder:T6:step1 (prompt_md5=1c491192, 7068 字符)。system 段: 【先执行】只输出局部补丁 + [CODER-CHANGESET] 只输出 PATCH 块; 同一 prompt 的注入块: [目标文件不存在] 本轮必须输出完整 FILE: tests/test_scheduler.py 代码块, 禁止 PATCH 缺失文件。模型输出了 python 围栏 + 首行文件名 + 空 SEARCH 的 <<<<<<< SEARCH 混合体 -> turn=30 调用 gpt-5.2 抢救。round_008 turn=85 coder:T8:step1 同型复现。
- 运行时 LLM 的根因: 两条互斥指令, 无论遵守哪条都违反另一条; 它折中输出了两者皆非的畸形格式。
- 框架的根因: _build_coder_messages_base 只按 step>=1 and self.changeset_repair 选 _PATCH_PROTOCOL, 完全不查 self._path_missing(target_file)。对一个尚不存在的文件, SEARCH 锚点在物理上不可能存在。
- 框架改动方案: 选协议前先调 _current_write_target + _path_missing; 目标文件缺失时强制走 coder_repair_messages (FILE 协议), 使系统提示词与注入块一致。
- 预期收益: 消除 19 次 coder_convert + 9 次 coder_no_actions, 同时省掉 87 次 converter 调用中的大部分。
- 风险评估: 低。仅在目标文件不存在这一确定性条件下改变协议, 文件已存在时行为完全不变。

### 修复 F3: L2 影响测试门失败被误分类为 unknown
- 运行时 LLM 的行为证据: T6 连续 18 次收到 "[L2 影响测试门] 本任务测试已绿, 但影响面出现回归/契约破坏: 契约测试失败: tests/contract/test_behavior_scheduler.py::test_scheduler_clock_advancement"。round_002 T6 用掉 16 次 coder 调用后仍 blocked attempts=7, 并误触发 replanner_T6 5 次。
- 运行时 LLM 的根因: 它被告知你打破了某个契约测试, 却拿不到那个测试的任何源码, 且受单文件施工约束限制只能看/改 miniagents/scheduler.py。它只能靠猜测行为语义反复试错。
- 框架的根因: quality_gates 把节点 id 渲染成无前缀的缩进行, 而 failure_classifier._FAILED_RE 只匹配 ^(FAILED|ERROR)\s+。于是 failed_nodeids=[] -> contract_test_failures=[] -> 分类落到 unknown -> build_failure_context 只发一句 "# 一阶影响面签名(未分类)"。
- 框架改动方案: (1) failure_classifier.py 新增 _parse_l2_gate_nodeids(), 识别 [L2 影响测试门] 报文并按回归/契约测试失败两个小节抽取裸节点 id, 回填 failed_nodeids / contract_test_failures / l2_regressed -> 命中既有的 contract / regression 规则。(2) context_index.py 的 regression 分支从只给签名改为读入已转红测试的源码; contract 分支加注只读证据: 改实现去满足它, 禁止修改该测试。
- 预期收益: 消除 T6 类 18 次 + T9 类 5 次的盲修循环; 顺带阻止 unknown 误点燃 replanner。
- 风险评估: 低。新规则只在文本含 [L2 影响测试门] 时生效; verifier 专门回归了普通 FAILED / SyntaxError / 绿色输出 三种分类结果保持不变。

### 修复 F4: broker 缓存桶饱和, 返工循环收到逐字节相同的 prompt
- 运行时 LLM 的行为证据: round_001 CT-C-CKPT-01a 24 次 coder 调用, 10 次 prompt 的 md5 完全相同 (长度序列 ...21994, 21994, 22000, 21994, 21994...), 对应 12 次 broker_cache_hit; 同期 attempts 2/4/5/5/5 的 assert 'orchestrator' in state 报错明细一字不差。round_003 T8: 4 组相同 + 10 次 cache_hit。其余任务 identical_prompt_pairs=0, 说明病灶精确定位在 cache_hit 爆发段。
- 运行时 LLM 的根因: 输入完全相同 -> 采样温度之外没有任何新信息 -> 它学不会是必然的, 不是能力问题。
- 框架的根因: v18 的 attempt_bucket = min(attempts, 3) 在 attempts 3..7 (正是病态区间) 坍缩成一个桶; key 也不含 repair_memory 的累积教训。CONFIG_FLAGS v16 声称 broker_cache 键已含 menu payload digest, 不会返回过时上下文 — 本次数据直接证伪了这一说法 (对返工循环不成立)。
- 框架改动方案: attempt_bucket 改为原始 attempts 计数 (不截断), 并把 task.repair_notes 的摘要加入 cache key。任何一条新教训写入 repair_memory, 都会强制重新策展上下文。
- 预期收益: 卡死任务永不会连续两次收到同一份上下文; 直击 29 次 cache_hit 中的病态部分。
- 风险评估: 中低 (成本上升)。缓存命中率下降 -> broker 调用增多。按既定优先级, 成功率 >>> 成本, 接受。健康任务 (attempts 0-1) 命中行为基本不变。

### 修复 F5: 构造缺口跳过策略在同一 attempt 内停滞时仍生效
- 运行时 LLM 的行为证据: explore_skipped_construction_gap 与 broker_skipped_construction_gap 严格成对出现 6 次: R4/T9, R6/T9, R6/CT-C-CKPT-01a, R7/T4, R7/T5, R7/T6。这些任务随后均未收敛。
- 运行时 LLM 的根因: 它在补缺失文件名义下被剥夺了依赖公开接口与既往教训, 只能盲写。
- 框架的根因: _is_rework_context 只看 feedback 与 attempts。同一 attempt 内 step>=2 的任务已经烧掉过 coder 调用且没能补齐文件, 却仍被判定为干净首次施工而继续跳过。
- 框架改动方案: 新增 _construction_is_stalling(task, step), step >= 2 (可由 N2A_CONSTRUCTION_GAP_STALL_STEP 调) 即视为停滞, 两处跳过点均加此护栏。
- 预期收益: 消除 6+6 次信息饥饿型跳过。
- 风险评估: 低。step0/step1 的跳过 (真正的省钱场景) 完全保留; N2A_CONSTRUCTION_GAP_SKIP_REPAIR=1 仍可回退旧行为。

### 修复 F6: agents.py 新增红线 10/11/12
- 运行时 LLM 的行为证据:
  - 红线 10 <- round_008 turn=83 coder:T8:step0 用 @staticmethod save(orchestrator) 返回 {"schema_version":"1.0","orchestrator_state_b64": <base64 pickle>}; turn=91 Reviewer (gpt-5.6-sol) 以 __reduce__ 任意代码执行为由退回, 要求显式字段序列化。T8 累计 30 次失败事件。
  - 红线 11 <- round_001 CT-C-CKPT-01a 写出 ckpt = CheckpointManager(orchestrator); state = ckpt.save(); assert "orchestrator" in state, 而实际状态字典是 {'schema_version':'1.0','blackboard':{...},'tasks':{},'trajectory':[]} — 断言恒假, 6 次 AssertionError + 10 次 collect error。
  - 红线 12 <- F3 注入契约测试源码后的必要配套: 防止 Coder 改测试而非改实现来通关。
- 运行时 LLM 的根因: 分别是不知道 pickle 会被安全审查否决, 以及没有把冻结签名当作断言唯一依据而自造 API。
- 框架的根因: 红线清单 1-9 覆盖了替身类型、单例、自洽性, 唯独缺状态序列化安全与契约测试须对齐冻结签名两条。
- 框架改动方案: 追加三条红线, 每条附压测证据 (Coder 对带证据的规则依从度显著高于抽象戒律)。
- 预期收益: 消除 pickle 类语义退回与契约测试自造 API 类恒假断言。
- 风险评估: 低。prompt 增长约 700 字符, 符合 ARCHITECTURE 不变量 3 (增长必须是有意且有界的)。

### 修复 F7: 框架自身崩溃不得伪装成 Coder 的错
- 证据: 同 F1 的 21 条事件。修好 F1 后这些应当消失, 但需要防御性兜底。
- 框架改动方案: failure_classifier 新增 infra 类别 (识别 shadow workspace error: / [harness]), context_index.build_failure_context 对 infra 返回空串, replan 触发器把 infra 加入豁免集合。
- 预期收益: 任何未来的基础设施异常都不会再被当作代码错误回灌给 Coder, 也不会误点燃 replanner。
- 风险评估: 极低, 纯防御。

---

## 5. Layer 2: 速度优化 (不牺牲成功率)

| # | 措施 | 依据 | 预期 |
|---|---|---|---|
| S1 | F1 消除崩溃循环 | R3 T8 烧了 8 次 attempt 全为崩溃 | 直接省掉整段无效返工墙钟时间 |
| S2 | F2 消除 converter 往返 | 87 次 convert:*, 每次串行插在 coder 与测试之间 | 关键路径少一跳, 约减 7% 调用 |
| S3 | F7 抑制 replanner 误触发 | R2 replanner_T6 触发 5 次却无边界问题 | 去掉最慢的一类调用 (replanner prompt 最大) |
| S4 | F3 让首轮修复即命中 | T6 18 次盲修 | 把长尾任务的收敛轮次从 ~7 压到个位数 |

说明: N2A_EXPLORE_ROUNDS 维持 2。数据不支持下调 — 被跳过的探索恰恰是失败根因 (F5); 也不上调, 因为 explore+broker 已占总调用近半。

## 6. Layer 3: 成本优化 (不牺牲成功率与速度)

| # | 措施 | 依据 | 预期 |
|---|---|---|---|
| C1 | 协议自洽省掉 converter 调用 | 87 次纯抢救调用 | -87 次/8 轮 |
| C2 | infra 类失败不再生成定向上下文、不再 replan | 21 条崩溃事件曾各自触发下游调用 | -数十次 |
| C3 | 保留 step0/step1 的构造缺口跳过 | F5 只在 step>=2 才放开 | 维持既有节省 |

成本净账: F4 (缓存桶细化) 会增加 broker 调用, C1-C3 会减少 converter/replanner 调用, 两者大致相抵。这是有意为之的取舍: 成功率 >>> 速度 >> 成本。

---

## 7. 配置变更建议

不改 (用户明令): N2A_MAX_ATTEMPTS=7, N2A_MAX_STEPS_PER_TASK=6, --max-failures。

| 参数 | 现值 | 建议 | 理由 |
|---|---|---|---|
| N2A_BROKER_CACHE | 1 | 保持 1 (语义已由 F4 修正) | 病根是 key 设计, 不是缓存本身; 关掉会白白损失健康任务的命中 |
| N2A_EXPLORE_ROUNDS | 2 | 保持 2 | 数据显示问题是被跳过, 不是轮数不足 |
| N2A_REPAIR_MODE | classifier | 保持 classifier | F3 修好分类盲区后, classifier 模式才真正发挥作用 |
| N2A_CONSTRUCTION_GAP_SKIP_REPAIR | 0 | 保持 0 | 已由 F5 补齐同 attempt 内停滞的判定 |
| N2A_CONSTRUCTION_GAP_STALL_STEP | — | 新增, 默认 2 | F5 的可调阈值; 设很大即可回退 v18 行为 |

---

## 8. 代码 Patch

完整统一 diff 见同目录 v19_patches.diff (478 行, 5 个文件)。改动索引:

| 编辑 | 文件 | 针对的失败模式 |
|---|---|---|
| F1 finfo-unbound-crash | orchestrator.py | #1 (21 事件) |
| F2 patch-vs-file-protocol-conflict | orchestrator.py | #2 (19+9 事件) |
| F3a-F3e L2 节点 id 解析 | failure_classifier.py | #3 (18+5 事件) |
| F4a/F4b 注入被打破的测试源码 | context_index.py | #3, #5 |
| F5 broker 缓存桶 | orchestrator.py | #4 (29 cache_hit) |
| F6a-F6c 构造缺口停滞护栏 | orchestrator.py | #7 (6+6 事件) |
| F7 红线 10/11/12 | agents.py | #5, #6 |
| F8a-F8d infra 失败类别 | failure_classifier.py / context_index.py / orchestrator.py | #1 的防御性兜底 |

### 验证

沙箱内无 pytest (离线, 无法 pip 安装), 因此附带零依赖验证器:

    python3 verify_v19.py

结果: 28 项全部通过, 含
- 用 AST 证明 _review_task 中所有 finfo 读取都被无条件绑定支配;
- 用真实 L2 门文本驱动分类器, 断言 kind == "contract" 且节点 id 被正确抽出;
- 回归护栏: 普通 FAILED -> logic_own, SyntaxError -> syntax, 绿色输出 -> none 均保持不变;
- 全部模块字节编译通过。

原有 tests_smoke/ (20 个文件) 与根级 test_p*.py 均保留未改动, 可在装有 pytest 的环境执行:

    python3 -m pytest tests_smoke -q
