# 三次压力测试结果总表（2026-07-21—2026-07-22）

<aside>
📌

**数据范围：** 3 次压力测试 · 19 轮运行 · 2,500 次 LLM 调用 · 46,801.930 秒运行时间

</aside>

## 核心总览

| 指标 | 测试 1 · 150834 | 测试 2 · 211612 | 测试 3 · 120405 | 合计 |
| --- | --- | --- | --- | --- |
| 结果文件 | `20260721_150834` | `20260721_211612` | `20260722_120405` | 3 个 |
| 轮数 | 3 | 8 | 8 | 19 |
| Workers | 3 | 3 | 8 | — |
| 完整成功率 | 0/3 | 0/8 | 0/8 | 0/19 |
| LLM 调用 | 281 | 1,244 | 975 | 2,500 |
| 总耗时（秒） | 3,246.135 | 26,516.468 | 17,039.328 | 46,801.930 |
| Fail count | 40 | 117 | 35 | 192 |
| Failure events | 58 | 113 | 138 | 309 |
| Diagnostic events | 40 | 90 | 140 | 270 |
| Done | 16 | 58 | 26 | 100 |
| Blocked | 3 | 1 | 10 | 14 |
| Todo | 20 | 41 | 45 | 106 |
| Rework | 3 | 13 | 0 | 16 |
| Doing | 0 | 8 | 0 | 8 |
| Done / 全部状态 | 38.095% | 47.934% | 32.099% | 40.984% |
| Done /（Done+Blocked+Todo） | 41.026% | 58.000% | 32.099% | 45.455% |

## 每轮原始结果

| 测试 | 轮次 | 状态 | Fail | 调用 | 耗时/秒 | 任务状态 |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | R1 | process_failed | 12 | 62 | 640.004 | B1 · D5 · R1 · T6 |
| 1 | R2 | aborted_max_failures | 15 | 124 | 1,768.424 | B1 · D6 · R1 · T7 |
| 1 | R3 | process_failed | 13 | 95 | 837.706 | B1 · D5 · R1 · T7 |
| 2 | R1 | aborted_max_failures | 15 | 137 | 2,561.423 | Doing1 · D7 · R1 · T5 |
| 2 | R2 | aborted_max_failures | 15 | 167 | 2,637.350 | Doing1 · D10 · R2 · T5 |
| 2 | R3 | aborted_max_failures | 15 | 152 | 2,876.460 | Doing1 · D7 · R4 · T6 |
| 2 | R4 | aborted_max_failures | 15 | 178 | 2,813.930 | Doing2 · D7 · R1 · T4 |
| 2 | R5 | aborted_max_failures | 15 | 257 | 5,899.625 | Doing1 · D6 · R2 · T6 |
| 2 | R6 | aborted_max_failures | 15 | 137 | 4,678.007 | Doing1 · D9 · R2 · T5 |
| 2 | R7 | process_failed | 12 | 98 | 2,839.240 | B1 · D5 · T5 |
| 2 | R8 | aborted_max_failures | 15 | 118 | 2,210.432 | Doing1 · D7 · R1 · T5 |
| 3 | R1 | process_failed | 4 | 137 | 3,064.034 | B1 · D4 · T4 |
| 3 | R2 | process_failed | 5 | 86 | 1,806.485 | B1 · D4 · T5 |
| 3 | R3 | process_failed | 5 | 247 | 3,128.445 | B2 · D2 · T5 |
| 3 | R4 | process_failed | 3 | 111 | 2,038.122 | B1 · D2 · T6 |
| 3 | R5 | process_failed | 4 | 111 | 2,216.304 | B1 · D7 · T4 |
| 3 | R6 | process_failed | 9 | 173 | 2,024.550 | B1 · D4 · T4 |
| 3 | R7 | process_failed | 2 | 48 | 1,429.892 | B1 · D2 · T6 |
| 3 | R8 | process_failed | 3 | 62 | 1,331.496 | B2 · D1 · T11 |

<aside>
ℹ️

任务状态缩写：**B** = blocked · **D** = done · **R** = rework · **T** = todo

</aside>

## Failure Events

| 事件 | 测试 1 | 测试 2 | 测试 3 | 合计 |
| --- | --- | --- | --- | --- |
| rejected | 29 | 59 | 55 | 143 |
| review_skipped_test_failed | 27 | 27 | 55 | 109 |
| coder_convert | 2 | 21 | 0 | 23 |
| coder_no_actions | 0 | 3 | 0 | 3 |
| coder_syntax_error | 0 | 2 | 2 | 4 |
| changeset_rejected | 0 | 1 | 26 | 27 |
| 合计 | 58 | 113 | 138 | 309 |

