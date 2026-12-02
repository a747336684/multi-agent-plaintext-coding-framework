# Multi-Agent Plaintext Coding Framework (`v19`)

> **面向纯文本 / 无 Function Calling 接口的多智能体协作编码框架**  
> A deterministic, industrial-grade multi-agent coding orchestrator engineered specifically for **pure-text / non-tool-calling OpenAI-compatible LLM APIs**.

---

## 为什么强调「纯文本接口」（What "Pure-Text Interface" Means）

与原生支持 `tools` / Function Calling / JSON Schema 约束解码的 API 不同，许多网页反代或轻量纯文本接口（例如 `Notion2API` 等包装接口）仅提供受限的 `/v1/chat/completions` 纯文本生成能力：

- **无原生 Function Calling / Tool Use**：上游不执行也不约束工具调用协议，工具调用与文件读写必须完全由编排器在本地以文本协议解析与执行。
- **无 Token 级结构化约束解码**：无法依赖严格 JSON Schema 采样，需要通过高容错文本协议（`FILE:`、`PATCH:` / `SEARCH/REPLACE` 与 Markdown/JSON 兜底解析）稳定落盘。
- **无采样参数控制**：`temperature`、`top_p`、`max_tokens` 等参数可能被上游静默忽略，只能通过**异构模型分工 + 角色提示词分化**制造行为差异。
- **`system` 提示词弱约束 / 拍平**：关键协议与反拒答约束必须在 `system` 与 `user` 首部双重声明。

本项目将上述限制转化为确定性工程设计：通过**文本协议执行层 + 确定性上下文地板 + 分层本地测试闸门 + Shadow Workspace 并发隔离**，让多 Agent（Planner / Lead Coder / Context Broker / Reviewer / Converter）在纯文本接口上稳定完成大型多文件软件工程任务。

---

## 核心特性与 v19 优化亮点

- **文本协议与局部补丁 (`agents.py`, `changeset.py`)**：首步采用 `FILE:` 整文件写入，修复步支持 `PATCH:`（`SEARCH/REPLACE`）局部补丁与语法预检自动回滚；v19 修复了目标文件缺失时仍强求 `PATCH` 的协议冲突。
- **确定性上下文治理 (`context_index.py`, `context_broker.py`, `failure_classifier.py`)**：拒绝按重试次数盲目堆上下文；按失败类型（语法/收集/接口/回归/契约/逻辑/`infra`）提供有界定向上下文与闭合候选菜单；v19 修复了 L2 门解析盲区、注入转红契约测试源码，并消除高 `attempts` 下的缓存饱和死循环。
- **独立本地测试闸门与接口治理 (`quality_gates.py`, `impact_graph.py`, `interfaces.py`)**：本地 `pytest` 与 L0–L3 影响面测试是唯一权威完成判据；测试未通过时 Reviewer 批准无效，防止 Mock 掩盖跨模块契约破坏。
- **Shadow Workspace 并行与可审计回放 (`tools.py`, `orchestrator.py`, `replay_bench.py`)**：每个任务在独立 `.n2a_shadow/<task_id>/` 中开发与测试，主干合入串行校验哈希；全量落盘 `project.json`、`transcript.jsonl`、`failure_dump.jsonl` 与 `RUN_METRICS.*`。
- **v19 关键修复与实测**：消除 `_review_task` 中 `finfo` `UnboundLocalError`（曾占压测失败事件 19%）、新增状态序列化/契约对齐/只读证据三条红线、增加 `N2A_CONSTRUCTION_GAP_STALL_STEP=2` 停滞护栏；在 8 轮并行压测复测（`stress_results_variant_2_20260725_222316`）中，`finfo` 崩溃归零、`coder_no_actions` 归零、`coder_convert` 降至最低（6 次）。

---

## 快速验证与运行

```bash
# 1. 运行 v19 零依赖回归验证（28 项检查 + 全模块编译）
python verify_v19.py

# 2. 离线 Mock 全链路冒烟（无需真实 API 或联网）
python run_mock.py

# 3. 接入本地 OpenAI 兼容纯文本接口（如 http://127.0.0.1:8787/v1）
pip install pytest
export N2A_KEY=your_api_key
export N2A_ACCOUNTS=4
python run.py
```

---

## 仓库结构概览

