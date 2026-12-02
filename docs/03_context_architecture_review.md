# 两 Agent 编码框架 · 上下文架构升级（施工蓝图 · for LLM coder）方案评价

**方向靠谱，但不能原样照着施工。**

我会给这份方案：

- **问题诊断：8/10**
- **架构方向：7/10**
- **直接落地可靠性：5/10**
- **真正突破 1 万行的概率：取决于是否补上“事务化修改、影响分析、分层回归、动态重规划”**

它正确识别了你当前的核心问题：

> 小项目主要败在输出协议；大项目主要败在跨文件假设、接口漂移和回归。
> 

你现在的 v16 确实把 `step>=1` 的 repair 上下文削成了：

- 失败 observation
- 当前任务锚点
- 当前目标文件
- 不带 goal、依赖实现、相关接口

这对语法错误、漏文件、格式错误有效，但对文字游戏这类**横切状态和规则密集型系统**，很容易造成“局部修复正确、全局语义错误”。因此出现负优化是符合代码逻辑的，不是偶然。施工蓝图提出的“确定性地板 + 失败驱动 + Broker + pull”总体是在解决正确的问题。[[1]](%E4%B8%A4%20Agent%20%E7%BC%96%E7%A0%81%E6%A1%86%E6%9E%B6%20%C2%B7%20%E4%B8%8A%E4%B8%8B%E6%96%87%E6%9E%B6%E6%9E%84%E5%8D%87%E7%BA%A7%EF%BC%88%E6%96%BD%E5%B7%A5%E8%93%9D%E5%9B%BE%20%C2%B7%20for%20LLM%20coder%EF%BC%89%20d2ad03e80cc883d9ac4e81eff21a9592.md)

但它仍然把问题过多地理解成了**如何选上下文**。实际上，1 万行以上项目的瓶颈通常已经升级为：

1. 如何限制一次变更的影响面；
2. 如何知道哪些测试必须重跑；
3. 如何防止错误版本污染工作区；
4. 如何允许接口受控演进；
5. 如何发现原计划本身已经错了。

仅增加 Context Broker，不能解决这些问题。

---

# 一、方案中最值得保留的部分

## 1. 用失败类型决定上下文，而不是用 attempts 次数

这是最正确的一项。

现在：

```python
task.attempts >= threshold
```

只能表达“失败次数多了”，不能表达“为什么失败”。

而下面几类失败需要的材料完全不同：

- 格式错误：协议示例；
- 语法错误：错误文件和行号；
- 单元测试断言错误：目标实现、测试和行为契约；
- ImportError：导入方、被导入模块公开接口；
- 参数不匹配：调用点、定义点、契约；
- 全局回归：本次 diff、首次失败测试、此前冻结行为。

所以应当把 `attempts` 降级为**熔断和预算控制指标**，不再让它决定上下文。

## 2. `WORLD_SPEC` 常驻

对文字游戏非常必要。

这类项目的模块不是简单工具函数集合，而是共享：

- 游戏阶段；
- 状态转移规则；
- 时间推进语义；
- 角色和实体身份；
- 序列化格式；
- 命名与 ID 规则；
- 随机数策略；
- 错误和事件语义。

这些信息不能依靠任务关键词切片，因为很多关联是语义关联，不会共享关键词。

不过 `WORLD_SPEC` 最好不是一大段散文，而是稳定、带 ID 的规则，例如：

```
WS-STATE-01：所有状态变更只能通过 Command 执行。
WS-TIME-02：每个玩家动作完成后推进一个 tick。
WS-SAVE-03：存档必须保存 RNG state 与 schema_version。
WS-EVENT-04：领域层只产生事件，不直接输出 UI 文本。
```

然后任务写：

```json
"world_rule_ids": ["WS-STATE-01", "WS-TIME-02"]
```

这样比每轮让模型重新理解一篇 2,000 token 的总结可靠。

## 3. 确定性的依赖签名地板

也值得做。

当前基于 `_task_terms()` 截取 goal 和 contracts，本质上是词法检索；对于别名、封装层、状态对象、回调和间接依赖，召回率有限。

至少应机械提供：

- 当前文件；
- 当前文件导入的仓库内模块签名；
- 直接调用者/被调用者签名；
- 当前任务契约；
- 失败 traceback 点名文件；
- 失败测试源码；
- 全局规则 ID。

这会明显优于“文件名/任务标题命中了哪些行”。

## 4. Broker 不能删掉确定性地板

这个不变量是对的。

Context Broker 可以排序、突出重点、增加候选，但不能决定：

> “这个依赖签名好像没用，所以删掉。”
> 

因为 Broker 本身也是模型，也会漏召回。如果让它拥有完全删除权，只是把 coder 的上下文猜测问题转移给另一个 LLM。

