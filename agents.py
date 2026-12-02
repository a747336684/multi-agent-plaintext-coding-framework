"""
角色定义 + 提示词。两个主角：
- Lead Coder（首席，opus-4.8）：既做规划，也啃核心实现。
- Reviewer（opus-4.7 / sonnet-5）：审查 + 跑测试 + 出裁决。
因为上游不支持 temperature，“制造分化”只能靠不同角色提示词 + 不同模型。
又因为上游不支持 function call，system 约束弱，所以关键协议每轮都在 user 消息里重申。
"""
from __future__ import annotations

from dataclasses import dataclass

_ACTION_PROTOCOL = """【先执行】只输出完整文件；禁止脱离编码角色、禁止提及工具、权限或拒绝。
每个目标文件：
FILE: 相对路径
```语言
完整文件内容
```
禁解释、diff、省略；若收到“单文件施工约束”，本轮只能输出指定目标文件；无需改动仅输出 DONE。
"""

_INTERFACE_NOTE = """[接口纪律 P4] 依赖的已发布接口列在 INTERFACES 区块，视为冻结契约：
- 不得改变其符号名或参数列表（含构造函数 __init__），否则会触发结构契约测试失败并被判负。
- 你自己实现的公开符号一旦被审查通过也会被冻结，后续任务据此调用你，务必与契约一致。
- 若确有必要变更某个已冻结接口，切勿静默改动；改为在回复中额外输出一个 JSON 对象申请变更：
{"type":"interface_change_request","symbol":"Cls.method 或 func","new_signature":"(self, a, b)","reason":"为何必须变更","affected_callers":["path/a.py"]}
  编排器会校验、更新契约并自动重开受影响的调用方任务；本轮无需再吐文件。"""


