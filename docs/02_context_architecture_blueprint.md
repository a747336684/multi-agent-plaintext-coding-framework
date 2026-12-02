# 两 Agent 编码框架 · 上下文架构升级（施工蓝图 · for LLM coder）

<callout icon="🎯">**本页用途**：给另一个编码模型（LLM coder）作为施工蓝图，把现有 `two_agent_framework_optimized_v16` 升级为「可稳定完成 1w+ 行代码」的架构。基线是 v16 现有模块：`orchestrator.py` / `agents.py` / `tools.py` / `project.py` / `n2a_client.py` / `run.py`。

**唯一优化目标**：任务执行成功率最大化。token 成本与响应速度均为次要，取舍一律偏向成功率。

**上游约束（不可假设改变）**：LLM 经受限纯文本网关暴露为 OpenAI 兼容 API，**无 function call、无 temperature、system 约束弱**。所有工具能力靠「JSON/FILE 动作协议 + orchestrator 真执行」实现。</callout>

## 0. 核心诊断（为什么要改）

当前 v16 用**单一旋钮（上下文大小）**在治两类此消彼长的失败：

| 项目规模 | 主导失败类型 | 现有策略是否有效 |
| --- | --- | --- |
| ~1k 行 | 格式 / 规范（模型能力够，只是没按协议吐） | 有效：精简上下文 + 置顶指令 |
| ~1w 行 | 集成失败 / 回归（目标文件孤立看是对的，但违反依赖接口假设或打破别处） | **失效甚至负优化**：`coder_repair_messages` 砍掉 goal/契约/依赖快照，恰好删掉了定位跨文件失败所需的证据 |

**结论**：不要再问「给多少上下文」。要把问题拆成两个正交子问题分别治——(A) 格式合规、(B) 上下文相关性——并把上下文从「push 猜测」改为「**确定性派生 + 失败驱动 + 强模型策展 + 可选 pull**」。

---

## 1. 目标架构总览

三层上下文装配，越往上越「聪明」，每层都有下层兜底：

```
┌─────────────────────────────────────────────────────────┐
│ 第 3 层  coder mid-task 主动 pull（read_file/grep 动作）      │  ← 第二道网
├─────────────────────────────────────────────────────────┤
│ 第 2 层  Context Broker（强模型策展：只增不减 / 排序 / 标注）    │  ← 智能层，可失败可退回
├─────────────────────────────────────────────────────────┤
│ 第 1 层  确定性地板（ast 签名 index + WORLD_SPEC + 契约 +      │  ← 永不缺失
│          traceback；由 failure_classifier 条件化）            │
└─────────────────────────────────────────────────────────┘
```

核心不变量：

1. **第 1 层是地板，任何上层都无权删减。** 这从结构上杜绝「精简上下文导致负优化」。
2. **Broker 只能加料 / 排序 / 标注，不能低于地板。** 存疑就纳入（偏 recall）；用排序+便签对抗注意力稀释，而非靠删减。
3. **Broker 失败 → 退回确定性全量 pack。** Broker 永远只锦上添花。
4. **规模问题回归为分解问题**：靠小文件 + 冻结接口，让「单个任务的完整上下文」天然就小。

---

## 2. 新增 / 改造文件清单

| 文件 | 状态 | 职责 |
| --- | --- | --- |
| `context_index.py` | 🆕 新增 | 确定性上下文 index：ast 抽签名、依赖闭包、候选菜单生成 |
| `failure_classifier.py` | 🆕 新增 | 解析 observation/traceback，输出失败类型 + 被点名符号 |
| `context_broker.py` | 🆕 新增 | Context Broker agent：在候选菜单上策展，输出 pack |
| `interfaces.py` | 🆕 新增 | 冻结接口 & 自动生成契约测试 |
| `agents.py` | ✏️ 改 | 新增 broker / world_spec 提示词；coder 提示词改为单文件协议 |
| `orchestrator.py` | ✏️ 改 | 重写 `_build_coder_messages`；接入三层装配、单文件循环、契约冻结 |
| `project.py` | ✏️ 改 | `Task` 增字段（见下）；`ProjectState` 存 world_spec、frozen interfaces |
| `tools.py` | ✏️ 改 | 复用现有解析；新增 broker pack 的 id-list 解析、单文件校验 |
| `run.py` | ✏️ 改 | 新增开关与模型配置（broker_model 等） |