## 5. 显式的 EXPLORE → WRITE → TEST

你现在虽然支持 `read_file`，但 coder 主提示实际上要求“只输出完整文件”，因此探索动作与交付协议存在冲突。

需要显式分阶段：

```
EXPLORE 阶段：
只允许 READ / GREP / SIGNATURE / FIND_CALLERS

WRITE 阶段：
只允许输出一个 FILE

TEST 阶段：
由 orchestrator 执行，不信任模型自述
```

**没有原生 function call 并不是致命障碍。**你已经通过文本协议实现了等价的有限工具循环。真正要做的是让协议有状态、动作空间封闭，并由 orchestrator 校验。

---

# 二、方案中不够可靠的部分

## 1. “Broker 失败就退回全部候选”过于激进

这虽然追求召回率，但可能重新制造注意力稀释：

```python
except Exception:
    include = 全部候选
```

如果仓库到了几万行，“全部候选”可能包含：

- 大量 sibling 文件；
- 多个依赖 body；
- 测试；
- contracts；
- traceback 片段；
- 当前文件；
- WORLD_SPEC。

最终又变成了大上下文碰运气。

更好的降级顺序是：

1. **确定性地板**
2. 地板 + failure policy 必选项
3. 地板 + 直接依赖 body
4. 地板 + 一阶调用图
5. 仍无法定位时，才进入宽上下文诊断模式

不要从 Broker 失败直接跳到全量。

## 2. AST 签名不等于依赖契约

AST 能抽取：

```python
def attack(target: Entity, weapon: Weapon) -> DamageResult
```

但它抽不出：

- 是否修改 `target.hp`；
- 是否消耗行动点；
- 死亡事件何时产生；
- RNG 由谁提供；
- 是否允许重复结算；
- 抛出什么领域错误；
- 返回对象是否可序列化。

文字游戏最容易坏的，恰恰是这些行为语义。

因此 Context Index 应同时维护三类信息：

1. **结构签名**：AST 自动抽取；
2. **行为契约**：Planner 结构化生成；
3. **实证调用关系**：imports、调用点、测试覆盖、traceback。

不能把 `INTERFACES.md` 当成完整依赖上下文。

## 3. “DONE 后冻结接口”不能理解为永远不可改

大项目早期规划不可能一次把所有接口定对。

如果 T1 实现了一个设计不合理的接口，然后立刻冻结，后续只能：

- 增加适配层；
- 堆兼容参数；
- 绕过错误抽象；
- 让错误设计扩散。

正确机制应该是**接口版本化和受控变更**：

```
普通任务：
禁止静默破坏已发布接口。

确需修改：
提交 interface_change_request：
- 修改原因
- 受影响调用者
- 迁移方案
- 需要重开的任务
- 对应契约与测试变更
```

然后 orchestrator 自动：

1. 查找调用者；
2. 将受影响任务重新标为待验证；
3. 更新契约；
4. 跑兼容性测试。

要冻结的是“未经声明不得破坏”，不是“永远不准改”。

## 4. 自动契约测试只检查 symbol/signature，强度不足

这样的测试：

```python
assert hasattr(module, "foo")
assert inspect.signature(module.foo) == ...
```

只能防：

- 符号被删；
- 改名；
- 参数数量变化；
- 导入失败。

它防不了：

- 返回值语义改变；
- 状态修改顺序变化；
- 异常类型变化；
- 边界行为回归；
- 存档不兼容。

所以契约测试应分两层：

### 自动生成的结构契约

- import；
- symbol 存在；
- signature；
- 可实例化性；
- 基础协议实现。

### Planner/Reviewer 生成的行为契约

- 给定输入对应可观察输出；
- 状态转移；
- 错误类型；
- 序列化 round trip；
- 关键不变量。

前者可以自动生成，后者不能只靠 AST。

## 5. “单文件单轮”不能升级成“单文件事务”

单文件输出协议有助于避免截断和格式错误，应该保留。

但很多正确变更天然需要同时修改：

- 实现；
- 测试；
- schema；
- 调用方；
- `__init__.py` 导出。

如果每写一个文件就立刻把它当成完整任务状态，仓库会短暂处于不一致状态。

建议：

> **单轮只输出一个文件，但多个文件组成一个 change set。change set 完成后再进行权威测试与提交。**
> 

例如：

```
ChangeSet CS-17
1. 修改 combat/service.py
2. 修改 combat/result.py
3. 修改 tests/test_combat.py
4. compile 每个文件
5. 全部完成后运行测试
6. 成功则原子提交，失败则回滚或继续修复
```

即：

- 单文件是**传输协议**；
- change set 是**一致性边界**。

## 6. `max_file_lines=400` 太武断