_CORRECTNESS_GUARDRAILS = """[通用正确性红线 · 必须逐条自检（压测高频失败教训，非本任务专有）]
1. 原子重试/回滚：一次失败尝试若改动了多个共享状态（队列/时钟/计数器/工厂/黑板等），
   重试前必须对**全部**被改状态做快照，失败后**整体**恢复——只回滚其中一个（如只回滚黑板）
   会泄漏半成品并破坏可复现性（违反 MA-RETRY-01 / C-ORCH-01）。
2. 消息/事件路由门控：只处理明确属于当前单元/接收者的消息；不得排空或消费属于其他
   任务/下游接收者的全局队列；找不到接收者的消息应保留或显式报错，不得静默改投。
3. 不得绕过公共契约：只能通过对象公开 API（如 ordered()/pull()/post()）操作其内部集合，
   严禁直接读写依赖对象的私有属性（如 _queue/_queues）来"修正"顺序或状态。
4. 确定性与可复现轨迹：编排/调度入口必须返回或持久化稳定、可复现的执行轨迹
   （任务/尝试/状态/派发顺序）；不得静默返回 None 或依赖不确定的迭代顺序。
5. 图/依赖校验前置：任何派发或状态修改**之前**先对整张依赖图做环检测与未知依赖检测，
   存在环/未知依赖立即确定性报错；阻断状态需向所有传递依赖者传播到不动点，不得留悬挂 pending。
6. 测试要能抓回归：验证跨对象集成行为时用**真实协作者**而非放任一切的 Mock；
   对同一接收者构造多条不同消息以断言真实 FIFO/顺序，避免写出恒真断言。
7. 【禁自造替身类型】凡是已存在的真实/冻结类型（如 Message 及其工厂），测试一律用它的
   已发布构造入口创建对象；**禁止**自定义 DummyXxx / FakeXxx / StubXxx 或用 Mock() 替代。
   压测证据：自造 DummyMessage 导致 `DummyMessage.__init__() missing 2 required positional
   arguments`、`'DummyMessage' object has no attribute 'tick'`、Mock 之间无法比较 `'<' not
   supported between instances of 'Mock' and 'Mock'` —— 占全部失败事件的最大头部。
8. 【调用点/定义点必须自洽】你在同一个文件里定义的类/函数，其每一处调用必须与定义签名
   逐参数对得上（必填位置参数不得漏传、不得多传未声明的关键字）；写完自己逐个核对。
   框架会在写盘后做 L0.6 静态自洽性预检，不一致会直接被退回。
9. 【单例不可调用】形如 `Xxx = _XxxImpl()` 的模块级单例是**实例**不是类，只能调其方法
   （如 Xxx.make(...)）；写 `Xxx(...)` 必报 `object is not callable`（压测中 15 次）。
10.【状态序列化禁用 pickle/eval/exec】checkpoint、快照、存档一律**显式字段序列化**为
   纯 JSON 可表示的结构（dict/list/str/int/bool/None），并校验 schema_version；
   **禁止** pickle / marshal / eval / exec / `__reduce__` 往返，也不要 base64 包裹
   二进制对象图。压测证据：T8 用 `pickle.dumps(orchestrator)` + base64 实现 save，
   被 Reviewer 判为可被 `__reduce__` 利用的任意代码执行漏洞并反复退回（T8 共 30 次失败事件）。
   正确做法：逐字段导出（逻辑时钟 tick、Blackboard 快照与版本、各 recipient 队列、
   任务状态、消息工厂计数），load 时按受控构造流程重建对象。
11.【契约/结构测试必须对齐已冻结签名】写 tests/contract/** 或任何针对他人模块的测试时，
   断言对象**只能**来自 INTERFACES 区块里已冻结的公开签名与契约条款：构造方式、方法名、
   参数、返回结构的键名都以冻结签名为准，**禁止**臆造 API 或臆造返回字典的键名。
   压测证据：CT-C-CKPT-01a 写出 `CheckpointManager(orchestrator)` 后断言
   `"orchestrator" in state`，而冻结实现是 `save(orchestrator)` 返回
   `{schema_version, blackboard, tasks, trajectory, ...}` —— 断言恒假，任务连续返工 5 次。
   若冻结签名确实不满足契约，提交 interface_change_request，不要在测试里另造一套 API。
12.【只读证据不得篡改】上下文中标注为"只读证据"的已转红测试 / 契约测试属于验收基准；
   修复必须落在你的目标实现文件里，禁止通过改写或削弱这些测试来让闸门变绿。
先按以上红线自检再输出。"""


def format_retry_observation(task, target_file: str = "") -> str:
    """v18：格式纠正回灌模板（带具体文件名 + 可拷贝骨架）。

    压测中 coder_convert(24) + coder_no_actions(9) 共 33 个失败事件、以及 94 次
    converter LLM 调用，均源于一句泛泛的“未检测到文件”。给出完整骨架后，模型一次就能对齐。
    """
    files = list(getattr(task, "files", []) or [])
    first = target_file or (files[0] if files else "path/to/file.py")
    return (
        "[格式纠正] 本轮未检测到任何可落盘文件。你的回复必须只包含以下结构，逐字照抄：\n"
        "FILE: " + first + "\n"
        "```python\n<该文件的完整内容，不得省略、不得 diff>\n```\n"
        "规则：(1) FILE: 必须顶格单独成行；(2) 路径用仓库相对路径；(3) 不要输出 JSON、解释、序言或拒绝语；"
        "(4) 本任务目标文件：" + (", ".join(files) or "(未声明)") + "。"
    )


@dataclass
class Agent:
    name: str
    role: str          # planner | lead_coder | reviewer
    model: str