## Diagnostic Events

| 事件 | 测试 1 | 测试 2 | 测试 3 | 合计 |
| --- | --- | --- | --- | --- |
| explore_skipped_construction_gap | 20 | 43 | 69 | 132 |
| broker_skipped_construction_gap | 20 | 43 | 69 | 132 |
| auto_upstream_interface_paused | 0 | 4 | 0 | 4 |
| rejected_progress | 0 | 0 | 2 | 2 |
| 合计 | 40 | 90 | 140 | 270 |

## 失败任务分布

| 测试 | 任务 | 事件数 |
| --- | --- | --- |
| 1 | T6a | 36 |
| 1 | T7a | 14 |
| 1 | T6 | 8 |
| 2 | T7 | 37 |
| 2 | T6 | 28 |
| 2 | T7a | 10 |
| 2 | T7b_gate | 8 |
| 2 | T7b | 6 |
| 2 | T7c | 6 |
| 2 | T6b | 4 |
| 2 | T6bd | 3 |
| 2 | T4 | 3 |
| 2 | T7a_txn | 2 |
| 2 | T1a | 2 |
| 2 | CT-C-SCHED-01 | 2 |
| 2 | T7b1 | 2 |
| 3 | T1 | 42 |
| 3 | T4 | 35 |
| 3 | T3 | 19 |
| 3 | T5 | 16 |
| 3 | CT-C-DETERMINISM-01 | 16 |
| 3 | T6 | 10 |
- 模型与角色调用明细
    
    
    | 测试 | 角色 | 模型 | 调用数 |
    | --- | --- | --- | --- |
    | 1 | planner | gemini-3.1-pro | 3 |
    | 1 | coder | gemini-3.1-pro | 114 |
    | 1 | reviewer | gpt-5.6-sol | 23 |
    | 1 | convert | gpt-5.2 | 15 |
    | 1 | explore | gemini-3.1-pro | 62 |
    | 1 | broker | gpt-5.6-sol | 61 |
    | 1 | replanner | gpt-5.6-sol | 3 |
    | 2 | planner | gemini-3.1-pro | 8 |
    | 2 | coder | gemini-3.1-pro | 413 |
    | 2 | reviewer | gpt-5.6-sol | 150 |
    | 2 | convert | gpt-5.2 | 88 |
    | 2 | explore | gemini-3.1-pro | 264 |
    | 2 | broker | gpt-5.6-sol | 261 |
    | 2 | replanner | gpt-5.6-sol | 60 |
    | 3 | planner | gemini-3.1-pro | 8 |
    | 3 | planner_critic | gpt-5.6-sol | 9 |
    | 3 | planner_final | gpt-5.6-sol | 11 |
    | 3 | planner_final_revision | gpt-5.6-sol | 2 |
    | 3 | skeleton_plan | gpt-5.6-sol | 35 |
    | 3 | coder | gemini-3.1-pro | 366 |
    | 3 | reviewer | gpt-5.6-sol | 41 |
    | 3 | explore | gemini-3.1-pro | 266 |
    | 3 | broker | gpt-5.6-sol | 225 |
    | 3 | reviewer_regression | gemini-3.1-pro | 10 |
    | 3 | replanner | gpt-5.6-sol | 1 |
    | 3 | convert | gpt-5.2 | 1 |
- 测试 3 · Broker 重放计数
    
    
    | 指标 | 数值 |
    | --- | --- |
    | Broker 总调用 | 225 |
    | 确定性重复调用 | 83 |
    | 重复调用占 Broker | 36.889% |
    | 重复 Group | 83/122 |
    | 重复调用占总调用 | 8.513% |
    | 同轨迹去重后调用估算 | 892 |
    
    | 轮次 | 重复 Broker 调用 |
    | --- | --- |
    | R1 | 16 |
    | R2 | 5 |
    | R3 | 31 |
    | R4 | 8 |
    | R5 | 9 |
    | R6 | 14 |
    | R7 | 0 |
    | R8 | 0 |
    | 合计 | 83 |
- 附加原始分析计数
    
    
    | 指标 | 测试 1 | 测试 2 | 测试 3 |
    | --- | --- | --- | --- |
    | 测试文件不存在/无法收集相关事件 | 50/58（86.207%） | 0/113（0%） | 128/138（92.754%） |
    | Construction-gap diagnostics | 40/40 | 86/90 | 138/140 |
    | Critical findings | 无该阶段数据 | 无该阶段数据 | 50 |
    | High findings | 无该阶段数据 | 无该阶段数据 | 73 |
    | Critical + High | 无该阶段数据 | 无该阶段数据 | 123 |