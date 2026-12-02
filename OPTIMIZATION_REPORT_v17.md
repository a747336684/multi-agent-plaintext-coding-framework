# 优化报告 v17（基于 stress_results_variant_2_20260723）

## 0. 一句话结论

v16 的改动已经落地并见效；本轮（variant_2）瓶颈已从 T7「从零重建被 Reviewer 打回」
**转移**到 T6「消费者侧误用已冻结依赖接口」。v17 只补这一个 v16 未专门覆盖的残余缺口：
新增 **L0.5 依赖接口调用静态预检**。

## 1. 证据：v16 的改动确实生效了

v16 基线（stress_results_20260721_211612）的控制面诊断：

- `broker_skipped_construction_gap` = 43
- `explore_skipped_construction_gap` = 43
- 最受影响任务 T7=37 / T6=28（Reviewer 打回 rejected=59 为头号失败）

两天后的 variant_2（20260723）控制面诊断：

- `broker_skipped_construction_gap` = **4**（43 → 4）
- `explore_skipped_construction_gap` = **4**（43 → 4）
- `broker_cache_hit` = 12（缓存复用正常）

说明 v16 的「construction-gap 跳过仅在干净首建时生效、返工时不跳过」「探索轮次 1→2」
「Reviewer 语义打回归因 + 历次失败记忆回灌」「correctness guardrails 提示」等改动均已生效，
对应失败大幅回落。

## 2. 瓶颈已转移：T6 = 59 事件 = 53%

variant_2 失败分布（failure_events.csv，111 行）：rejected 51 / review_skipped_test_failed 34 /
coder_convert 20 / coder_no_actions 5 / changeset_rejected 1。最受影响任务：**T6=59（53%）**、
T7=17、T8a=8、T8=6、CT-C-CKPT-01=5。

T6（Scheduler，消费 bus 的冻结接口）round_008 证据：

- `MessageFactory.make() got an unexpected keyword argument 'type'`
  （真实冻结签名为 `make(sender, recipient, topic, payload, tick=...)`，无 `type`）
- `'MessageBus' object has no attribute 'pop_global'`（依赖对象根本没有该方法）

这类错误**语法合法**（L0 compile 查不出）、**生产者自身签名没变**（结构契约测试查不出），
只有 pytest 真跑到那一行才炸 TypeError/AttributeError，往往还要再烧一整轮 Reviewer 才定位。
这正是 v16 未专门覆盖的缺口。

## 3. v17 改动（最小爆炸半径）

| 文件 | 改动 |
|---|---|
| `interfaces.py` | 新增 `check_dependency_calls()` + `render_dependency_call_violations()` 及辅助函数：轻量数据流把 `x = FrozenCls(...)` / `self.a = FrozenCls(...)` / 注解绑定到类名，随后用 AST 高精度地标记 (a) 调用依赖对象上不存在的公开方法、(b) 向冻结构造/方法/函数传入不接受的关键字参数。本地(重)定义符号以本地为准；任何异常降级为空。 |
| `quality_gates.py` | 在 L0 之后、L1 之前插入 **L0.5** 层，由 `N2A_STATIC_IFACE_CHECK`（默认 1）开关；命中即以 `level="L0.5"` 失败并回灌正确冻结签名。 |
| `failure_classifier.py` | 把 L0.5 拦截输出归为 `interface`（触发 frozen_interface 定向修复上下文），避免落入 unknown 的一阶盲目重试。 |
| `tests_smoke/test_static_iface_check.py` | 新增 6 个用例，覆盖两类真实误用命中、类名直呼命中、正确用法零误报、本地重定义不误伤、无冻结接口时空操作。 |
| `CONFIG_FLAGS.md` | 记录 `N2A_STATIC_IFACE_CHECK`。 |

**优先级对齐**：本改动直接提升成功率（把「运行期才炸 + 再烧一轮 Reviewer」提前到写盘即拦并定向修复），
对速度是净收益（少一轮 pytest+Reviewer），成本几乎为零（纯本地 AST，无额外 LLM 调用）。

## 4. 验证

- `python3 -m py_compile *.py` 通过。
- 新测试 `tests_smoke/test_static_iface_check.py`：6/6 通过。
- 回归：`test_p4_interfaces / test_p5_replan / test_p5_convergence / test_repair_memory` 全通过；
  `tests_smoke/` 全套 17/18 通过。唯一失败 `test_adaptive_stress_controls.py` 在**未修改的原始 v16**
  上以完全相同的断言失败，属既有环境问题，与本次改动无关。

## 5. 边界与风险

- 保守设计：仅当能确定接收者是「已冻结类」实例（或类名直呼）时才判定，避免误伤。无法解析的调用一律放过。
- 由 `N2A_STATIC_IFACE_CHECK=0` 可一键回滚到 v16 行为。
- 不改 orchestrator（`run_layered_gates` 已接收 `ws/task/state/changed_files`），接口面零变更。