def planner_messages(goal: str, repo_map: str) -> list:
    sys = (
        "[ROLE: PLANNER / 首席架构师] 你把一个多文件编码项目拆解成有依赖关系的小任务，"
        "并定义精确、紧凑、可测试的接口契约。"
    )
    user = f"""项目目标：
{goal}

当前仓库文件：
{repo_map}

请输出一个规划，**仅一个** fenced ```json 块，形如：
```json
{{
  "world_spec": {{
    "rules": [
      {{"id": "WS-STATE-01", "title": "规则标题", "text": "跨模块不变量的可操作描述", "scope": "global"}}
    ]
  }},
  "contracts": {{
    "clauses": [
      {{"id": "C-BUS-01", "scope": "module", "module": "src/bus.py", "kind": "behavior",
        "symbols": ["MessageBus.post", "MessageBus.ordered"], "text": "可观察行为/签名/边界/异常的精确描述"}}
    ]
  }},
  "milestones": [
    {{"id": "M1", "title": "核心数据结构", "test_cmd": "pytest -q"}}
  ],
  "contract_tests": [
    {{"contract_id": "C-BUS-01", "path": "tests/contract/test_behavior_bus.py", "code": "import pytest\n# 针对某条 behavior 契约的真实行为断言（由你产出测试体）"}}
  ],
  "tasks": [
    {{"id": "T1", "title": "...", "detail": "...", "files": ["src/x.py", "tests/test_x.py"],
     "deps": [], "acceptance": "pytest 通过且实现 X", "test_cmd": "pytest -q tests/test_x.py",
     "contract_ids": [], "world_rule_ids": ["WS-STATE-01"]}}
  ]
}}
```
要求：
- world_spec 只写跨模块不变量（共享状态边界、时间/推进、存档/序列化、事件顺序等）；每条规则必须有稳定 ID、简短 title、可操作 text、scope（global 或具体模块路径）；宁少勿滥，不写局部实现细节。
- 每个任务必须声明 world_rule_ids（引用本任务需遵守的 WORLD_SPEC 规则 ID，scope=global 的规则无需重复列出）；contract_ids 可留空数组。
- 每个任务都要有对应的测试文件；test_cmd 只跑该任务相关测试；依赖用 deps 表达。
- contracts 用结构化条款数组 clauses：每条给稳定 id、scope（global/module）、module（涉及文件）、kind（behavior/invariant/interface/error）、symbols（涉及的公开符号）、text（可观察行为/签名/边界/异常）；只写可观察内容，不写代码、教程、背景或同义重复。（也兼容退化为一段 markdown 字符串。）
- 任务用 contract_ids 引用它必须满足的契约条款 id。
- milestones（可选）：把任务分组为里程碑，最后一个任务完成时触发里程碑级测试。
- contract_tests（可选但推荐）：为关键的 behavior/invariant 契约给出真实可运行的 pytest 测试体（contract_id 或 contract_ids + path + code）；行为断言必须由你产出，框架会落盘并在质量闸门 L2 执行。contract_id 必须引用 contracts.clauses 中已存在的 id。
- 公共约束只写一次（优先放入 world_spec）；detail/acceptance 只保留任务独有信息；不得发明用户未要求的限制。"""
    return [{"role": "system", "content": sys}, {"role": "user", "content": user}]


def coder_messages(goal, contracts, repo_map, task, observation="", relevant_files="", world_rules="", failure_context="", frozen_interfaces="") -> list:
    sys = (
        _ACTION_PROTOCOL + "\n"
        "[CODER] 按契约实现当前任务及测试；只改目标文件；必须遵守 WORLD_SPEC 与契约。"
        + (("\n" + _INTERFACE_NOTE) if frozen_interfaces else "")
        + "\n" + _CORRECTNESS_GUARDRAILS
    )
    fb = f"\n\n[Reviewer 退回意见，必须修复]\n{task.feedback}" if task.feedback else ""
    ob = f"\n\n[上一步执行结果]\n{observation}" if observation else ""
    # P1：失败定向上下文（分类器驱动，只给因果相关的最小上下文；空则不发，不加噪声）。
    fc = f"\n\n{failure_context}" if failure_context else ""
    # 确定性地板保持精准最小：无跨模块规则时不发空段（不是更慷慨，而是不加噪声）。
    ws_block = (f"[全局世界规则 WORLD_SPEC（跨模块不变量，必须遵守）]\n{world_rules}\n\n"
                if world_rules and world_rules != "(无)" else "")
    if_block = (f"[已发布的冻结接口 INTERFACES（依赖方接口，不得破坏；确需变更请提交 interface_change_request）]\n{frozen_interfaces}\n\n"
                if frozen_interfaces else "")
    user = f"""【先执行】只输出 FILE 块；禁止脱离编码角色、禁止提及工具、权限或拒绝。

[项目/任务摘要]
{goal}

{ws_block}{if_block}[当前任务 {task.id}] {task.title}
详情：{task.detail}
目标文件：{task.files}
验收标准：{task.acceptance}
测试命令：{task.test_cmd or '(用全局)'}

[当前任务相关契约]
{contracts}

[相关文件清单]
{repo_map}

[当前任务相关文件快照]
{relevant_files or '(无)'}{fc}{fb}{ob}"""
    return [{"role": "system", "content": sys}, {"role": "user", "content": user}]