- 核心入口与客户端：`run.py`、`run_mock.py`、`n2a_client.py`、`stress_runner.py`、`ab_compare.py`
- 编排与状态：`orchestrator.py`、`project.py`、`agents.py`、`tools.py`、`replanner.py`、`repair_memory.py`
- 上下文与变更治理：`context_index.py`、`context_broker.py`、`failure_classifier.py`、`changeset.py`、`contracts_model.py`、`impact_graph.py`、`interfaces.py`、`quality_gates.py`、`metrics.py`、`replay_bench.py`、`static_selfcheck.py`
- 工程与发布文档：`ARCHITECTURE.md`、`OPERATIONS.md`、`CONFIG_FLAGS.md`、`REPLAY_BENCH_GUIDE.md`、`FINAL_STATE.md`、`OPTIMIZATION_REPORT_v16.md` ~ `v19.md`
- 扩展设计文档库：[docs/README.md](docs/README.md)（纯文本反代参考、架构蓝图、升级指南、Best-of-N 规范与压测报告）
- 验证脚本：`verify_v19.py`、`tests_smoke/`、`test_p4_interfaces.py`、`test_p5_replan.py`、`test_p5_convergence.py`、`test_repair_memory.py`

---

<details>
<summary>原始工程说明与版本迭代记录（Original README）</summary>

# 两个 Agent 协作扛大项目（第一步框架）

目标：让 **首席 Coder + Reviewer 两个 agent**，在 Notion2API（反代 Notion AI，无 function call / 无采样参数 / 轮询慢）之上，扛住一个**多文件中大型编码项目**。

四个支柱：
1. **持久化任务清单**（`project.py` → `project.json`）：把大项目拆成带依赖的小任务，落盘，支持断点续跑。
2. **确定性上下文地板 + 失败定向**（`agents.py` + `orchestrator.py`，P0/P1）：不再用“尝试次数”控制上下文（旧反模式）。修复步的上下文由**确定性地板**组成：失败摘要置顶 + 全局 WORLD_SPEC 规则 + 本任务契约 + 直接依赖的公开签名 + 目标文件。地板刻意保持精准最小（依赖只给签名不给实现）；attempts 只用于预算/熔断/返工判定。**P1 在地板之上再叠加“失败定向上下文”**（`failure_classifier.py` + `context_index.py`）：先把 pytest 输出确定性归因（语法/收集/接口/回转/集成/逻辑/契约），再据类型只补最相关的少量代码切片（出错行邻域、缺失符号的定义点+调用点、失败测试函数源码+当前实现签名），仍然有界、带标签，不做“更慷慨”的整文件灌注。
3. **pytest 收敛闸门**（`orchestrator.py`）：测试退出码是客观裁判，测试不过 → Reviewer 一律不放行。
4. **双角色分化**（`agents.py`）：首席 Coder 用 `opus-4.8`（强推理），Reviewer 用 `opus-4.7`/`sonnet-5`（换模型避免同源盲区）。因为上游没有 temperature，分化只能靠角色提示词 + 不同模型。

## 为什么测试靠本地跑，而不是让 Notion AI 跑
反代发往上游的 workflow 配置里 `enableScriptAgent: true`，所以 Notion AI 后台执行**可能仍触发**，但：
- 反代只把 transcript 里的**最终文字**交回来，zip/文件产物是挂在 Notion 线程里的附件，**OpenAI 兼容响应里没有字段能取回**；
- 环境不可控（Python 版本 / 依赖 / 超时都不由你定），且非确定、慢、烧配额；
- 拿模型自述的“测试通过”当收敛判据 = 判据被污染。

所以：**本地执行做唯一权威裁判**；Notion AI 后台执行顶多当“顾问”（让它读报错帮忙定位），绝不当门禁。