---

## 3. 数据结构变更（`project.py`）

```python
@dataclass
class Task:
    id: str
    title: str
    detail: str = ""
    files: List[str] = field(default_factory=list)
    deps: List[str] = field(default_factory=list)
    acceptance: str = ""
    test_cmd: str = ""
    status: str = STATUS_TODO
    attempts: int = 0
    infra_failures: int = 0
    feedback: str = ""
    # 🆕 新增
    public_symbols: List[str] = field(default_factory=list)   # DONE 后冻结的公开签名（"def foo(a:int)->str" 级别）
    max_file_lines: int = 400                                  # 单文件行数上限；超出判为规划失败需拆分
    contract_ids: List[str] = field(default_factory=list)      # 本任务相关的契约条款 id

@dataclass
class ProjectState:
    goal: str
    global_test_cmd: str = "pytest -q"
    tasks: List[Task] = field(default_factory=list)
    history: List[dict] = field(default_factory=list)
    path: str = "project.json"
    # 🆕 新增
    world_spec: str = ""                                       # 蒸馏出的横切领域不变量（常驻上下文）
    frozen_interfaces: dict = field(default_factory=dict)      # {module_path: [signature,...]}，DONE 后由 ast 重生成
```

**契约结构化**：`CONTRACTS.md` 之外，Planner 额外产出结构化条款，落盘 `contracts.json`：

```json
{"clauses": [
  {"id": "C1", "scope": "global|module", "module": "src/x.py",
   "kind": "signature|behavior|boundary|error|invariant",
   "text": "仅写可观察行为/签名/边界/异常/跨模块接口，不写代码/教程/背景"}
]}
```

---

## 4. 第 1 层：确定性上下文 index（`context_index.py`）

**这是最大杠杆。** 用机械手段派生「对着依赖写代码时恰到好处的上下文 = 依赖的签名」，取代 v16 里 `_task_terms`/`_task_contracts` 的关键词切片。

必须实现的函数：

```python
def extract_signatures(py_source: str) -> list[dict]:
    """用 ast 抽取顶层 & 类内 def/class 的：名字、完整签名（含类型注解）、docstring 首段。
    不包含函数体。返回 [{"symbol": "Foo.bar", "signature": "def bar(self, x: int) -> str", "doc": "..."}]."""

def dependency_closure(task: Task, state: ProjectState, ws) -> list[str]:
    """沿 task.deps + 真实 import 分析，求出该任务依赖的文件闭包（去重、去自身）。
    import 分析：ast.parse 后收集 Import/ImportFrom，映射到仓库内文件。"""

def build_candidate_menu(task: Task, state: ProjectState, ws,
                         failure: "FailureInfo | None") -> list[dict]:
    """生成带 id 的候选菜单，每项形如：
    {"id": "sig:src/a.py", "kind": "dep_signature", "path": "src/a.py", "tokens_est": 120, "payload": "..."}
    候选来源（全部为真实存在的 artifact，Broker 只能从中选）：
      - dep_signature：每个依赖文件的签名 digest
      - dep_body：依赖文件的完整源码（按需，较贵）
      - contract_clause：contracts.json 里的条款（按 scope/module 关联）
      - world_spec：横切不变量（地板项，恒included）
      - own_file / own_test：本任务目标文件与测试当前内容
      - traceback_symbol：failure 点名符号所在文件的 signature+body 片段
      - sibling：同目录/同包的范例文件（用于风格对齐）
    """

def deterministic_floor(task, state, ws, failure) -> list[str]:
    """返回「地板」候选 id 列表：world_spec + 本任务相关 contract_clause + 依赖 signature +
    （若有失败）traceback_symbol。Broker 无权移除这些。"""
```