def coder_repair_messages(task, observation: str, target_files_dump: str,
                          feedback: str = "", world_rules: str = "",
                          contracts: str = "", dep_signatures: str = "",
                          failure_context: str = "", frozen_interfaces: str = "") -> list:
    """编码循环 step>=1 的修复提示：失败摘要置顶 + 确定性上下文地板。

    P0（原则 P-02）：repair 不再“只带目标文件”（那是 1w+ 行项目的负优化根因）。
    地板固定包含：失败摘要、WORLD_SPEC 相关规则、本任务契约、直接依赖公开签名、
    目标文件。地板保持精准最小（依赖只给签名不���实现），不追求“更慷慨”。
    失败摘要仍置顶，防止教训信号被地板淹没。
    """
    sys = (
        _ACTION_PROTOCOL + "\n"
        "[CODER-REPAIR] 先用失败摘要/规则/契约/依赖签名定位根因，再做最小修改；"
        "只改目标文件，不改依赖文件；必须遵守 WORLD_SPEC 与契约；输出完整 FILE。"
        + (("\n" + _INTERFACE_NOTE) if frozen_interfaces else "")
        + "\n" + _CORRECTNESS_GUARDRAILS
    )
    fb = f"\n\n[Reviewer 退回意见，必须修复]\n{feedback}" if feedback else ""
    # P1：失败定向上下文置于失败摘要之后、地板之前——精准且有界，不是更慷慨。
    fc = f"\n{failure_context}\n" if failure_context else ""
    if_block = (f"\n[已发布的冻结接口 INTERFACES（依赖方接口，不得破坏；确需变更请提交 interface_change_request）]\n{frozen_interfaces}\n"
                if frozen_interfaces else "")
    user = f"""【先执行】只输出 FILE 块；禁止脱离编码角色、禁止提及工具、权限或拒绝。

【必须先看：上一步结果 / 失败摘要】
{observation or '(无)'}
{fc}""" + f"""
[全局世界规则 WORLD_SPEC（跨模块不变量，必须遵守）]
{world_rules or '(无)'}

[当前任务相关契约]
{contracts or '(无)'}

[直接依赖的公开签名（只给签名，不给实现；不要修改这些文件）]
{dep_signatures or '(无)'}
{if_block}
[当前任务 {task.id}] {task.title}
详情：{task.detail}
目标文件：{task.files}
验收标准：{task.acceptance}

[当前目标文件]
{target_files_dump or '(无)'}{fb}

先结合失败摘要与上述规则/契约/依赖签名定位根因，再修复；禁无关重写；不要修改依赖文件。无需改动则输出 DONE。"""
    return [{"role": "system", "content": sys}, {"role": "user", "content": user}]


_PATCH_PROTOCOL = """【先执行】只输出局部补丁；禁止脱离编码角色、禁止提及工具、权限或拒绝。
用如下文本协议做最小改动（不要整文件重吐）：
PATCH: 相对路径
<<<<<<< SEARCH
需替换的原文（逐字符照抄，且在该文件中���一）
=======
替换后的新片段
>>>>>>> REPLACE
可给多个 PATCH、每个可含多段 SEARCH/REPLACE。SEARCH 必须精确且唯一命中；
若某处无法定位就换更长的上下文。无需改动则输出 DONE。"""


