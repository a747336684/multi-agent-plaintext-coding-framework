# Configuration Flags

This file is the central reference for environment variables used by `run.py`, `tools.py`, and `replay_bench.py`.

## Default runtime policy

The runtime has one policy: maximize completed tasks per round and minimize avoidable rework. There is no alternate fast/cost profile.

For normal full-control runs:

```bash
export N2A_REPAIR_MODE=classifier
export N2A_CHANGESET=1
export N2A_QUALITY_GATES=1
export N2A_INTERFACES=1
export N2A_REPLAN=1
export N2A_TASK_SANDBOX=1
export N2A_STRUCTURED_CONTRACTS=1
export N2A_BROKER=1
export N2A_EXPLORE=1
export N2A_EXPLORE_ROUNDS=1
export N2A_SINGLE_FILE=1
export N2A_SHADOW_WORKSPACE=1
```

## API and model configuration

| Variable | Default | Meaning |
|---|---:|---|
| `N2A_KEY` | `""` (set via env) | API key for the OpenAI-compatible pure-text endpoint. |
| `N2A_BASE_URL` | `http://127.0.0.1:8000/v1` | API base URL for the OpenAI-compatible pure-text endpoint. |
| `N2A_ACCOUNTS` | `4` | Number of available accounts / hard concurrency source. |
| `N2A_PARALLEL` | `4` | Task-level parallelism; dependency and shadow-workspace guards still bound safe concurrency. |
| `N2A_LEAD_MODEL` | `gemini-3.5-flash` | Lead Coder / Planner model. |
| `N2A_REVIEWER_MODEL` | `gpt-5.6-sol` | Reviewer model. |
| `N2A_CONVERTER_MODEL` | `gpt-5.2` | Converter/fallback formatting model where used. |
| `N2A_TIMEOUT` | `300` | Client request timeout in seconds. |
| `N2A_SPACING` | `3` | Dispatch spacing to reduce account capacity collisions. |

## Workspace and durability

| Variable | Default | Meaning |
|---|---:|---|
| `N2A_WS` | `./project_ws` or `$N2A_RAMROOT/project_ws` | Workspace path. |
| `N2A_RAMROOT` | unset | If set, workspace and temporary files are placed under this RAM disk/root. |
| `N2A_RETRY_BLOCKED` | `1` | Reopen old blocked tasks on restart. Set `0` to keep blocked tasks blocked. |
| `N2A_TRANSCRIPT_FULL_MESSAGES` | `1` | Store full LLM messages in `transcript.jsonl`; set `0` for short previews. |
| `N2A_FAILURE_DUMP` | `1` | Write high-fidelity `failure_dump.jsonl`; set `0` to disable. |

## Context and repair policy

| Variable | Default | Meaning |
|---|---:|---|
| `N2A_REPAIR_MODE` | `classifier` | `legacy`, `floor`, or `classifier`. `classifier` adds targeted failure context. |
| `N2A_PROMPT_FULL` | `0` | Force full-context prompt. Debug/fallback only. |
| `N2A_PROMPT_FULL_AFTER_ATTEMPTS` | compatibility only | Deprecated; attempts no longer drive context growth. |
| `N2A_BROKER` | `1` | Enable Context Broker / candidate menu bounded context selection. |
| `N2A_BROKER_CACHE` | `1` | Cache broker choices. |
| `N2A_EXPLORE` | `1` | Enable finite read-only EXPLORE pull protocol before write. |
| `N2A_EXPLORE_ROUNDS` | `1` | Max EXPLORE rounds per repair/write phase. Construction gaps still skip EXPLORE. |

## ChangeSet and construction controls

| Variable | Default | Meaning |
|---|---:|---|
| `N2A_CHANGESET` | `1` | Enable task ChangeSet, local patch repair, rollback metadata, and artifacts. |
| `N2A_SINGLE_FILE` | `1` | Enable manifest-driven single-file construction. |
| `N2A_TASK_SANDBOX` | `1` | Enable task-level sandbox constraints. |
| `N2A_SHADOW_WORKSPACE` | `1` | Run task work/review in `.n2a_shadow/<task_id>/` then merge. |
| `N2A_KEEP_SHADOW` | `0` | Keep shadow workspaces for debugging instead of deleting after task. |