## 文件
| 文件 | 作用 |
|---|---|
| `n2a_client.py` | 硬化客户端：并发信号量(=账号数) + 退避重试 + 身份拒答识别；不发无效采样参数。含离线 `MockClient`。 |
| `tools.py` | 工具执行层：JSON 动作协议（write_file/read_file/run/message/done）+ 沙盒工作区 + repo_map。 |
| `project.py` | 持久化任务板：任务/依赖/状态/尝试次数/Reviewer 反馈，落盘 `project.json`。P0 新增 `world_spec`（全局世界规则）与 Task 的 `world_rule_ids`/`contract_ids`。 |
| `agents.py` | 角色与提示词：Planner（产出 WORLD_SPEC）/ Lead Coder / Reviewer。 |
| `orchestrator.py` | 主循环：规划 → 逐任务实现 → 测试闸门 → 审查 → 收敛，每步落盘。测试失败时记录 `failure_classified` 事件（kind/confidence/涉及文件/符号）供观测与 A/B。 |
| `failure_classifier.py` | P1：把 pytest/python 输出确定性归因为失败类型（含出错文件行、缺失符号、失败 nodeid、回转判定）；无 function call、纯文本解析。 |
| `context_index.py` | P1：轻量代码索引（AST/正则抽签名、抽符号源码、抽失败测试、出错行邻域、grep 调用点），据失败类型产出有界的“失败定向上下文”。 |
| `changeset.py` | P2：变更集（局部补丁）协议——修复步用 SEARCH/REPLACE 局部补丁 + 快照回滚，替代整文件重吐；无 function call、纯文本、确定性。 |
| `run_mock.py` | 离线自检：不联网跑通整条循环（用 python3 断言代替 pytest）。 |
| `run.py` | 真实入口：接你本地 `http://127.0.0.1:8787/v1`。 |


## Final documentation set

The current industrial-mode implementation is documented in these files:

- `ARCHITECTURE.md` — final architecture, runtime layers, artifacts, and invariants.
- `CONFIG_FLAGS.md` — environment variable matrix and common profiles.
- `OPERATIONS.md` — run/resume/debug/release procedures.
- `REPLAY_BENCH_GUIDE.md` — replay workflow, pairwise statistics, and CI compare gates.
- `FINAL_STATE.md` — completion checklist and remaining release-hardening steps.
- `tests_smoke/test_golden_path_e2e.py` — offline Golden Path smoke covering ChangeSet, shadow merge, metrics, replay summary, and compare gate.
- `tests_smoke/test_stress_regression_fixes.py` — stress-run regression smoke for governance merge conflicts, upstream interface pause, missing-file recovery, and early replan.
- `tests_smoke/test_adaptive_stress_controls.py` — adaptive stress controls smoke for construction-gap throttling, broker cache, and upstream interface-owner pause.
- `tests_smoke/test_latest_stress_controls.py` — latest stress controls smoke for upstream handoff precision, mechanical split test command preservation, and diagnostic event separation.
- `stress_summary.md` — generated inside each stress result zip with overall metrics, per-round table, failure event counts, and affected tasks.
- `diagnostic_events.csv` — generated inside stress result zips for throttling/cache/upstream-handoff events, separated from true failures.
- Stress hardening: adaptive broker/explore throttling, broker cache, and automatic upstream interface-owner pause for dependency API failures.

## 快速开始
```bash
# 离线自检（无需 API、无需联网）
python3 run_mock.py

# 接真实反代
pip install pytest
export N2A_KEY=你的api_key
export N2A_ACCOUNTS=账号池里可用账号数   # 决定安全并发度
python3 run.py            # 改 run.py 里的 GOAL 为你的项目目标；中断后再跑会从 project.json 续跑
```

## 循环控制（防跑飞）
- `max_steps_per_task`：单任务内 Coder 的 ReAct 步数上限。
- `max_attempts`：单任务返工上限，超了标 `blocked`。
- `max_llm_calls`：全局 LLM 调用预算。

## Token / 格式稳定性策略

