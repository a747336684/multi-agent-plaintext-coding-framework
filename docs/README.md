# Design & Benchmark Documentation (`docs/`)

本目录整理自项目历史设计与压测文档（已过滤冗余副本与无关个人记录），与根目录核心架构文档配合阅读。

## 根目录核心文档（v19 当前实现）

- [../README.md](../README.md) — 项目总览、纯文本接口定位、快速开始与机制说明
- [../ARCHITECTURE.md](../ARCHITECTURE.md) — 确定性运行时分层架构、制品与设计不变量
- [../CONFIG_FLAGS.md](../CONFIG_FLAGS.md) — 全部环境变量开关、配置矩阵与 v19 变更记录
- [../OPERATIONS.md](../OPERATIONS.md) — 运行、断点续跑、调试与发布运维手册
- [../REPLAY_BENCH_GUIDE.md](../REPLAY_BENCH_GUIDE.md) — 回放评估、配对统计与 CI 门禁指南
- [../OPTIMIZATION_REPORT_v19.md](../OPTIMIZATION_REPORT_v19.md) — v19 数据驱动优化完整证据链报告

## 架构演进与方法论文档（`docs/`）

| 文件 | 说明 |
|---|---|
| [01_plaintext_api_constraints.md](./01_plaintext_api_constraints.md) | 受限纯文本接口约束与适配指南（No Function Call / 无采样参数） |
| [02_context_architecture_blueprint.md](./02_context_architecture_blueprint.md) | 两 Agent 编码框架 · 上下文架构升级施工蓝图 |
| [03_context_architecture_review.md](./03_context_architecture_review.md) | 上下文架构升级方案评价 |
| [04_industrial_upgrade_guide.md](./04_industrial_upgrade_guide.md) | 多 Agent 编码框架控制面升级指南 |
| [05_phase2_incremental_patch.md](./05_phase2_incremental_patch.md) | 第二阶段增量施工方案与修订补丁 |
| [06_best_of_n_spec_v13.md](./06_best_of_n_spec_v13.md) | Best-of-N 施工规范 · 执行验证选择（v13 集成设计） |
| [07_data_driven_optimization_prompt.md](./07_data_driven_optimization_prompt.md) | 程序运行时数据驱动优化 · 系统提示词 |
| [08_stress_test_summary_20260721_22.md](./08_stress_test_summary_20260721_22.md) | 三次压力测试结果总表（2026-07-21—2026-07-22） |
| [09_stress_test_comparison_20260722.md](./09_stress_test_comparison_20260722.md) | 压力测试结果对比分析（2026-07-22） |
| [10_optimization_suggestions.md](./10_optimization_suggestions.md) | 运行结果优化建议 |
