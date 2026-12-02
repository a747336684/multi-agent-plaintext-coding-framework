# 多 Agent 编码框架控制面升级指南 · 面向 LLM coder

<aside>
🏗️

**本页用途**：给 LLM coder 作为工程控制面施工指南，把当前 `two_agent_framework_optimized_v16` 从「1k 行项目可用的输出协议优化器」升级为「可稳定推进 1w～数万行代码项目的工程控制系统」。本指南综合了原施工蓝图、方案评价和对 v16 代码框架的再分析。

</aside>

**核心结论**：

> 不要继续把问题定义成「如何一次性给 LLM 恰到好处的上下文」。
> 

> 1w+ 行项目里，这个目标本身不可稳定实现。
> 

> 应该把系统升级为：**即使第一次上下文不完美，也能通过确定性证据、有限探索、事务隔离、影响测试、契约治理和局部重规划持续收敛的控制系统。**
> 

---

## 0. 背景与定位

### 0.1 当前 v16 已经解决了什么

当前 `two_agent_framework_optimized_v16` 已经把 1k 行级项目的主要失败处理得比较好：

- `FILE:` 完整文件输出协议；
- `salvage_file_blocks` 从 markdown 代码块抢救文件；
- converter agent 兜底转换非协议输出；
- 写入前 `compile()` 语法预检；
- 测试不过直接回灌，不浪费 reviewer 调用；
- `project.json` 任务板断点续跑；
- `allowed_write_paths` 防止任务越界写文件；
- `Workspace.write_file()` 防止新文件删掉已有顶层定义；
- 并发任务调度；
- transcript 全量日志；
- API / 上游异常与任务失败区分。

这些优化主要解决的是：

```
模型输出格式问题
拒答 / 工具幻觉
代码块解析失败
把命令写进 .py
语法错误覆盖旧文件
缺文件但模型声称 done
测试文件不可收集
```

所以它能稳定完成 1k 行级别项目，是合理的。

### 0.2 为什么 1w 行文字游戏会负优化

1w+ 行文字游戏的主导失败已经不是输出协议，而是：

```
局部实现正确
但跨文件语义错了
共享状态机错了
世界规则被破坏
接口行为漂移
回归测试太晚发现
错误版本污染后续任务
原始任务 DAG 边界本身不对
```

当前 v16 的 repair 逻辑大致是：

```python
if step >= 1:
    obs = compact_observation(...)
    dump = _task_context(task, ...)
    return coder_repair_messages(task, obs, dump, feedback=fb)
```

而 `coder_repair_messages()` 主要给：

- 上一步失败 observation；
- 当前任务；
- 目标文件；
- 验收标准；
- 当前目标文件内容；
- reviewer feedback。

它不稳定提供：

- 全局世界规则；
- 结构化契约；
- 依赖签名；
- 调用方 / 被调用方；
- 相关接口；
- 影响测试；
- 本次 diff；
- 已完成任务冻结行为；
- 全局状态机和存档语义。

这对格式错误、语法错误、缺文件有效；但对文字游戏这类横切状态密集项目，会导致：

> **模型在 repair 阶段看不到真正因果链，只能局部修补，结果表现更差。**
> 

因此，这不是偶然 bug，而是架构边界。

---

## 1. 可控多 Agent 编码项目应该怎么做

严格的软件工程控制面不会依赖「一次 prompt 恰好包含所有上下文」。它依赖的是：

```
需求分层
架构边界
接口契约
版本控制
分支隔离
代码评审
CI/CD
分层测试
回归定位
影响分析
观测日志
变更审批
回滚机制
重构 / 迁移流程
```

对应到 LLM 编码系统，也应从 prompt 技巧升级为工程控制：