- Coder 默认使用按任务切片的 goal、contracts、repo map 和文件快照，避免每轮重复发送整个项目。
- 首步文件快照最多约 18,000 字符，后续约 12,000；测试成功 observation 会压缩为极短信号。
- Coder 提示词的最前面强制声明“只生成文件文本、禁止讨论 Notion/工具/权限或拒绝执行”；首选 `FILE: 路径` + 代码块，避免 JSON 转义和伪工具调用联想。解析器仍兼容原始/fenced JSON、顶层数组和常见字段别名。
- **P0：上下文不再由 attempts 驱动。** 修复步固定注入确定性地板（失败摘要 + WORLD_SPEC + 本任务契约 + 直接依赖公开签名 + 目标文件）；依赖只给签名不给实现，地板保持精准最小。
- **P1：失败定向上下文（`N2A_REPAIR_MODE=classifier`，现为默认）。** 在地板之上，`failure_classifier.py` 把测试输出确定性归因（syntax/collection/interface/integration/regression/logic_own/contract 等），`context_index.py` 据此只注入最相关的少量切片：语法错→出错行邻域；接口/导入错→缺失符号的定义点+调用点；断言/逻辑错→失败测试函数源码+当前实现签名；回转错→冻结接口提示。定向块统一有界（默认 ≤3200 字符）、带 `[失败定向上下文 kind=… confidence=…]` 标签，命中不了就回退到地板本身，绝不无差别灌整文件。三档 `N2A_REPAIR_MODE`：`legacy`（无地板）/ `floor`（P0 地板）/ `classifier`（P1，默认）。
- **P2：变更集/局部补丁（`N2A_CHANGESET=1`，现为默认）。** 修复步（step>=1）不再整文件重吐，而是让 Coder 只输出 `PATCH: 路径` + `SEARCH/REPLACE` 局部补丁（`changeset.py`）；应用前先对目标文件快照，补丁应用失败或打完后语法预检不过则**自动回滚**到打补丁前，从根本上缓解 T7 类大文件输出超时（context canceled）与全量重写导致的回归抖动。SEARCH 必须在文件中唯一命中，否则拒绝（确定性）。
- `N2A_PROMPT_FULL=1`：从第一次尝试起强制使用“完整上下文”（把依赖任务源码整体塑入，最多 60,000 字符），仅作调试/最终手段。
- `N2A_PROMPT_FULL_AFTER_ATTEMPTS=N`：**已弃用**（P0 删除了 attempts 驱动扩容）；保留仅为兼容旧配置，不再影响上下文。
- `N2A_REPAIR_MODE=legacy|floor|classifier`：修复步上下文策略，默认 `classifier`（P1）。
- `N2A_CHANGESET=0|1`：P2 变更集修复（局部补丁+快照回滚）开关，**默认 `1`（开）** —— 普通 `python run.py` 即为 P2；设 `0` 退回 P1（整文件重写）。`ab_compare.py` 默认就是 P1 vs P2 对照（仅变 N2A_CHANGESET）；如需对照其它层用 `--arm-a/--arm-b`（进阶）。
- **WORLD_SPEC（全局世界规则）**：Planner 产出的跨模块不变量（共享状态边界、时间推进、存档/序列化、事件顺序等），落盘于 `project.json` 并写一份人可读 `WORLD_SPEC.md`。scope=global 的规则对每个任务常驻注入；其余规则由任务的 `world_rule_ids` 按需引用。

以上开关统一定义在 `run.py` 顶部，并由入口显式传给 Orchestrator，便于集中查看和修改。

## 完整审计日志

- `transcript.jsonl` 默认保存每次调用的**完整输入 messages 和完整输出 reply**，用于判断失败究竟来自契约、文件快照、Reviewer 反馈、上下文裁剪还是模型自身。
- 完整日志只增加本地磁盘和压测包体积，不会增加发送给 API 的 token。
- 如只想保留 300 字输入预览，可在 `run.py` 配置 `TRANSCRIPT_FULL_MESSAGES=False`，或设置 `N2A_TRANSCRIPT_FULL_MESSAGES=0`。

## 2026-07-15 压测记录对应优化

- 修复 `run.py` 忽略 `orch.run()` 返回值的问题：规划阶段上游失败时现在返回非零退出码，不再被统计成 `process_ok`。
- `trust-rule-denied / AI inference is not allowed` 只判**当前 call 失败**：不做指数退避、不消耗代码返工次数、不停止整个程序；该任务移到队尾，其他任务继续。规划阶段因还没有任务队列，会重新发起独立规划 call。
- 写文件候选先做语法预检，语法错误时整批不落盘，避免破坏上一版可用文件。
- 同一动作批次包含 `write_file + run + done` 时跳过内部 `run`，直接进入统一权威测试闸门，避免测试重复执行。
- 收紧散文 `done` 兜底：普通拒答里提到 `pytest` 不会再被误判为任务完成。
- 兼容 `action=finish`，以及 `status=ok + done=true + files=[文件名]` 等常见完成格式。
- Coder 回复 `done` 但目标文件不存在时，完成门会拒绝并要求下一步实际写文件，避免进入必失败的 pytest。
- pytest 退出码 5 / `no tests ran` 会收到明确诊断，要求检查测试文件是否缺失或被误写成实现代码。
- 当前任务可完整重写自己拥有的目标文件；非目标文件仍保留跨任务覆盖保护。解决测试文件误写后无法合法替换的问题。
- Markdown 抢救支持标准 `FILE: path/to/file.py`，也支持从代码块首行 `# path/to/file.py` 识别路径；多个路径候选时选择离代码块最近的标注。
- Coder 的 system 与 user 消息都以同一条反拒答输出契约开头，优先于角色、目标、契约和文件快照，降低模型先入为主地回到 Notion 身份边界的概率。
- 最新三轮压测中 41/41 条 Coder 回复都使用 `FILE:` 协议，身份/工具拒答、无可执行输出、语法错误均为 0；因此继续保留最前面的核心约束，但删去后续重复解释和大段 JSON 示例。
- Coder 最小静态消息从 313 字符压缩到 256 字符；测试锁定总静态长度 `<280`，防止以后不断追加规则造成 prompt 膨胀。
- 只有真的发生拒答或无文件输出时才追加一行极短格式纠正，不在正常请求里预付失败说明的 token。