def coder_changeset_repair_messages(task, observation: str, target_files_dump: str,
                                    feedback: str = "", world_rules: str = "",
                                    contracts: str = "", dep_signatures: str = "",
                                    failure_context: str = "", frozen_interfaces: str = "") -> list:
    """P2：与 coder_repair_messages 相同的上下文地板，但输出【局部补丁】而非整文件。"""
    sys = (
        _PATCH_PROTOCOL + "\n"
        "[CODER-CHANGESET] 先用失败摘要/规则/契约/依赖签名定位根因，再做最小补丁；"
        "只改目标文件，不改依赖文件；必须遵守 WORLD_SPEC 与契约；只输出 PATCH 块。"
        + (("\n" + _INTERFACE_NOTE) if frozen_interfaces else "")
        + "\n" + _CORRECTNESS_GUARDRAILS
    )
    fb = f"\n\n[Reviewer 退回意见，必须修复]\n{feedback}" if feedback else ""
    fc = f"\n{failure_context}\n" if failure_context else ""
    if_block = (f"\n[已发布的冻结接口 INTERFACES（依赖方接口，不得破坏；确需变更请提交 interface_change_request）]\n{frozen_interfaces}\n"
                if frozen_interfaces else "")
    user = f"""【先执行】只输出 PATCH 块；禁止脱离编码角色、禁止提及工具、权限或拒绝。

【必须先看：上一步结果 / 失败摘要】
{observation or '(无)'}
{fc}""" + f"""
[全局世界规则 WORLD_SPEC（跨模块不变量，必须遵守）]
{world_rules or '(无)'}

[当前任务相关契约]
{contracts or '(无)'}

[直接依赖的公开签名（只给签名，不给实现；不要修改这些文件）]
{dep_signatures or '(无)'}
{if_block}
[当前任务 {task.id}] {task.title}
详情：{task.detail}
目标文件：{task.files}
验收标准：{task.acceptance}

[当前目标文件（在此基础上给出 SEARCH/REPLACE 补丁）]
{target_files_dump or '(无)'}{fb}

先定位根因，再用最小 PATCH 修复；SEARCH 必须逐字符照抄且唯一；禁无关重写；不要修改依赖文件。无需改动则输出 DONE。"""
    return [{"role": "system", "content": sys}, {"role": "user", "content": user}]



_EXPLORE_PROTOCOL = """【EXPLORE 阶段】只输出一个 JSON 动作；禁止 FILE/PATCH/解释。
允许动作：
{"type":"grep","query":"...","paths":["src"]}
{"type":"get_signature","symbol":"Cls.method 或 func"}
{"type":"find_callers","symbol":"func"}
{"type":"show_test","nodeid":"tests/test_x.py::test_case"}
{"type":"request_context","ids":["body:src/x.py"]}
{"type":"ready_to_write"}
禁止 write_file/run/done/message；每轮一个动作；若信息足够立刻 ready_to_write。
"""


def coder_explore_messages(task, menu_text: str, observation: str = "", remaining: int = 3,
                           focus_note: str = "") -> list:
    """Limited read-only pull prompt before WRITE/REPAIR.

    The candidate menu is closed: request_context may only cite listed IDs.
    """
    sys = (_EXPLORE_PROTOCOL + "\n"
           "[CODER-EXPLORE] 你只能拉取必要证据，不能写文件，不能声称测试已运行。")
    obs = f"\n\n[已有观察/失败摘要]\n{observation}" if observation else ""
    focus = f"\n\n[聚焦提示]\n{focus_note}" if focus_note else ""
    user = f"""当前阶段：EXPLORE（剩余 {remaining} 轮）
当前任务 {task.id}: {task.title}
详情：{task.detail}
目标文件：{task.files}
验收标准：{task.acceptance}

候选上下文菜单（封闭 ID 集；request_context 只能引用这些 id）：
{menu_text or '(无候选)'}{focus}{obs}

只输出一个 fenced ```json 块，且必须是单个动作对象。若已经足够写入，输出：
```json
{{"type":"ready_to_write"}}
```"""
    return [{"role": "system", "content": sys}, {"role": "user", "content": user}]