| 工业实践 | LLM 编码系统对应物 |
| --- | --- |
| 需求规格 | GOAL + WORLD_SPEC + CONTRACTS |
| 架构设计 | 任务 DAG + bounded context + module ownership |
| 接口文档 | [INTERFACES.md](http://INTERFACES.md)  • frozen public signatures |
| feature branch | ChangeSet / shadow workspace / git worktree |
| code review | Reviewer + deterministic gates |
| CI | L0/L1/L2/L3 分层测试 |
| 依赖图 | ImpactGraph |
| 回归定位 | test history + diff + first bad changeset |
| 接口变更 RFC | interface_change_request |
| 热修 / 回滚 | snapshot restore / changeset rollback |
| observability | transcript + FailureEvidence + metrics dashboard |

**核心升级方向**：

```
从 Prompt Optimizer
升级为 Project Control System
```

---

## 2. 总体目标架构

最终目标架构：

```
┌───────────────────────────────────────────────────────────┐
│ Planner                                                    │
│ - 产出任务 DAG                                             │
│ - 产出 WORLD_SPEC                                          │
│ - 产出 contracts.json                                      │
│ - 产出 bounded contexts / milestones                       │
└───────────────────────────┬───────────────────────────────┘
                            ↓
┌───────────────────────────────────────────────────────────┐
│ Project Knowledge Layer                                    │
│ - ContextIndex                                             │
│ - ImpactGraph                                              │
│ - INTERFACES.md                                            │
│ - TEST_HISTORY                                             │
│ - CHANGESETS                                               │
└───────────────────────────┬───────────────────────────────┘
                            ↓
┌───────────────────────────────────────────────────────────┐
│ Task Execution Layer                                       │
│ - deterministic context floor                              │
│ - failure-driven context expansion                         │
│ - optional Context Broker                                  │
│ - limited textual pull protocol                            │
└───────────────────────────┬───────────────────────────────┘
                            ↓
┌───────────────────────────────────────────────────────────┐
│ ChangeSet Sandbox                                          │
│ - shadow workspace / git worktree / file snapshot           │
│ - single-file output protocol                              │
│ - compile before write                                     │
│ - commit or rollback                                       │
└───────────────────────────┬───────────────────────────────┘
                            ↓
┌───────────────────────────────────────────────────────────┐
│ Quality Gates                                              │
│ - L0 compile/import/static gate                            │
│ - L1 task tests                                            │
│ - L2 impacted tests                                        │
│ - contract tests                                           │
│ - L3 milestone/full regression                             │
└───────────────────────────┬───────────────────────────────┘
                            ↓
┌───────────────────────────────────────────────────────────┐
│ Failure Handling                                           │
│ - FailureEvidence                                          │
│ - failure_classifier                                       │
│ - targeted repair context                                  │
│ - interface change request                                 │
│ - local replanning                                         │
└───────────────────────────────────────────────────────────┘
```

---

## 3. 架构原则

### P-01：不要追求一次性完美上下文

错误目标：

```
让 LLM 每次都只拿到恰到好处的上下文
```

正确目标：

```
让系统在上下文不完美时仍能安全探索、定位、修复、测试、回滚、重规划
```

### P-02：上下文地板必须确定性生成

任何 coder 调用，包括 repair，都必须有确定性地板：

```
1. 输出协议
2. 当前任务 detail / acceptance / target files
3. 当前目标文件内容
4. WORLD_SPEC 相关规则
5. 当前任务相关 contracts
6. 直接依赖 public signatures
7. 当前 ChangeSet manifest
8. 若有失败：FailureEvidence 摘要
```

Context Broker 只能增加、排序、标注，不能删除地板。

### P-03：attempts 只能做预算，不应决定上下文

错误做法：

```python
if task.attempts >= 1:
    use_full_context()
```

正确做法：

```python
failure = classify(FailureEvidence)
context = deterministic_floor + failure_policy[failure.kind]
```

`attempts` 只用于：

- 熔断；
- 预算；
- 触发重规划；
- 标记 blocked；
- 限制探索次数。

### P-04：单文件是传输协议，ChangeSet 才是事务边界

保留单文件完整输出：

```
FILE: src/x.py
```

完整内容

```

```

但不要把单文件当成任务事务。

正确模型：

```
一个 ChangeSet 可以包含多个文件
一轮只让模型写一个文件
所有文件完成后统一测试
测试通过才提交
失败耗尽则整体回滚
```

### P-05：语法正确不等于可以污染工作区

当前 v16 已能防止语法错误覆盖文件，但语法正确的逻辑错误仍会污染共享 workspace。

工程化做法：

```
task start
→ snapshot / shadow workspace / git worktree
→ coder writes
→ compile
→ targeted tests
→ impacted tests
→ contract tests
→ commit or rollback
```

### P-06：接口冻结不是永远不能改

要冻结的是：

```
未经声明不得破坏已发布接口
```

不是：

```
接口永远不能变化
```

接口变化必须走 `interface_change_request`，自动找调用者、重开任务、更新契约与测试。

### P-07：测试必须分层，不应只跑当前任务测试

当前任务测试通过，只说明局部行为可能正确。

1w+ 项目需要：

```
L0 compile/import/static
L1 task tests
L2 impacted tests
contract tests
L3 milestone/full regression
```

### P-08：Planner 不是一次性真理

大项目初始 DAG 一定会错。系统必须支持局部重规划：

```
split task
supersede task
add dependency
modify interface
reopen affected tasks
```

---

## 4. 新增 / 改造文件清单

| 文件 | 状态 | 职责 |
| --- | --- | --- |
| `project.py` | 改造 | 扩展 Task / ProjectState 数据结构 |
| `agents.py` | 改造 | Planner / Coder / Reviewer / Broker / Replanner 提示词 |
| `orchestrator.py` | 大改 | 从 prompt retry 控制器升级为项目执行控制器 |
| `tools.py` | 改造 | 新增 grep / signature / caller 等文本工具动作 |
| `context_index.py` | 新增 | AST 签名、依赖闭包、候选菜单、确定性上下文地板 |
| `failure_classifier.py` | 新增 | 结构化失败归因 |
| `changeset.py` | 新增 | 任务级事务、snapshot、shadow workspace、commit/rollback |
| `impact_graph.py` | 新增 | 文件、符号、测试、任务、契约之间的影响关系 |
| `interfaces.py` | 新增 | 接口冻结、契约测试生成、接口变更申请 |
| `quality_gates.py` | 新增 | L0/L1/L2/L3 分层测试执行 |
| `replanner.py` | 新增 | 局部重规划、任务拆分、DAG patch |
| `context_broker.py` | 新增，后置 | 强模型上下文策展，只增不减 |
| `metrics.py` | 新增 | 成功率、失败类型、返工次数、回归率统计 |

---

## 5. 数据结构设计

### 5.1 Task

```python
@dataclass
class Task:
    id: str
    title: str
    detail: str = ""
    files: list[str] = field(default_factory=list)
    deps: list[str] = field(default_factory=list)
    acceptance: str = ""
    test_cmd: str = ""
    status: str = STATUS_TODO
    attempts: int = 0
    infra_failures: int = 0
    feedback: str = ""

    # 新增：上下文与契约
    contract_ids: list[str] = field(default_factory=list)
    world_rule_ids: list[str] = field(default_factory=list)
    public_symbols: list[str] = field(default_factory=list)
    owned_symbols: list[str] = field(default_factory=list)

    # 新增：规划与复杂度
    milestone: str = ""
    bounded_context: str = ""
    max_output_chars: int = 24000
    max_public_symbols: int = 20
    max_change_hunks: int = 8

    # 新增：变更治理
    changeset_id: str = ""
    reopened_by: list[str] = field(default_factory=list)
    superseded_by: str = ""
```

### 5.2 ProjectState

```python
@dataclass
class ProjectState:
    goal: str
    global_test_cmd: str = "pytest -q"
    tasks: list[Task] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)
    path: str = "project.json"

    # 新增：项目知识层
    world_spec: dict = field(default_factory=dict)
    contracts: dict = field(default_factory=dict)
    frozen_interfaces: dict = field(default_factory=dict)
    impact_graph: dict = field(default_factory=dict)
    test_history: list[dict] = field(default_factory=list)
    changesets: dict = field(default_factory=dict)
    milestones: list[dict] = field(default_factory=list)
```

### 5.3 WORLD_SPEC

不要写成散文，写成稳定 ID 规则：

```json
{
  "rules": [
    {
      "id": "WS-STATE-01",
      "title": "State mutation boundary",
      "text": "所有游戏状态变更只能通过 Command / Service 层执行，不允许 UI 或 serializer 直接改 domain state。",
      "scope": "global"
    },
    {
      "id": "WS-TIME-01",
      "title": "Tick advancement",
      "text": "每个玩家 action 成功完成后推进一个 tick；查询、预览、非法 action 不推进 tick。",
      "scope": "global"
    },
    {
      "id": "WS-SAVE-01",
      "title": "Save schema",
      "text": "存档必须包含 schema_version、world_time、rng_state、entity registry、active quests。",
      "scope": "save_load"
    }
  ]
}
```

### 5.4 CONTRACTS

```json
{
  "clauses": [
    {
      "id": "C-COMBAT-01",
      "scope": "module",
      "module": "src/combat/service.py",
      "kind": "behavior",
      "symbols": ["CombatService.resolve_attack"],
      "text": "resolve_attack 必须返回 CombatResult，并产生 DamageApplied / EntityDefeated 领域事件；不得直接输出 UI 文本。"
    },
    {
      "id": "C-SAVE-02",
      "scope": "module",
      "module": "src/save/manager.py",
      "kind": "invariant",
      "symbols": ["SaveManager.save", "SaveManager.load"],
      "text": "save/load round trip 后 world_time、rng_state、entity ids、quest states 必须保持一致。"
    }
  ]
}
```

### 5.5 FailureEvidence

```python
@dataclass
class FailureEvidence:
    exit_code: int
    command: str
    raw_output_tail: str

    failed_nodeids: list[str] = field(default_factory=list)
    collection_errors: list[str] = field(default_factory=list)

    traceback_paths: list[str] = field(default_factory=list)
    traceback_symbols: list[str] = field(default_factory=list)
    traceback_frames: list[dict] = field(default_factory=list)

    changed_files: list[str] = field(default_factory=list)
    task_files: list[str] = field(default_factory=list)
    dependency_files: list[str] = field(default_factory=list)

    previously_passing_tests: list[str] = field(default_factory=list)
    first_bad_test: str | None = None
    contract_test_failures: list[str] = field(default_factory=list)

    baseline_changeset: str | None = None
    current_changeset: str | None = None
    diff_summary: str = ""
```

### 5.6 FailureInfo

```python
@dataclass
class FailureInfo:
    kind: str
    implicated_symbols: list[str]
    implicated_paths: list[str]
    required_context_kinds: list[str]
    tail: str
    confidence: str
```

`kind` 可选：

```
format
syntax
collection
logic_own
interface
integration
regression
contract
planner_boundary
unknown
none
```

---

## 6. Planner 改造

### 6.1 Planner 输出

Planner 不再只输出：

```json
{"contracts": "...", "tasks": [...]}
```

而是输出：

```json
{
  "world_spec": {
    "rules": [...]
  },
  "contracts": {
    "clauses": [...]
  },
  "milestones": [
    {"id": "M1", "title": "core world model", "test_cmd": "pytest -q tests/core"},
    {"id": "M2", "title": "combat and events", "test_cmd": "pytest -q tests/combat tests/events"}
  ],
  "tasks": [...]
}
```

### 6.2 Planner 提示词重点

Planner 必须被要求：

```
1. 先定义 bounded contexts；
2. 再定义 WORLD_SPEC；
3. 再定义 contracts；
4. 再拆任务 DAG；
5. 每个任务必须声明：
   - files
   - deps
   - contract_ids
   - world_rule_ids
   - acceptance
   - test_cmd
   - milestone
6. 大任务必须拆；
7. 不允许把多个 bounded context 混入一个任务；
8. 接口契约只写可观察行为，不写实现细节；
9. WORLD_SPEC 只写跨模块不变量；
10. tasks 中不得重复长篇背景。
```

---

## 7. Context Index

### 7.1 目标

用机械手段生成上下文候选集，替代 `_task_terms()` 关键词切片。

### 7.2 必须实现的函数

```python
def extract_signatures(py_source: str) -> list[dict]:
    """
    用 ast 抽取：
    - top-level class
    - top-level def
    - class methods
    - function signature
    - first docstring paragraph
    - exported symbols if __all__ exists

    语法错误时降级为正则，不得中断主流程。
    """
```

```python
def dependency_closure(task: Task, state: ProjectState, ws) -> list[str]:
    """
    沿：
    - task.deps
    - import graph
    - contracts symbols
    - previous traceback paths

    求当前任务直接依赖文件。
    默认只取一阶依赖；unknown / integration failure 时扩大。
    """
```

```python
def build_candidate_menu(
    task: Task,
    state: ProjectState,
    ws,
    failure: FailureInfo | None
) -> list[dict]:
    """
    生成封闭候选菜单。
    Broker 和 coder 只能引用菜单 ID，不能发明路径。
    """
```

候选项示例：

```json
{
  "id": "sig:src/events.py",
  "kind": "dep_signature",
  "path": "src/events.py",
  "tokens_est": 280,
  "summary": "EventBus, DomainEvent, emit, subscribe",
  "payload": "..."
}
```

候选来源：

```
world_rule
contract_clause
own_file
own_test
dep_signature
dep_body
caller_signature
caller_body
traceback_symbol
frozen_interface
contract_test
diff_summary
sibling_style
test_history
```

```python
def deterministic_floor(task, state, ws, failure) -> list[str]:
    """
    永远包含：
    - task detail / acceptance
    - task target files
    - related WORLD_SPEC rules
    - related contracts
    - direct dependency signatures
    - current ChangeSet manifest
    - if failure: FailureEvidence tail
    """
```

### 7.3 render_pack

```python
def render_pack(menu, include_ids, order=None, focus_note="") -> str:
    """
    输出给 coder 的上下文。
    最重要内容靠前：
    - focus_note
    - failure summary
    - world rules
    - contracts
    - target file
    - dependency signatures
    - selected bodies/tests
    """
```

---

## 8. Failure Classifier

### 8.1 分类规则

| kind | 信号 | 追加上下文 |
| --- | --- | --- |
| `format` | 无 FILE / JSON 解析失败 / 拒答 | 协议示例；不追加依赖代码 |
| `syntax` | SyntaxError / compile failed | 出错文件 + 出错行附近 |
| `collection` | pytest exit 5 / no tests ran | 测试文件 + pytest 收集规则 |
| `logic_own` | 当前任务测试 AssertionError | 当前实现 + 失败测试 + 相关行为契约 |
| `interface` | ImportError / AttributeError / TypeError signature mismatch | 定义点 + 调用点 + frozen interface |
| `integration` | traceback 穿过多个模块 | traceback 路径上的 signatures + 关键 body 片段 |
| `regression` | 此前通过的测试转红 | 本次 diff + first bad changeset + affected contract |
| `contract` | contract test failed | [INTERFACES.md](http://INTERFACES.md)  • contract test + changed symbol |
| `planner_boundary` | 任务要求与文件边界冲突 | 任务 DAG 局部 + 触发 replanner |
| `unknown` | 规则无法判断 | 一阶 ImpactGraph + 允许 limited explore |

### 8.2 实现原则

1. 规则优先；
2. LLM 只辅助 unknown；
3. 分类器读取结构化 FailureEvidence，不只读字符串；
4. 输出必须可解释；
5. 分类结果写入 transcript 和 metrics。

---

## 9. 文本版 Function Calling：有限 Pull 协议

上游 API 没有 function call 不是致命问题。

function call 的本质是：

```
模型输出受限动作
orchestrator 校验
orchestrator 真执行
observation 回灌
```

你已经有 `read_file` / `run` / `write_file` 基础，只需扩展。

### 9.1 新增动作

```json
{"type": "grep", "query": "resolve_attack(", "paths": ["src"]}
```

```json
{"type": "get_signature", "symbol": "CombatService.resolve_attack"}
```

```json
{"type": "find_callers", "symbol": "emit_event"}
```

```json
{"type": "show_test", "nodeid": "tests/test_save.py::test_roundtrip"}
```

```json
{"type": "request_context", "ids": ["body:src/events.py", "contract:C-EVENT-02"]}
```

### 9.2 Explore 阶段规则

```
EXPLORE 阶段：
- 只允许 read_file / grep / get_signature / find_callers / show_test / request_context
- 每轮只允许一个动作
- 最多 3 轮
- 禁止写文件
- 禁止声称已运行测试
```

### 9.3 Write 阶段规则

```
WRITE 阶段：
- 每轮只输出一个完整 FILE
- 不输出 diff
- 不输出解释
- 不输出多个文件
- 不允许写非 ChangeSet 文件
```

### 9.4 Test 阶段规则

```
TEST 阶段：
- 只由 orchestrator 运行
- 不信任模型自述
- 所有测试结果写入 FailureEvidence / TestHistory
```

---

## 10. ChangeSet 事务系统

### 10.1 为什么需要 ChangeSet

当前 v16 直接写共享 workspace。

虽然语法错误不会落盘，但语法正确的逻辑错误仍会污染项目，导致后续任务建立在错误版本之上。

### 10.2 最小实现：文件 snapshot

```python
class FileSnapshot:
    files: dict[str, str | None]

def snapshot_files(paths: list[str]) -> FileSnapshot:
    ...

def restore_snapshot(snapshot: FileSnapshot) -> None:
    ...
```

任务开始：

```python
affected = task.files + dependency_files + generated_contract_tests
snapshot = snapshot_files(affected)
```

任务失败耗尽：

```python
restore_snapshot(snapshot)
```

### 10.3 更好实现：shadow workspace

```
main workspace
  ↓ copy / overlay
task shadow workspace
  ↓ coder writes
  ↓ tests
commit back to main
```

### 10.4 最佳实现：git worktree

```
main branch
task/T17 branch
task/T18 branch
merge serially after tests pass
```

### 10.5 ChangeSet 数据结构

```python
@dataclass
class ChangeSet:
    id: str
    task_id: str
    base_revision: str
    status: str  # open | testing | committed | rolled_back
    files: list[str]
    writes: list[dict]
    diff_summary: str
    tests_run: list[dict]
    created_at: str
    committed_at: str | None = None
```

### 10.6 ChangeSet 生命周期

```
begin_changeset(task)
  ↓
for each file:
    ask coder for one full file
    compile candidate
    write to shadow
  ↓
run L0
run L1
run L2
run contract tests
  ↓
if pass:
    commit_changeset
    update interfaces
    update impact graph
else if attempts left:
    classify failure
    repair within same changeset
else:
    rollback_changeset
    maybe replanning
```

---

## 11. 单文件输出协议

### 11.1 保留现有 FILE 协议

```
FILE: src/combat/service.py
```

from **future** import annotations

...

```

```

### 11.2 改为「点名下一个文件」

orchestrator 不再让 coder 一次输出所有目标文件，而是：

```
现在只输出这个文件：
src/combat/service.py
```

### 11.3 文件顺序

ChangeSet manifest 决定顺序：

```
1. domain types / result objects
2. service implementation
3. tests
4. exports
5. fixtures / integration tests
```

### 11.4 复杂度限制

不要硬用 `max_file_lines=400`。

改成多指标：

```
max_output_chars
max_public_symbols
max_cyclomatic_complexity
max_change_hunks
max_file_responsibilities
```

超过阈值时触发：

```
planner_boundary failure
→ replanner split task
```

---

## 12. ImpactGraph

### 12.1 目的

回答三个问题：

```
1. 当前任务需要哪些上下文？
2. 当前变更需要跑哪些测试？
3. 当前接口变化会影响哪些任务？
```

### 12.2 图结构

```
file -> imports
file -> defined symbols
file -> exported symbols
symbol -> callers
test -> imported modules
test -> referenced symbols
task -> owned files
contract -> constrained symbols
failure -> traceback symbols
changeset -> changed files
```

### 12.3 最小可用实现

1. AST 解析 import；
2. AST 收集 def/class；
3. `rg` 查符号调用；
4. 测试文件 import 哪个模块；
5. traceback 出现哪个文件；
6. contracts 绑定 symbols；
7. frozen_interfaces 绑定 modules。

### 12.4 impacted tests

```python
def impacted_tests(changed_files, impact_graph) -> list[str]:
    """
    返回：
    - 直接测试 changed modules 的测试
    - 测试 changed symbols caller 的测试
    - contract tests
    - 上次相关失败测试
    """
```

---

## 13. 分层质量闸门

### 13.1 L0：静态 / 编译 / 导入

```
- compile changed .py
- import changed modules
- optional: ruff / mypy / pyright
```

### 13.2 L1：当前任务测试

```
task.test_cmd
```

### 13.3 L2：影响测试

```
- impacted_tests(changed_files)
- contract tests for changed interfaces
- previously failed related tests
```

### 13.4 L3：里程碑 / 全量回归

触发条件：

```
- 一个 milestone 完成
- 修改核心接口
- 完成 N 个 ChangeSet
- integration failure
- 最终验收
```

### 13.5 失败归因

每次测试失败都生成：

```
FailureEvidence
FailureInfo
TestHistory row
```

不要只把 pytest output 字符串扔回模型。

---

## 14. 接口冻结与受控接口变更

### 14.1 DONE 后冻结接口

```python
def freeze_task_interface(task, state, ws):
    """
    - AST 抽取 public signatures
    - 写入 task.public_symbols
    - 更新 state.frozen_interfaces
    - 重生成 INTERFACES.md
    - 生成 contract tests
    """
```

### 14.2 [INTERFACES.md](http://INTERFACES.md)

```
# INTERFACES

## src/combat/service.py

- class CombatService
- def resolve_attack(self, attacker_id: str, target_id: str, command: AttackCommand) -> CombatResult
- def can_attack(self, attacker_id: str, target_id: str) -> bool
```

### 14.3 自动契约测试

基础结构契约：

```python
def test_combat_service_public_api():
    import inspect
    from src.combat.service import CombatService

    assert hasattr(CombatService, "resolve_attack")
    assert str(inspect.signature(CombatService.resolve_attack)) == "(self, attacker_id: str, target_id: str, command: AttackCommand) -> CombatResult"
```

行为契约不能只靠 AST，需要 Planner / Reviewer 生成：

```python
def test_resolve_attack_emits_damage_event():
    ...
```

### 14.4 接口变更申请

禁止 coder 静默破坏接口。需要输出：

```json
{
  "type": "interface_change_request",
  "symbol": "CombatService.resolve_attack",
  "old_signature": "...",
  "new_signature": "...",
  "reason": "...",
  "affected_callers": ["src/ai/combat_planner.py", "tests/test_combat.py"],
  "migration_plan": [
    "update caller A",
    "update contract C-COMBAT-01",
    "update contract tests"
  ]
}
```

orchestrator 处理：

```
1. 校验确实需要改接口；
2. 查找 callers；
3. 更新 contracts；
4. 重开受影响任务；
5. 更新 contract tests；
6. 重新跑 impacted tests。
```

---

## 15. 动态重规划

### 15.1 触发器

```
同一任务连续 2 次非 format 失败
同一任务连续 2 次 unknown failure
需要改 frozen interface
单文件复杂度超限
测试暴露任务边界错误
出现循环依赖
一个任务影响超过 N 个模块
milestone 回归无法定位到单文件
```

### 15.2 Replanner 输入

```
- 当前任务
- 失败历史
- FailureEvidence
- ImpactGraph 局部
- 当前 contracts
- affected files
- proposed interface changes
```

### 15.3 Replanner 输出

```json
{
  "plan_patch": {
    "supersede": ["T17"],
    "new_tasks": [
      {
        "id": "T17a",
        "title": "Extract combat result types",
        "files": ["src/combat/result.py", "tests/test_combat_result.py"],
        "deps": ["T10"],
        "contract_ids": ["C-COMBAT-01"],
        "world_rule_ids": ["WS-EVENT-01"]
      }
    ],
    "dependency_changes": [
      {"task": "T18", "add_deps": ["T17a"]}
    ],
    "contract_changes": [
      {"id": "C-COMBAT-01", "text": "..."}
    ],
    "reason": "Original task mixes result types, event emission and service orchestration."
  }
}
```

---

## 16. Context Broker：后置智能层

### 16.1 什么时候引入

不要在 P0 就接 Broker。

必须先有：

```
WORLD_SPEC
contracts.json
ContextIndex
FailureEvidence
ImpactGraph
deterministic_floor
candidate_menu
```

否则 Broker 只是基于自然语言猜上下文。

### 16.2 Broker 输入

```
- task summary
- stage: first_impl | repair | reviewer_rework | unknown_diagnostic
- FailureInfo
- attempt history summary
- candidate menu: id + kind + summary
```

注意：Broker 不看候选全文，只看菜单摘要。

### 16.3 Broker 输出

```json
{
  "context_pack": {
    "add_ids": ["body:src/events.py", "test:tests/test_events.py"],
    "priority_ids": ["world:WS-EVENT-01", "contract:C-EVENT-02"],
    "focus_note": "本次失败像是事件顺序与存档回放不一致。先看 WS-EVENT-01、C-EVENT-02，再看 SaveManager.load。",
    "confidence": "medium"
  }
}
```

### 16.4 orchestrator 强制规则

```python
final_include = floor_ids | failure_required_ids | broker.add_ids
```

Broker 不能删 floor。

不存在的 ID 丢弃并记录。

Broker 失败时不要直接全量灌入，按梯度降级：

```
1. floor
2. floor + failure mandatory
3. floor + direct dep bodies
4. floor + one-hop impact graph
5. unknown diagnostic explore
```

---

## 17. Coder Prompt 设计

### 17.1 Coder 总提示

```
[ROLE: CODER]

你在一个受控 ChangeSet 中工作。
你不能直接运行测试；测试由 orchestrator 执行。
你不能声称文件已写入；只有 FILE 协议会被系统写入。
你不能修改 ChangeSet manifest 外的文件。
你不能删除已有 public symbols，除非有 interface_change_request 并获准。
你必须遵守 WORLD_SPEC 和 CONTRACTS。
```

### 17.2 EXPLORE prompt

```
当前阶段：EXPLORE

只允许输出一个 JSON 动作：
- read_file
- grep
- get_signature
- find_callers
- show_test
- request_context

禁止输出 FILE。
禁止解释。
最多还有 {n} 次 explore。
如果已有足够信息，输出：
{"type": "ready_to_write"}
```

### 17.3 WRITE prompt

```
当前阶段：WRITE

现在只输出一个文件：

{target_file}

要求：
- 使用 FILE: 路径
- 输出完整文件内容
- 禁止 diff
- 禁止省略
- 禁止解释
- 禁止写其他文件
- 必须保留已有 public API，除非获准接口变更
```

### 17.4 REPAIR prompt

Repair 不再是「只看失败和目标文件」，而是：

```
[必须先看：失败摘要]
{FailureEvidence tail}

[失败分类]
kind={failure.kind}
implicated_paths={...}
implicated_symbols={...}

[修复约束]
- 不要盲目重写
- 先解释给自己根因，但最终只输出协议
- 若上下文不足，进入 EXPLORE
- 若需要改 frozen interface，输出 interface_change_request
```

---

## 18. Reviewer 改造

Reviewer 不应只是“测试绿后主观审查”。

它应关注：

```
- 是否违反 WORLD_SPEC
- 是否违反 contracts
- 是否新增隐式共享状态
- 是否绕过接口
- 是否硬编码测试
- 是否破坏可维护边界
- 是否需要新增任务
- 是否应该触发 replanner
```

Reviewer 输出：

```json
{
  "approved": false,
  "feedback": "...",
  "new_tasks": [],
  "replan_request": null,
  "interface_change_required": false,
  "contract_updates": []
}
```

规则：

```
exit != 0 必须不通过
exit == 0 时只能因真实行为/契约/验收/架构边界问题打回
不得因风格偏好打回
必须一次性列出所有可见真实问题
```

---

## 19. Orchestrator 主流程伪代码

```python
def run_task(task):
    cs = changesets.begin(task)

    try:
        for attempt in range(max_attempts):
            failure = None if attempt == 0 else classify(last_failure_evidence)

            menu = context_index.build_candidate_menu(task, state, ws, failure)
            floor = context_index.deterministic_floor(task, state, ws, failure)
            required = failure_required_context(failure)

            if use_broker:
                broker_pack = broker.curate(task, failure, menu)
                include = floor | required | broker_pack.add_ids
                focus = broker_pack.focus_note
            else:
                include = floor | required
                focus = ""

            context = render_pack(menu, include, focus_note=focus)

            for target_file in cs.next_files():
                maybe_explore(task, context, target_file)
                candidate = ask_coder_single_file(task, context, target_file)
                precheck_compile(candidate)
                cs.write(target_file, candidate)

            gate_result = quality_gates.run(task, cs)

            if gate_result.ok:
                reviewer_result = reviewer.review(task, cs, gate_result)
                if reviewer_result.approved:
                    cs.commit()
                    interfaces.freeze_task_interface(task)
                    impact_graph.update(cs)
                    state.mark_done(task)
                    return True

                if reviewer_result.replan_request:
                    replanner.apply(...)
                    cs.rollback()
                    return False

                last_failure_evidence = reviewer_result.to_failure_evidence()
                continue

            last_failure_evidence = gate_result.failure_evidence

            if should_replan(task, last_failure_evidence):
                replanner.apply(...)
                cs.rollback()
                return False

        cs.rollback()
        state.block_or_rework(task)
        return False

    except Exception:
        cs.rollback()
        raise
```

---

## 20. 实施路线

### Phase 0：立即修复负优化

目标：repair 不再失明。

改动：

```
- Planner 产出 WORLD_SPEC
- ProjectState 保存 world_spec
- Task 增加 world_rule_ids / contract_ids
- coder repair 固定包含 WORLD_SPEC + contracts + dep signatures
- attempts 不再作为上下文主控
```

暂不接 Broker。

验收：

```
- repair prompt 不再只含目标文件
- WORLD_SPEC 在 step>=1 仍存在
- 当前任务契约在 step>=1 仍存在
- 直接依赖签名在 step>=1 仍存在
```

### Phase 1：ContextIndex + FailureClassifier

目标：替代关键词切片和 attempts 扩上下文。

新增：

```
context_index.py
failure_classifier.py
```

改造：

```
_build_coder_messages()
_review_task()
_compact_observation()
```

验收：

```
- SyntaxError 只追加出错文件和行
- ImportError 追加定义点/调用点
- AssertionError 追加失败测试
- regression 追加 diff / frozen interface
```

### Phase 2：ChangeSet / Snapshot

目标：防止逻辑错误污染主工作区。

新增：

```
changeset.py
```

最低实现：

```
- 文件级 snapshot
- 失败耗尽 rollback
- changeset metadata
```

验收：

```
- 失败任务不会永久覆盖旧工作版本
- blocked 任务 rollback 后，依赖任务不受污染
```

### Phase 3：ImpactGraph + L2 Tests

目标：当前任务测试通过后，能发现影响面回归。

新增：

```
impact_graph.py
quality_gates.py
```

验收：

```
- changed file 能找到 impacted tests
- 修改接口后 contract tests 自动运行
- milestone 后跑 L3
```

### Phase 4：Interfaces + Contract Tests

目标：控制接口漂移。

新增：

```
interfaces.py
INTERFACES.md
tests/contract/
```

验收：

```
- DONE 后 public signatures 被记录
- 下游破坏接口会被 contract test 点名
- 需要改接口时生成 interface_change_request
```

### Phase 5：Dynamic Replanning

目标：任务边界错了时能局部改 DAG。

新增：

```
replanner.py
```

验收：

```
- 连续 unknown failure 触发局部重规划
- 大文件/大任务触发 split
- 接口变更能自动重开 affected tasks
```

### Phase 6：Context Broker

目标：在已有高质量候选集基础上提升上下文排序与聚焦。

新增：

```
context_broker.py
```

验收：

```
- Broker 不能删 floor
- Broker 幻觉 ID 被丢弃
- Broker 失败不破坏执行
- focus_note 能进入 coder prompt 顶部
```

---

## 21. 度量指标

### 21.1 成功率指标

```
task first-pass rate
task final success rate
mean attempts per done task
blocked task ratio
end-to-end completion LOC
milestone regression rate
```

### 21.2 失败类型指标

```
format failure %
syntax failure %
collection failure %
logic_own failure %
interface failure %
integration failure %
regression failure %
unknown failure %
```

目标：

```
format/syntax 维持低位
interface/integration/regression 明显下降
unknown 逐步下降
```

### 21.3 上下文指标

```
avg context tokens
floor token ratio
broker added token ratio
context miss count
explore count per task
```

注意：token 成本不是第一目标，但要观察上下文是否失控。

### 21.4 工程质量指标

```
changeset rollback count
impacted tests caught regressions
contract tests caught regressions
interface change requests
replanned tasks
```

---

## 22. A/B 测试建议

不要只跑端到端一次。

用 transcript 构建 replay benchmark：

```
同一批失败任务
同一 workspace snapshot
不同 context policy
比较修复成功率
```

对比组：

```
A: v16 当前 repair 瘦身
B: deterministic floor
C: deterministic floor + failure classifier
D: deterministic floor + failure classifier + broker
```

重点看：

```
integration
regression
interface
unknown
```

如果 Broker 只改善 format 类失败，价值有限。

---

## 23. 风险与兜底

| 风险 | 兜底 |
| --- | --- |
| WORLD_SPEC 太长 | 结构化 ID，只注入相关 rule |
| AST 解析失败 | 正则降级抽 def/class |
| ImpactGraph 不完整 | traceback + grep + test import 补充 |
| Broker 幻觉 | 封闭候选 ID；不存在即丢弃 |
| Broker 输出格式崩 | 跳过 Broker，使用 deterministic policy |
| ChangeSet 实现复杂 | 先做文件 snapshot，再升级 shadow/worktree |
| 接口冻结阻碍演进 | interface_change_request 机制 |
| 测试太慢 | L0/L1 每次跑，L2 按影响跑，L3 按 milestone 跑 |
| Planner 初始任务差 | 局部 replanning，不重做整个项目 |
| 并发污染因果 | 每任务独立 ChangeSet；合并串行化 |

---

## 24. 最终给 LLM coder 的施工要求摘要

如果把本页压缩成 coder 施工指令，就是：

```
你要把 v16 从 prompt retry 框架升级成确定性 LLM 编码控制系统。

优先级如下：

P0:
- 修复 repair 负优化；
- WORLD_SPEC 常驻；
- deterministic context floor；
- 不再用 attempts 决定上下文。

P1:
- 实现 context_index.py；
- 实现 failure_classifier.py；
- 用 FailureEvidence 驱动上下文。

P2:
- 实现 changeset.py；
- 文件 snapshot / rollback；
- 单文件输出仍保留，但 ChangeSet 才是事务。

P3:
- 实现 impact_graph.py；
- 实现 quality_gates.py；
- L0/L1/L2/L3 分层测试。

P4:
- 实现 interfaces.py；
- 冻结 public signatures；
- 生成 contract tests；
- 支持 interface_change_request。

P5:
- 实现 replanner.py；
- 支持局部任务拆分、DAG patch、受影响任务重开。

P6:
- 实现 context_broker.py；
- Broker 只能增加、排序、写 focus_note；
- Broker 不能删除 deterministic floor。

所有实现必须遵守：
- 无 function call 假设；
- 所有工具通过 JSON/FILE 文本协议；
- orchestrator 必须校验并执行动作；
- 不信任模型自述测试结果；
- 不让失败任务污染主工作区；
- 优先成功率，不优先 token 成本或速度。
```

---

## 25. 最终判断

当前 v16 的核心价值是：**输出协议和本地测试闸门已经打得很扎实**。

下一阶段不要继续在 prompt 精简上卷。  

它已经接近边际收益递减，并且在 1w 行文字游戏上出现了负优化。

真正应该做的是：

> **把系统从“让模型每次尽量听话”升级成“即使模型偶尔不知道、写错、看少、计划错，也能被工程控制系统限制影响、收集证据、定位问题、回滚错误、重开任务并继续推进”。**
> 

一句话：

> **1k 行靠输出协议；1w～数万行靠工程控制。**
> 

[多 Agent 编码框架 · 第二阶段独立施工规范（含 Codegen）](%E5%B7%A5%E4%B8%9A%E7%BA%A7%E5%A4%9A%20Agent%20%E7%BC%96%E7%A0%81%E6%A1%86%E6%9E%B6%E5%8D%87%E7%BA%A7%E6%8C%87%E5%8D%97%20%C2%B7%20%E9%9D%A2%E5%90%91%20LLM%20coder/%E5%B7%A5%E4%B8%9A%E7%BA%A7%E5%A4%9A%20Agent%20%E7%BC%96%E7%A0%81%E6%A1%86%E6%9E%B6%20%C2%B7%20%E7%AC%AC%E4%BA%8C%E9%98%B6%E6%AE%B5%E7%8B%AC%E7%AB%8B%E6%96%BD%E5%B7%A5%E8%A7%84%E8%8C%83%EF%BC%88%E5%90%AB%20Codegen%EF%BC%89%20110d03e80cc883e7b4458194d08e8da2.md)

[第二阶段增量施工方案 · 优化建议（修订补丁）](%E5%B7%A5%E4%B8%9A%E7%BA%A7%E5%A4%9A%20Agent%20%E7%BC%96%E7%A0%81%E6%A1%86%E6%9E%B6%E5%8D%87%E7%BA%A7%E6%8C%87%E5%8D%97%20%C2%B7%20%E9%9D%A2%E5%90%91%20LLM%20coder/%E7%AC%AC%E4%BA%8C%E9%98%B6%E6%AE%B5%E5%A2%9E%E9%87%8F%E6%96%BD%E5%B7%A5%E6%96%B9%E6%A1%88%20%C2%B7%20%E4%BC%98%E5%8C%96%E5%BB%BA%E8%AE%AE%EF%BC%88%E4%BF%AE%E8%AE%A2%E8%A1%A5%E4%B8%81%EF%BC%89%202e2d03e80cc882f1a32501ed60af8925.md)