### 13:21 三轮复测结论

- 三轮全部完成 11/11 任务，分别只用 27、26、27 次 LLM 调用；失败计数为 3、2、3。
- 41 条 Coder 回复全部使用 `FILE:` 协议、全部可直接解析；工具拒答、Notion 身份声明、无有效动作、Converter 调用和语法预检失败均为 0。
- 对比前一批两轮的 70 条 Coder 回复：24 条命中拒答、21 条明确自称 Notion AI、40 条包含工具/权限拒绝、10 条完全不可恢复。说明“最前置反拒答约束 + FILE 协议”是本轮稳定性提升的主要原因。
- 剩余 8 次返工全部属于代码/契约正确性：ASCII 数字与 Unicode 数字、`$` 接受尾部换行、URL label/端口边界、参数类型、以及集成测试对换行数量的错误推导。

继续优化时遵循“机制优先、提示词最少”：保留最前置反拒答句和 FILE 格式示例，删除 JSON schema、重复禁令和按个案堆叠的正确性清单；真实代码错误继续交给测试与 Reviewer 收敛。多模块 goal 无论是否低于旧上限都按任务切片，减少每个 Coder 重复读取无关模块。

## 2026-07-15 13:21 压测复盘

三轮压力测试全部完成 11/11 个任务，分别使用 27、26、27 次 LLM 调用；失败/返工计数为 3、2、3。共检查 41 条 Coder 回复：

- 41/41 使用首选 `FILE:` 协议；
- 0 次 Notion 身份/工具拒答；
- 0 次 `<thought>/<thinking>`；
- 0 次 `coder_no_actions`、Converter 空转或语法预检失败；
- 剩余返工均为代码或契约边界问题，而不是输出格式问题。

这说明“把反拒答输出契约放在 system 和 user 的绝对最前面”与简化为 FILE 协议的组合非常有效。由于本轮同时包含多项优化，不能把全部改善严格归因于单一提示词，但从 41/41 的格式遵从和 0 拒答看，前置限制是主要因素之一。

基于本轮结果继续优化：

- FILE 协议改为一等成功路径：日志显示 `[files]` 并记录 `coder_file_protocol`，不再误报为“未按 JSON/抢救”。
- Coder 协议压缩为 6 行：最前置限制、FILE 示例、完整文件要求和 DONE；解析器仍保留 JSON/Markdown 容错，但不再把兼容格式写进主提示词。
- Planner 提示压缩为三条：任务测试与依赖、契约内容范围、去重原则，以降低规划输出和下游重复上下文。
- 多模块 goal 超过 1200 字就按当前任务切片，不再因为低于 4500 字旧上限而全量重复发送。
- 修复客户端并发硬上限计算：使用 `min(请求并发, 账号数)`，账号数不再反向放大用户设置的并发。
- AIMD 从“连续 2 次成功即扩容”改为“连续 6 次成功才扩容”，减少账号仍在冷却时反复升到 4/5 并发造成的容量等待。

### 编码循环 step0 / step>=1 优化（Reviewer 返工 step0 暂未改）

- `step0` 仍走首次实现上下文（goal 切片 + 契约 + 目标文件快照）。
- `step>=1` 改走 `coder_repair_messages`：observation 置顶，只带当前任务目标文件与短锚点，不再重复塞大 goal/契约/依赖清单。
- 成功写入且目标文件已齐、observation 无错误信号时 `coder_implicit_done` 直接出环，避免纯 `wrote …` 后再开无意义 step1。
- 语法预检失败、缺文件、格式纠正等仍进入 repair 步；Reviewer 退回后的 attempt 仍从 step0 的完整 `coder_messages` 开始（返工瘦身另做）。