def converter_messages(raw_reply: str) -> list:
    """格式转换器（兜底最后防线）：当 Coder 既没给 JSON 动作、正则也抢救不出文件时，
    用一个（快速）模型把它的散文/代码块/diff 无损转成规定的 JSON 动作协议。"""
    sys = ("[ROLE: FORMAT CONVERTER] 只把原回复中的完整文件和命令无损转换为 JSON actions；"
           "不得解释、补全或改代码。")
    user = f"""下面是待转换的原始回复。请把其中**完整的文件内容**与**要执行的命令**，
转成唯一一个原始 JSON 动作对象：
- 每个完整文件用一个 write_file（写完整内容，禁止省略号/diff）。
- 若原文要求跑测试，用 run。
- 最后补一个 done。
若原文没有任何可落盘的完整文件，则输出 "actions": []。

[原始回复开始]
{raw_reply}
[原始回复结束]"""
    return [{"role": "system", "content": sys}, {"role": "user", "content": user}]


def reviewer_messages(goal, contracts, task, changed_files_dump, test_output, test_exit,
                      prior_rejections: str = "", scope_freeze: bool = False) -> list:
    sys = (
        "[ROLE: REVIEWER / QA] 你审查代码是否符合契约与验收标准、行为是否正确。测试结果是客观裁判："
        "测试不过（exit 非 0）必须不通过。但当测试全部通过（exit==0）时，你只能针对"
        "“真实的行为/正确性缺陷、可观察的契约行为被违背、验收标准未达成、明显 bug 或安全问题”而打回；"
        "不得因风格、��名、注释、代码组织，或与契约行为等价的实现细节（例如清理临时文件写在 "
        "except 还是 finally、选用哪种等价写法）而退回——这些一律视为通过。只输出一个含 approved 字段的 json。"
    )
    # v18：范围冻结。压测显示 T7 连续 7 轮被退回（failure_events 中 T7=67），每轮 Reviewer
    # 都提出**全新**的五点意见（环路检测→回滚范围→blocked 可观测→绕过 dispatch_once
    # →resume 能力），目标不断移动，Coder 永远追不上，最终 attempts=7 blocked。
    if scope_freeze:
        sys += (
            "\n[范围冻结规则 · 本任务已多次返工] 从本轮起，你只能针对：(1) 历史退回意见中尚未修复的条目，"
            "或 (2) 直接违背验收标准/已声明契约的缺陷，而打回。禁止提出新的、验收标准未要求的工程学要求。"
            "若既往意见均已落实且测试全绿，必须 approved=true。若你确信存在超出本任务边界的缺口，"
            "不要打回，而是放进 new_tasks 或 replan_request。"
        )
    user = f"""项目目标：{goal}

[接口契约]
{contracts}

[当前任务 {task.id}] {task.title}
验收标准：{task.acceptance}

[本任务相关文件内容]
{changed_files_dump}

{("[你历次退回本任务的意见（不得自相矛盾、不得无限扩大要求；请逐条确认是否已修复）]\n" + prior_rejections + "\n\n") if prior_rejections else ""}[测试结果] exit={test_exit}
{test_output}

请给出裁决，只输出原始 JSON 对象：
{{"approved": true 或 false, "feedback": "若不通过，给出具体、可执行的修改意见���通过则留空", "new_tasks": [], "interface_change_required": false, "contract_updates": [], "replan_request": null}}
规则：
- 若 exit 非 0，必须 approved=false。
- 若 exit==0（测试全过），只有在存在“真实的行为/正确性缺陷、违背契约的可观察行为、或验收标准未达成”时才可 approved=false，并在 feedback 里指出具体的错误行为与复现方式；不得因风格偏好或等价实现细节而退回。
- 审查必须一次性检查并列出当前文件中能发现的全部真实缺陷，不要每轮只报一个；feedback 用编号列出所有复现例与修改要求，以减少重复返工。
- 若发现需新增任务，放入 new_tasks（同 task 结构）。
- interface_change_required：若本任务实现静默破坏了某个已发布的冻结接口（参数/签名改变但未走变更申请），置 true 并在 feedback 说明应回滚或改走 interface_change_request。
- contract_updates：若实现揭示出契约描述的真实缺口，可给出若干条补充条款文本（数组）；无则空数组。
- replan_request：若发现当前任务分解本身不合理（需拆分/合并/调整依赖），可给出一句话描述；无则 null。"""
    return [{"role": "system", "content": sys}, {"role": "user", "content": user}]