## Contracts, gates, and replanning

| Variable | Default | Meaning |
|---|---:|---|
| `N2A_STRUCTURED_CONTRACTS` | `1` | Enable structured contract normalization and artifacts. |
| `N2A_INTERFACES` | `1` | Enable interface governance and controlled interface changes. |
| `N2A_QUALITY_GATES` | `1` | Enable impacted/contract/regression quality gates beyond task tests. |
| `N2A_REPLAN` | `1` | Enable dynamic replanning/splitting/reopening on repeated failures. |
| `N2A_MAX_ATTEMPTS` | `7` | Max attempts before task becomes blocked. |
| `N2A_MAX_STEPS_PER_TASK` | `6` | Coder repair/write steps per task attempt. |
| `N2A_MAX_LLM_CALLS` | `200` | Whole-run LLM call budget. |

## Local command resource guards

Implemented by `tools.py` for subprocess execution.

| Variable | Default | Meaning |
|---|---:|---|
| `N2A_RUN_OUTPUT_CAP_MB` | `16` | Kill command if output buffer exceeds this many MB. |
| `N2A_RUN_MEM_CAP_MB` | `1536` | Kill process tree if RSS exceeds this many MB, when available. |
| `N2A_RUN_CPU_LIMIT_PCT` | `60` | CPU threshold for sustained kill logic. |
| `N2A_RUN_CPU_SUSTAIN_SEC` | `30` | Sustained CPU over-limit duration before kill. |
| `N2A_RUN_CPU_KILL` | `1` | Set `0` to disable CPU kill. |

## Replay Bench configuration

| Variable | Default | Meaning |
|---|---:|---|
| `N2A_REPLAY_TMPDIR` | auto | Replay scratch directory. Point to RAM disk for zero disk writes. |
| `N2A_RAMROOT` | unset | Fallback RAM root for replay scratch. |
| `N2A_MOCK_REPLY` | `DONE` | Mock reply text when using `replay-repair --mock`. |
| `N2A_START` | `$N2A_PARALLEL` | Initial client concurrency in replay client. |

## Common profiles

### Debug full-context run

```bash
export N2A_PROMPT_FULL=1
export N2A_KEEP_SHADOW=1
python3 run.py
```

### Conservative serial run

```bash
export N2A_PARALLEL=1
export N2A_ACCOUNTS=1
export N2A_SPACING=5
python3 run.py
```

### Fast parallel run with shadow isolation

```bash
export N2A_PARALLEL=4
export N2A_ACCOUNTS=4
export N2A_SHADOW_WORKSPACE=1
python3 run.py
```

### Replay compare gate

```bash
python3 replay_bench.py compare replay.json \
  --baseline floor \
  --candidate broker \
  --min-compared 20 \
  --min-net-wins 1 \
  --fail-on-regression \
  --json pairwise_gate.json
```


---

## v16 配置变更（数据驱动优化，成功率优先）

| Flag | 旧默认 | 新默认 | 理由 |
|---|---|---|---|
| `N2A_EXPLORE_ROUNDS` | 1 | **2** | 单轮 EXPLORE 常只够确认候选菜单、来不及真正拉取关键依赖实现；返工态多给一轮只读探索对成功率收益明显，成本可控。 |
| `N2A_CONSTRUCTION_GAP_SKIP_REPAIR` | （新增） | **0** | 新增开关。默认 0：构造缺口只在"干净首次施工"时跳过 Broker/EXPLORE；一旦进入返工（带 reviewer 反馈或 attempts>0）仍注入上下文。设 1 可恢复 v15 旧行为（返工也跳过），仅用于 A/B 对照。 |

### 建议在压测运行器侧调整（stress_runner / run 参数，非框架默认）

| 参数 | 现状 | 建议 | 理由 |
|---|---|---|---|
| `max_failures`（每轮中止阈值） | 15 | **≥ 25 或按任务数×2** | 现状下 2~3 个病态任务（T7/T6）就耗尽全轮 15 次失败预算导致整轮 abort，其余健康任务被连累。放宽后让健康任务有机会跑完。成功率优先，容忍更多失败换取完成。 |
| `N2A_MAX_ATTEMPTS` | 7 | 维持 7 | 成功率优先，不因成本收紧；配合 v16 记忆/上下文改动，返工更可能收敛。 |