**关键要求**：

- 签名抽取必须容错：源码语法错误时降级为正则抽 `^(def|class|async def)`，不得抛异常中断主流程。
- 菜单每项带 `tokens_est`（粗估），供日志/度量用；**不用于裁剪**（成功率优先）。

---

## 5. 失败分类器（`failure_classifier.py`）

取代 v16 里 `_use_full_context` 的 `attempts >= N` 死板计数，改为**看 traceback 说话**。

```python
@dataclass
class FailureInfo:
    kind: str          # "format" | "syntax" | "collection" | "logic_own" | "integration" | "regression" | "none"
    implicated_symbols: list[str]   # traceback 点名的模块/函数/属性
    implicated_paths: list[str]
    tail: str          # 报错尾部（供置顶）

def classify(observation: str, task: Task, ws) -> FailureInfo:
    ...
```

分类 → 上下文策略映射：

| kind | 判定信号 | 需要的上下文（决定候选菜单权重） |
| --- | --- | --- |
| `format` | 协议解析不出 / 拒答标记 | 极小：仅协议指令 + 报错尾部 |
| `syntax` | SyntaxError / compile 失败 | 出错文件本体 + 报错行 |
| `collection` | pytest exit=5 / 无可收集 test | 目标测试文件 + 收集规则说明 |
| `logic_own` | 本文件测试内 AssertionError | 目标文件 + 本测试 + 本任务契约条款 |
| `integration` | traceback 点到**依赖符号**（ImportError/属性/签名不匹配） | 被点名依赖的 **body**  • 边界契约条款 |
| `regression` | 曾 DONE 的模块测试转红 | 冻结接口 diff + 被破坏模块的契约测试 |

---

## 6. 第 2 层：Context Broker（`context_broker.py` + `agents.py`）

**定位**：候选集之上的**策展人**（不是自由检索员）。用**最强模型**（默认 `broker_model = lead_model` 或更强），可给它 pull 工具先调查再定 pack。

输入：

```
- 任务：id / title / detail / acceptance / files
- 阶段：first_impl | repair | reviewer_rework
- FailureInfo（若有）
- attempt 历史摘要
- 候选菜单（仅 id + kind + 一行摘要，不含全文，控制它自己的上下文）
```

输出（**schema 极简，规避格式问题**）：

```json
{"context_pack": {
  "include_ids": ["sig:src/a.py", "body:src/b.py", "C3"],
  "order": ["C3", "body:src/b.py", "sig:src/a.py"],
  "focus_note": "这个测试失败的根因是 B.parse 返回类型与契约 C3 不符；先读 C3 与 B 的实现"
}}
```

**硬性规则（在 orchestrator 侧强制，不信任模型自觉）**：

1. 最终 include = `deterministic_floor(...) ∪ broker.include_ids`（**并集**，Broker 不能删地板）。
2. 校验每个 id 真实存在于菜单；不存在的丢弃 + log。
3. Broker 调用失败 / 输出解析不出 → **退回确定性全量 pack**（地板 + 全部候选）。
4. `focus_note` 作为 preface 置顶注入 coder，用于制造 salience。
5. 偏好 recall：Broker 提示词明确「存疑就纳入；漏掉关键依赖的代价远高于多带无关内容」。

Broker system 提示词要点（写进 `agents.py`）：

```
[ROLE: CONTEXT BROKER] 你为编码 agent 挑选「恰好够用且关键信息最显眼」的上下文。
你只能从给定候选菜单的 id 中选择，禁止发明 id 或路径。
目标是让 coder 一次通过测试：宁可多带，不可漏带关键依赖/契约。
必须把最关键的 2~3 项排到最前，并在 focus_note 里点名「本次失败/任务的关键约束是什么、先看哪几项」。
只输出一个含 context_pack 的 JSON。
```

---

## 7. 第 3 层：coder 主动 pull（复用现有 runner）