400 行可以作为规划警报，但不应该硬判失败。

合理判断还需考虑：

- 语言；
- 文件类型；
- 是否为数据表/协议定义；
- 是否为测试；
- 圈复杂度；
- public symbols 数；
- 模型单次可靠输出长度。

更可靠的限制是：

```
max_output_chars
max_public_symbols
max_cyclomatic_complexity
max_change_hunks
```

而不是只看行数。

## 7. Failure classifier 不能只读错误字符串

仅从 observation/traceback 分类会出现歧义：

- 调用方传错参数，却在依赖内部报错；
- fixture 初始化失败，被误判成目标模块失败；
- 全局状态污染，让另一测试随机失败；
- 测试顺序相关；
- 并行任务同时改工作区。

分类器应该同时读取确定性元数据：

```python
FailureEvidence:
    exit_code
    failed_nodeids
    collection_errors
    traceback_frames
    changed_files
    task_owned_files
    dependency_files
    previously_passing_tests
    first_bad_test
    contract_test_failures
    baseline_commit
```

然后先做规则分类；只有规则无法确定时，才让模型辅助判断。

---

# 三、文档遗漏的真正大杠杆

## 1. 事务工作区与自动回滚

这是我认为比 Broker 更重要、而蓝图没有充分覆盖的一项。

当前 v16 直接在共享 workspace 中写文件。虽然语法错误会在落盘前拦截，但**语法正确、逻辑错误的文件仍会覆盖上一版**。

建议每个任务使用：

- Git 分支/worktree；或者
- 临时 shadow workspace；或者
- 文件级 snapshot。

流程：

```
建立任务快照
→ coder 修改
→ compile
→ targeted tests
→ impacted tests
→ 契约测试
→ 合并到主工作区
```

如果任务耗尽返工次数：

```
回滚到任务开始前快照
```

否则一个失败任务可能污染后续任务，让 failure classifier 得到错误因果关系。

## 2. 分层测试，而不是只跑任务测试或最后全量测试

推荐四层：

1. **L0 静态闸门**
    - compile
    - import
    - lint/type check，可选
2. **L1 当前任务测试**
    - 最快定位
3. **L2 影响测试**
    - 当前模块调用者
    - 依赖/被依赖模块契约测试
    - 上次相关失败测试
4. **L3 全量回归**
    - 每完成若干任务；
    - 每个里程碑；
    - 修改核心接口后；
    - 项目最终验收。

不能只等最终集成任务才发现前面十几个 DONE 任务互相冲突。

## 3. 影响图比简单 dependency closure 更重要

需要构建一个持续更新的 `ImpactGraph`：

```
文件 → 导入模块
文件 → 定义符号
符号 → 调用符号
测试 → 覆盖/引用符号
任务 → 拥有文件
契约 → 约束符号
失败 → traceback 符号
```

修复某个符号时，才能计算：

```
必须给 coder 的上下文
必须执行的测试
可能需要重开的任务
```

仅沿 `task.deps + import` 求闭包不够，因为：

- `task.deps` 是 Planner 猜的；
- import 只说明模块依赖，不说明实际使用哪个符号；
- 插件、注册表、回调、事件总线和动态导入不容易被静态 import 分析捕获。

## 4. 动态重规划

目前 Planner 是一次性生成任务 DAG。对 1 万行项目，这通常是不够的。

应设置重规划触发器：

- 同一任务连续两次非格式失败；
- 需要修改已冻结接口；
- 文件规模或复杂度超限；
- 出现循环依赖；
- 集成测试暴露计划中不存在的共享抽象；
- 某任务影响超过 N 个模块。

重规划不是重新生成整个项目，而是输出局部 patch：

```json
{
  "split_task": "T17",
  "new_tasks": [...],
  "supersede": ["T17"],
  "interface_changes": [...],
  "dependency_changes": [...]
}
```

这比让 coder 在错误任务边界内继续返工更重要。

## 5. 并发任务隔离

v16 会把无依赖任务并发放进同一个工作区。规模大以后，即使目标文件不同，也可能：

- 同时跑全局 pytest；
- 同时读取对方尚未完成的中间状态；
- 修改共享导出或配置；
- 产生顺序相关失败。

如果继续并发，建议每个任务独立 worktree，测试通过后再串行合并。否则在定位集成失败阶段，应优先关闭并发。

---

# 四、我建议的修正版架构

## 第 0 层：稳定项目状态

持久化：

```
WORLD_SPEC
CONTRACTS
INTERFACES
TASK_GRAPH
IMPACT_GRAPH
TEST_HISTORY
CHANGESETS
```

## 第 1 层：确定性最小充分上下文

每次 coder 固定得到：