## 下一步（第一步之内可继续加强，尚未到 2→N）
- Coder 内部把 read_file 观察结果做上下文裁剪（超长文件只取签名/相关片段）。
- Reviewer 支持 `new_tasks` 动态补任务（代码已支持，可让提示词更主动）。
- 增加“集成测试任务”作为收尾闸门（全量 pytest 全绿才算项目完成）。

## 本次实跑后的关键修复

这版针对 `transcript.jsonl` 中 28 次真实调用暴露的问题做了以下修复：

- **动作协议归一化**：兼容 `type/action`、`path/file`、`cmd/command`，以及 `write`、`execute_command`、`run_command` 等常见别名。
- **支持顶层 JSON 数组**：模型直接返回 `[{...}]` 时也能执行，不再白白调用转换 Agent。
- **失败不能被 `done` 掩盖**：写入被拒绝或模型请求的测试失败后，同批次 `done` 不会提前结束任务。
- **测试失败跳过 Reviewer**：exit 非 0 已是客观结论，直接把真实输出回灌 Coder，节省一次昂贵 API 调用。
- **Reviewer 格式重试**：测试通过后若 Reviewer 返回空围栏或坏 JSON，会自动要求重排一次。
- **主动注入相关文件**：Coder 每轮直接拿到当前任务及依赖任务的文件快照，减少 `read_file` 往返和凭空猜测。
- **扩充身份拒答检测**：覆盖本次日志里的 `I don't have the tools...`、`无法直接访问本地文件系统` 等变体。
- **blocked 可恢复**：`run.py` 默认重新开放旧任务板里的 blocked 任务并重置尝试次数；设 `N2A_RETRY_BLOCKED=0` 可关闭。
- **模型可由环境变量配置**：`N2A_LEAD_MODEL`、`N2A_REVIEWER_MODEL`、`N2A_CONVERTER_MODEL`、`N2A_MAX_ATTEMPTS`。
- **路径沙盒修复**：改用 `os.path.commonpath`，避免同前缀兄弟目录绕过路径边界。

回归测试：

```bash
python -m unittest -v test_framework.py
python run_mock.py
```

## 批量压力测试 runner

新增 `stress_runner.py`，用于多轮自动化压测当前 `run.py`：

```bash
# 串行跑 5 轮，每轮独立 workspace；单轮最多允许失败 2 次，超过终止该轮
python stress_runner.py --rounds 5 --jobs 1 --max-failures-per-round 2 --clean

# 并发跑 6 轮；每轮内部并行度设为 2，避免外层并发 x 内层并发过高
python stress_runner.py --rounds 6 --jobs 3 --inner-parallel 2 --clean

# 指定弱模型做压力测试
python stress_runner.py --rounds 3 --jobs 1 --clean \
  --env N2A_LEAD_MODEL=gpt-5.4-mini \
  --env N2A_REVIEWER_MODEL=gpt-5.6-sol \
  --env N2A_CONVERTER_MODEL=gpt-5.4-mini
```

输出：
- 每轮 workspace：`stress_ws/round_001`、`stress_ws/round_002`...
- 每轮终端输出：`round.log`
- 每轮任务板：`project.json`
- 每轮调用审计：`transcript.jsonl`
- 汇总：`stress_results/summary.json`
- 打包结果：`stress_results/stress_results_YYYYMMDD_HHMMSS.zip`

常用参数：
- `--rounds N`：总轮数。
- `--jobs N`：同时跑几轮；`1` 为串行，`>1` 为并发。
- `--max-failures-per-round N`：单轮允许失败/未完成并自动重跑的最高次数，超过后终止该轮。
- `--timeout-sec N`：单次 `run.py` 最长运行秒数，`0` 表示不限。
- `--inner-parallel N`：设置每个 `run.py` 内部的 `N2A_PARALLEL`。
- `--base-ws PATH`：轮次 workspace 父目录。
- `--out-dir PATH`：结果 zip 输出目录。
- `--env KEY=VALUE`：传递环境变量，可重复。
- `--clean`：开始前删除对应轮次目录。

建议：外层 `--jobs` 和内层 `--inner-parallel` 的乘积不要超过账号池安全并发。例如总安全并发约 6，则可用 `--jobs 3 --inner-parallel 2`。


</details>