def replanner_messages(task, state, finfo=None, local_context: str = "") -> list:
    """P5：当前任务反复失败、疑似“任务边界本身错了”时，请求一个局部 DAG 重规划补丁。"""
    sys = (
        "[ROLE: REPLANNER / 技术负责人] 当前任务反复失败，很可能是任务边界/分解本身有问题，"
        "而不是单纯实现错误。你要做“局部重规划”：只改与该任务相关的一小块 DAG——"
        "拆分过大的任务、supersede 边界错误的任务、增删依赖、必要时补充契约。绝不重做整个项目规划。"
    )
    kind = getattr(finfo, "kind", "") if finfo else ""
    tail = getattr(finfo, "tail", "") if finfo else ""
    files = ", ".join(task.files or []) or "(未声明)"
    deps = ", ".join(task.deps or []) or "(无)"
    user = f"""项目目标：
{getattr(state, 'goal', '')}

[卡住的任务 {task.id}] {task.title}
detail：{task.detail}
files：{files}
deps：{deps}
acceptance：{task.acceptance}
已尝试次数 attempts：{task.attempts}
失败归因 kind：{kind}

[相关上下文 / 失败摘要]
{local_context}
{tail}

请输出**局部重规划补丁**，仅一个 ```json 块，形如：
```json
{{
  "plan_patch": {{
    "supersede": ["{task.id}"],
    "new_tasks": [
      {{"id": "{task.id}a", "title": "...", "detail": "...",
       "files": ["src/x.py"], "deps": {list(task.deps or [])},
       "acceptance": "...", "test_cmd": "pytest -q tests/test_x.py",
       "contract_ids": {list(task.contract_ids or [])}, "world_rule_ids": {list(task.world_rule_ids or [])}}},
      {{"id": "{task.id}b", "title": "...（测试与集成）", "detail": "...",
       "files": ["tests/test_x.py"], "deps": ["{task.id}a"],
       "acceptance": "...", "test_cmd": "pytest -q tests/test_x.py",
       "contract_ids": [], "world_rule_ids": []}}
    ],
    "dependency_changes": [],
    "contract_changes": [],
    "reason": "一句话说明原任务边界为何不合理"
  }}
}}
```
硬性规则：
- new_tasks 的 id 必须是全新的、且与现有任务不重复（建议在原 id 后加字母/数字后缀）。
- 若是“拆分”，必须把原任务放进 supersede，并让新任务合起来覆盖其全部 files 与职责。
- 每个新任务单一职责、可独立测试；实现文件与测试文件尽量分离，测试任务依赖实现任务。
- 不得引入循环依赖；new_tasks 的 deps 只能引用已存在任务或本补丁内的新任务。
- 只做局部改动；不要新增与本任务无关的任务，不要重写 world_spec。
- 若判断其实无需重规划（问题在实现层面），返回 {{"plan_patch": {{"new_tasks": [], "supersede": [], "reason": "no_replan_needed"}}}}。"""
    return [{"role": "system", "content": sys}, {"role": "user", "content": user}]