```
1. 输出/动作协议
2. task detail + acceptance
3. target file 当前内容
4. WORLD_SPEC 中关联规则
5. 当前任务行为契约
6. 直接依赖的结构签名
7. 当前 change set manifest
```

## 第 2 层：失败策略扩充

根据失败类型机械增加：

| 失败 | 追加内容 |
| --- | --- |
| format | 协议和原始错误，不追加代码 |
| syntax | 出错文件、错误行附近 |
| collection | 测试文件、pytest 收集规则 |
| logic_own | 实现、失败测试、任务契约 |
| interface | 定义点、调用点、边界契约 |
| integration | traceback 路径上的实现片段 |
| regression | 本次 diff、此前通过的测试、受影响接口 |
| unknown | 一阶影响图 + 进入探索阶段 |

## 第 3 层：Broker 只做排序和扩充建议

Broker 输出：

```json
{
  "add_ids": [],
  "priority_ids": [],
  "focus_note": "",
  "confidence": "high|medium|low"
}
```

不让它决定完整 pack。

当 `confidence=low` 时，不是立即灌全部上下文，而是让 coder/诊断 agent 先做最多三次探索。

## 第 4 层：有限文本工具协议

即使没有 function call，也可以定义：

```json
{"action":"read_file","path":"src/x.py","start":1,"end":240}
{"action":"grep","query":"apply_damage(","paths":["src"]}
{"action":"get_signature","symbol":"CombatService.resolve"}
{"action":"find_callers","symbol":"CombatService.resolve"}
{"action":"show_test","nodeid":"tests/test_combat.py::test_death"}
```

每次只允许一个探索动作，orchestrator 执行后返回结果。

这比开放式“你还想看什么？”更稳定。

## 第 5 层：单文件输出、change set 提交

```
EXPLORE
→ WRITE file A
→ compile A
→ WRITE file B
→ compile B
→ targeted tests
→ impacted tests
→ commit/rollback
```

## 第 6 层：里程碑全量回归与局部重规划

每完成一个 bounded context，例如：

- world；
- inventory；
- combat；
- dialogue；
- save/load；

执行一次全量回归。若失败，不直接扔给最后一个任务，而是根据 `git diff + first bad milestone` 定位引入回归的 change set。

---

# 五、推荐实施顺序

原文把 Broker 放在 P2 是对的，但我会调整具体顺序。

## P0：先修复明显负优化

1. repair 不再删除 WORLD_SPEC、相关契约和依赖签名；
2. 引入结构化 WORLD_SPEC；
3. AST 签名索引；
4. 失败测试源码和 traceback 文件强制进入上下文；
5. 删除 attempts 决定上下文大小的主逻辑。

先不要接 Broker。

## P1：建立正确性隔离

1. change set；
2. 任务前 snapshot；
3. 失败自动回滚；
4. targeted → impacted → milestone 全量测试；
5. 接口变更申请；
6. 动态重开受影响任务。

这一步对突破大项目规模的贡献很可能高于 Broker。

## P2：失败分类和探索工具

1. 结构化 FailureEvidence；
2. 规则优先分类；
3. `grep/get_signature/find_callers`；
4. 显式 EXPLORE 状态；
5. 最多三次探索动作。

## P3：Context Broker

在已经拥有高质量候选集和影响图后，才让强模型：

- 排序；
- 写 focus note；
- 增加候选；
- 辅助 unknown failure 诊断。

如果候选集本身不可靠，Broker 只会更聪明地整理错误材料。

---

# 最终判断

**这份文档不是“错误方案”，而是一份抓对主要症状、但对工程一致性机制考虑不足的方案。**

可以直接采纳的核心是：

- WORLD_SPEC；
- 确定性上下文地板；
- traceback 驱动上下文；
- Broker 不能删地板；
- 单文件传输协议；
- 显式 pull；
- 结构化契约。

不要直接照搬的部分是：

- Broker 失败就发送所有候选；
- 把 AST 签名当作充分契约；
- DONE 后绝对冻结接口；
- 只检查 signature 的契约测试；
- 400 行硬限制；
- 单文件等于单任务/单事务；
- 仅凭 traceback 文本分类；
- 认为 Context Broker 本身足以突破 1 万行。

一句话概括：

> **你需要的不是“永远恰到好处的一次性 prompt”，而是“即使第一次上下文不够，也能通过确定性证据、有限探索、隔离修改和分层回归逐步收敛”的控制系统。**
> 

没有 function call 只意味着工具协议要自己实现，并不妨碍实现这个控制系统。你现有 v16 的动作解析、沙盒、语法预检、pytest 闸门、持久化任务板已经是不错的底座；下一阶段应把优化重心从“继续打磨 prompt 格式”转向**状态管理、影响分析、事务化变更和回归定位**。