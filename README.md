# Multi-Agent Plaintext Coding Framework (`v19`)

> **面向受限纯文本 / 无原生 Function Calling 接口的多智能体编码 Agent Harness 与控制框架**  
> An experimental multi-agent coding harness & control plane engineered for **pure-text / non-tool-calling OpenAI-compatible LLM endpoints**.

- **在线交互概览**：[https://a747336684.github.io/multi-agent-plaintext-coding-framework/](https://a747336684.github.io/multi-agent-plaintext-coding-framework/)
- **完整思考与实验复盘**：[https://app.notion.com/p/Multi-Agent-Plaintext-Coding-Framework-Agent-Harness-42b6cc5288fa80d3803fc21605e49c7b](https://app.notion.com/p/Multi-Agent-Plaintext-Coding-Framework-Agent-Harness-42b6cc5288fa80d3803fc21605e49c7b)

---

## 为什么做这个实验（What "Tool-Free Pure-Text" Means）

许多私有化部署、轻量开源模型或受限推理网关仅提供基础的 `/v1/chat/completions` 纯文本补全能力，不具备标准商用 API 的工具调用支持。本项目探索在以下四重物理限制下，靠外围 **Agent Harness（执行与约束底座 / 控制面）** 而非模型私有协议来完成多文件编码任务：

- **无原生 Function Calling / Tool Use**：上游不提供结构化 `tool_calls`，文件读写与测试命令由编排器在本地通过显式文本协议（`FILE:` / `PATCH:`）解析执行。
- **无 Token 级结构化约束解码**：通过容错文本解析与语法预检回滚保障稳定落盘。
- **无采样温度控制**：`temperature`、`top_p`、`max_tokens` 参数可能被上游忽略，只能通过**多模型分工 + 角色提示词分化**制造行为差异。
- **`system` 提示词拍平与角色漂移**：关键施工协议与反拒答约束在 `system` 与 `user` 首部双重声明。

---

## 核心 Agent Harness 与控制面机制

- **纯文本协议与事务补丁 (`agents.py`, `changeset.py`)**：新建文件采用 `FILE:` 整份写入，修改旧文件采用 `PATCH:`（`SEARCH/REPLACE`）局部替换并带快照回滚；`v19` 修复了目标文件尚未创建时仍强求 `PATCH` 的协议冲突。
- **定向上下文治理 (`context_index.py`, `context_broker.py`, `failure_classifier.py`)**：以《世界规范》+ 冻结接口签名 + 直接依赖构建确定性地板；结合失败分类器只截取相关源码切片；`v19` 修复了 L2 影响门解析盲区、注入转红契约测试源码，并消除高 `attempts` 下的缓存饱和死循环。
- **分层本地质检门与接口冻结 (`quality_gates.py`, `impact_graph.py`, `interfaces.py`, `static_selfcheck.py`)**：依次执行 L0（语法）、L0.5（跨模块调用静态预检）、L0.6（自洽性与假替身 AST 检查）、L1（本任务单测）与 L2（影响面回归/契约测试）。本地测试未通过时评审放行无效。
- **影子工作区并发隔离 (`tools.py`, `orchestrator.py`, `replay_bench.py`)**：每个任务在独立 `.n2a_shadow/<task_id>/` 中开发与测试，通过门禁后再串行校验哈希合回主干；全量落盘 `project.json`、`transcript.jsonl`、`failure_dump.jsonl` 与 `RUN_METRICS.*`。

---

## 实验结果与客观边界（v13 → v19 演进摘要）

> 本仓库代码主要对应多轮并行赛马（Variant 1 / 2 / 3）中收口后的 `v19` 胜出分支；开发过程以 **Claude Opus 4.8 与 Opus 5** 为主力，并在关键节点横向对比 **GPT-5.6 sol、Gemini 3.1 Pro、Grok 4.7** 的改动版本择优迭代。

- **早期协议收敛（`pytoolbox` 11 任务 × 3 轮，7 批压测）**：确立 `FILE:` 协议与顶部环境声明后，调用成本从 `294` 次 / `35` 次失败收敛至 **`80` 次调用 / `8` 次失败 / 3 轮 100% 完成**（`41/41` 遵守协议）。
- **模块化消融对照（P0–P6，14 组 `ab_compare`）**：逐项验证上下文地板、失败分类器、ChangeSet 补丁、质量门禁、接口冻结、局部重规划与 Broker 的净收益（P4/P5 首次打通整轮收敛 `1/8` → `2/10`）。
- **高难合成基准（`miniagents`，8 轮并发赛马，固定 `7 attempts / 15 failures` 预算）**：任务级完成率从 Test 3 基线 **`32.1%`（26/81）** 提升至 `v18` 峰值 **`68.7%`（68/99）**；`v19` 复测消除 `21` 起 `finfo` 变量未绑定崩溃并将 `coder_no_actions` 归零。**诚实边界**：合成基准下整轮全部一次过关仍为 `0/8`，固定预算仍会受制于 1–2 个跨模块长尾契约深坑。
- **多模块文字 RPG 试跑（《灰烬之路：序章》，33 任务）**：在放宽生产预算并启用解耦模型配置后完成 **`24/33`（`72.7%`）**、仅 `1` 项阻塞，生成 **`277` 个变更集、`410` 次哈希校验写入、`0` 次合并冲突**，`4/5` 核心行为契约被回归测试覆盖。

---

## 快速验证与运行

```bash
# 1. 运行 v19 零依赖回归验证（28 项检查 + 全模块编译）
python verify_v19.py

# 2. 离线 Mock 全链路冒烟（无需真实 API 或联网）
python run_mock.py

# 3. 接入 OpenAI 兼容纯文本接口
pip install pytest
export N2A_BASE_URL=http://127.0.0.1:8000/v1
export N2A_KEY=your_api_key
export N2A_ACCOUNTS=4
python run.py
```

---

## 仓库结构概览

- **入口与评测 Harness**：`run.py`、`run_mock.py`、`n2a_client.py`、`stress_runner.py`、`ab_compare.py`、`replay_bench.py`
- **编排与任务状态**：`orchestrator.py`、`project.py`、`agents.py`、`tools.py`、`replanner.py`、`repair_memory.py`
- **上下文与质量门禁**：`context_index.py`、`context_broker.py`、`failure_classifier.py`、`changeset.py`、`contracts_model.py`、`impact_graph.py`、`interfaces.py`、`quality_gates.py`、`static_selfcheck.py`、`metrics.py`、`replay_bench.py`
- **工程与演进文档**：`ARCHITECTURE.md`、`OPERATIONS.md`、`CONFIG_FLAGS.md`、`REPLAY_BENCH_GUIDE.md`、`FINAL_STATE.md`、`OPTIMIZATION_REPORT_v16.md` ~ `v19.md`、`docs/`
- **回归与冒烟测试**：`verify_v19.py`、`tests_smoke/`、`test_p4_interfaces.py`、`test_p5_replan.py`、`test_p5_convergence.py`、`test_repair_memory.py`