> 注：v16 未改 `N2A_MAX_ATTEMPTS` / `N2A_MAX_STEPS_PER_TASK` / `N2A_BROKER_CACHE` 默认值。broker_cache 键已含 menu payload digest，不会返回过时上下文，保留开启。


## N2A_STATIC_IFACE_CHECK （v17 新增）

- 默认值：`1`（开启）。设为 `0` 关闭。
- 作用位置：`quality_gates.run_layered_gates` 中的 **L0.5** 层，位于 L0 编译闸门之后、L1 任务测试之前。
- 作用：对本次改动的**消费者侧**文件做确定性 AST 静态检查，拦截「误用已冻结依赖接口」这一类
  在运行期才会炸的错误（stress_results_variant_2 的头号失败，T6 占 53%）：
  1. `unknown_method`：调用了依赖对象上不存在的公开方法（幻觉名，如 `bus.pop_global()`）。
  2. `unexpected_kwarg`：向已冻结的构造/方法/函数传入其签名不接受的关键字参数（如 `MessageFactory.make(type=...)`）。
- 只在能确定接收者是某个「已冻结类」的实例（或类名直呼）时判定；本文件本地(重)定义的符号一律以本地定义为准（纯消费者侧检查，不误伤生产者）。
- 命中后闸门以 `level="L0.5"` 失败，把**正确的冻结签名**回灌给 coder（并经 failure_classifier 归为 `interface`，触发 frozen_interface 定向修复），将盲目重试转成定向修复。
- 任何解析异常都降级为「无违规」，绝不中断主流程（记录 `iface_call_check_error` / `gate_l05_error` 诊断事件）。

> v18 明确不改动 `N2A_MAX_ATTEMPTS`、`N2A_MAX_STEPS_PER_TASK` 与 `stress_runner --max-failures` 的默认值（分别维持 7 / 6 / 3）。压测中的病态循环根因是“每轮上下文与退回意见不收敛”，已由 L0.6 预检、Reviewer 范围冻结、broker 缓存分桶三项改动直接治理，不靠放宽重试/失败配额掩盖。

---

## v19 变更 (基于 stress_results_variant_2_20260725_121134)

### 新增参数

| 参数 | 默认 | 说明 |
|---|---|---|
| N2A_CONSTRUCTION_GAP_STALL_STEP | 2 | 构造缺口停滞阈值。当同一 attempt 内 step >= 此值时, 框架不再以"构造缺口"为由跳过 EXPLORE / context_broker。v18 中这两个跳过共发生 6+6 次且对应任务均未收敛。设为很大的值 (如 99) 即可完全回退到 v18 行为。 |

### 行为变更 (无新参数, 代码层修正)

| 项 | v18 | v19 |
|---|---|---|
| broker 缓存键的 attempt 桶 | min(attempts, 3) — attempts>=3 后饱和 | 原始 attempts 计数, 另加 repair_notes 摘要 |
| 目标文件不存在时的修复协议 | 仍发 PATCH 协议 (与注入块矛盾) | 强制回落 FILE 协议 |
| L2 影响测试门失败的分类 | unknown | contract / regression |
| 框架自身异常 (shadow workspace error / [harness]) | 当作代码错误回灌给 Coder, 会触发 replan | 新 kind=infra: 不生成定向上下文, 不触发 replan |
| agents.py 正确性红线 | 1-9 | 1-12 (新增: 状态序列化禁用 pickle / 契约测试须对齐冻结签名 / 只读证据不得篡改) |

### 未变更 (用户明令禁止)

N2A_MAX_ATTEMPTS = 7, N2A_MAX_STEPS_PER_TASK = 6, stress_runner 的 --max-failures 均保持原值。

### v16 旧说明的勘误

v16 曾声称 "broker_cache 键已含 menu payload digest, 不会返回过时上下文, 保留开启"。
本次压测数据证伪: round_001 CT-C-CKPT-01a 的 24 次 coder 调用中有 10 次 prompt 逐字节相同,
对应 12 次 broker_cache_hit。该说明仅对首次施工成立, 对返工循环不成立。v19 已修正键设计。