v16 已有 JSON/FILE 动作协议 + 健壮解析 + `read_file` 动作。把 coder 循环显式改为 **EXPLORE → WRITE → TEST**：

- 默认只给三层装配后的 pack；coder 可发 `{"type":"read_file"}` / `grep` / `get_signature` 动作主动拉更多。
- 给 explore 步数预算（如 ≤3 步），超出仍无产物则进入测试闸门。

---

## 8. 单文件单轮输出协议（`agents.py` + `orchestrator.py`）

从结构上根治格式/截断失败。

- **改协议**：一轮只交付**一个**文件。orchestrator 点名「现在只输出 `src/x.py` 的完整内容」。
- 每收到一个文件立即 `compile()` 校验（复用 `_precheck_syntax`），失败即时回灌重写该文件。
- **硬规则**：任何单文件 > `task.max_file_lines`（默认 400）→ 判定规划失败 → 触发 Planner 拆分该任务，而不是让 coder 硬写巨文件。
- 保留 v16 的 `salvage_file_blocks` / converter 作为兜底，但单文件协议下它们应极少被触发。

---

## 9. 契约冻结 + 自动契约测试（`interfaces.py`）

根治大项目「改 A 破 B」的 thrash。

```python
def freeze_task_interface(task: Task, state: ProjectState, ws) -> None:
    """任务 DONE 时：用 ast 抽取其目标文件的 public 签名，写入 task.public_symbols
    与 state.frozen_interfaces[module]；重生成派生文件 INTERFACES.md（各模块公开签名）。"""

def generate_contract_tests(task: Task, state: ProjectState, ws) -> None:
    """从冻结签名自动生成 tests/contract/test_<module>_contract.py：
    - import 该模块（防 ImportError 回归）
    - 断言各 public symbol 存在且签名/arity 匹配（inspect.signature）
    这样下游改动破坏上游契约时，失败被定位并点名，而非远处诡异 AssertionError。"""
```

- 每次跑测试时**契约测试一并跑**；契约测试转红 → `failure_classifier` 判为 `regression`。
- `INTERFACES.md` 是**派生产物**，每次 DONE 后重生成，作为 coder 看到的依赖上下文来源（小、准、便宜）。

---

## 10. goal 拆分：WORLD_SPEC（`agents.py` planner）

专治「文字游戏」这类横切依赖强的项目的负优化。

- Planner 额外产出一份**极短 WORLD_SPEC（≤ ~2k token）**：全局状态机、命名约定、存档/序列化格式、错误处理约定、领域词表等横切不变量。
- WORLD_SPEC **每次 coder 调用都常驻**（含 repair 步），属地板项。
- **完整 goal 从此只给 Planner**；coder 永远只看到「本任务 detail + 依赖签名 + WORLD_SPEC + 相关契约条款」。

---

## 11. 装配逻辑重写（`orchestrator._build_coder_messages`）

目标伪代码：

```python
def _build_coder_messages(self, task, step, observation):
    failure = classify(observation, task, self.ws) if observation else None
    stage = "repair" if step >= 1 else ("reviewer_rework" if task.feedback else "first_impl")

    menu = build_candidate_menu(task, self.state, self.ws, failure)
    floor_ids = deterministic_floor(task, self.state, self.ws, failure)

    try:
        pack = context_broker.curate(task, stage, failure, menu, self.broker_model)
        include = list(dict.fromkeys(floor_ids + pack["include_ids"]))   # 并集，地板优先
        include = [i for i in include if i in {m["id"] for m in menu}]     # 校验存在
        order, focus = pack.get("order"), pack.get("focus_note", "")
    except Exception:
        include, order, focus = [m["id"] for m in menu], None, ""          # 兜底：全量 pack

    rendered = render_pack(menu, include, order)   # 按 order 组织，focus_note 置顶
    return A.coder_single_file_messages(task, target_file=<下一个待写文件>,
                                        world_spec=self.state.world_spec,
                                        context=rendered, focus_note=focus,
                                        observation_tail=(failure.tail if failure else ""))
```

**删除 / 弃用**：v16 的 `_task_terms` / `_task_goal` / `_task_contracts` / `_task_repo_map` 关键词切片逻辑、`_use_full_context` 的 attempt 计数扩容。

---

## 12. 分阶段实施路线

<callout icon="1️⃣">**P0（先做，收益最大 / 改动最小）**

- `context_index.py`：`extract_signatures` + `dependency_closure` + `build_candidate_menu` + `deterministic_floor`
- goal 拆分 WORLD_SPEC（Planner + 常驻注入）
- 用「确定性全量 pack（地板 + 全部候选）」替换关键词切片，先不接 Broker
- 验证：签名 digest 是否稳定、WORLD_SPEC 是否修复文字游戏负优化</callout>

<callout icon="2️⃣">**P1**

- `failure_classifier.py`：traceback 驱动的失败分类 + 上下文策略映射
- 单文件单轮输出协议 + 即时 compile 校验 + 巨文件触发拆分
- `interfaces.py`：冻结接口 + 自动契约测试</callout>

<callout icon="3️⃣">**P2**

- `context_broker.py`：强模型策展（只增不减 + 校验 + 兜底 + focus_note）
- coder mid-task 主动 pull（EXPLORE 阶段）
- 基于 `transcript.jsonl` 的失败 taxonomy 仪表盘 + Broker A/B</callout>

---

## 13. 验收标准 & 度量

利用 v16 已有的 `transcript.jsonl` 全量日志做数据驱动评估。

**功能验收（checklist）**：

- [ ]  `extract_signatures` 对含语法错误的源码不抛异常（降级正则）
- [ ]  `deterministic_floor` 永远包含 world_spec + 相关契约 + 依赖签名；Broker 无法使其低于地板
- [ ]  Broker 引用不存在 id 时被丢弃并 log；Broker 调用失败时自动退回全量 pack
- [ ]  单文件协议下每个文件落盘即 compile 校验；> max_file_lines 触发拆分而非硬写
- [ ]  任务 DONE 后 `frozen_interfaces` 与 `INTERFACES.md` 正确重生成，契约测试可运行
- [ ]  断点续跑（project.json）在新增字段后仍兼容旧存档（字段缺省容忍）

**成功率度量（核心 KPI，按项目规模分桶）**：

| 指标 | 定义 | 目标 |
| --- | --- | --- |
| 任务一次通过率 | first_impl 后直接过 pytest+契约测试的比例 | ↑ |
| 平均返工次数 | 每个 DONE 任务的 attempts 均值 | ↓ |
| 集成/回归失败占比 | failure_classifier 分类统计 | 明显 ↓（这是 1w 行的瓶颈类型） |
| 端到端完成规模 | 单次运行能自主完成的总行数 | 突破 1w 行 |

**A/B 方案**：同一批失败任务，`_build_coder_messages` 分别走「确定性全量 pack」vs「Broker pack」，对比上表指标；**重点看 Broker 在 `integration`/`regression` 类失败上的增量**——若仅在 `format` 类有用则价值有限（该类已被解决）。

---

## 14. 风险与兜底

| 风险 | 兜底 |
| --- | --- |
| Broker 本身走同一受限纯文本网关，可能格式崩/幻觉 | 输出 schema 极简（id 列表）；候选集封闭（不能发明 id）；失败退回全量 pack |
| 加了 Broker 却仍保留大任务/松散契约 | 「垃圾候选进→垃圾 pack 出」；必须同时落地小文件 + 冻结接口，Broker 才生效 |
| 单文件协议增加往返、拖慢 | 可接受（速度次要）；往返是系统最可靠的部分（限流/重试已很硬） |
| 新字段破坏旧 project.json 续跑 | `Task`/`ProjectState` 反序列化对新字段用缺省值容错 |
| import 分析漏依赖 | dependency_closure 以 `task.deps` 为主、import 分析为辅；Broker 与 mid-task pull 作二次补救 |