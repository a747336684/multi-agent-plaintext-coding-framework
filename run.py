"""
真实 API 入口：接入 OpenAI 兼容纯文本接口（通过 N2A_BASE_URL 配置端点，默认 http://127.0.0.1:8000/v1）。
用法：
  1) 改 API_KEY / ACCOUNT_COUNT（= 你账号池里可用账号数）。
  2) 改 GOAL 为你的项目目标。
  3) python3 run.py；中途中断后再跑会从 project.json 续跑。
本地需装 pytest：pip install pytest。
"""
import os
import sys

# Windows 控制台/管道默认常是 gbk/cp936，打印 ✅/❌ 时会抛
# UnicodeEncodeError。这里不移除 emoji，而是把本进程 stdout/stderr
# 固定为 UTF-8；stress_runner 也会给子进程设置 PYTHONIOENCODING=utf-8。
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

from n2a_client import N2AClient, ClientConfig
from project import ProjectState
from tools import Workspace
from orchestrator import Orchestrator

BASE_URL = os.environ.get("N2A_BASE_URL", "http://127.0.0.1:8000/v1")
API_KEY = os.environ.get("N2A_KEY", "")
ACCOUNT_COUNT = int(os.environ.get("N2A_ACCOUNTS", "4"))
# 并行度：同时并发处理多少个“依赖已就绪”的任务。服务端网关按账号池分摊并发，
# 所以别超过你可用的账号数；纯线性依赖链再大也并行不起来（受依赖图宽度限制）。
# 你实际有 10+ 账号，这里默认 4 比较稳妥；想更激进可设环境变量 N2A_PARALLEL。
PARALLEL = int(os.environ.get("N2A_PARALLEL", "4"))
LEAD_MODEL = os.environ.get("N2A_LEAD_MODEL", "gemini-3.1-pro")
REVIEWER_MODEL = os.environ.get("N2A_REVIEWER_MODEL", "gpt-5.6-sol")
CONVERTER_MODEL = os.environ.get("N2A_CONVERTER_MODEL", "gpt-5.2")
MAX_ATTEMPTS = int(os.environ.get("N2A_MAX_ATTEMPTS", "7"))
# 客户端单次请求总超时（秒）。应严格大于服务端网关 Timeout，留 10-20% 余量：
# 若两者相等，客户端会与服务端网关“比赛”超时，往往客户端先切断 socket，服务端只看到
# “context canceled”（而非 context deadline exceeded），且拿不到网关返回的更具体错误体。
# 例：网关 Timeout=300 → 本值设 330~360。重中量/完整上下文的生成较慢，需留余量。
TIMEOUT_SEC = int(os.environ.get("N2A_TIMEOUT", "300"))
# 上下文与审计开关集中在入口；Orchestrator 不再自行读取环境变量。
# N2A_PROMPT_FULL=1：强制“完整上下文”（把依赖源码整体塑入），仅调试/最终手段。
PROMPT_FULL = os.environ.get("N2A_PROMPT_FULL", "0").lower() in {"1", "true", "yes"}
# [已弃用] P0 删除了 attempts 驱动扩容；修复步改用确定性地板（失败摘要+WORLD_SPEC+契约+依赖签名+目标文件）。
# 保留此变量仅为兼容旧配置，不再影响上下文。
PROMPT_FULL_AFTER_ATTEMPTS = int(os.environ.get("N2A_PROMPT_FULL_AFTER_ATTEMPTS", "1"))
# A/B 对照开关（供 ab_compare.py 使用），三档：
#   classifier = P1 失败定向（默认，当下最新）：在 floor 基础上，根据确定性失败归因
#                （语法/接口/回转/逻辑等）只注入对应的定向上下文（出错行邻域/定义点/调用点/失败测试）；
#   floor      = P0 确定性地板：修复步固定注入 WORLD_SPEC/契约/直接依赖签名；
#   legacy     = 模拟 P0 之前的 repair（修复步只带目标文件，无地板）。
# 只改这一个变量就能做隔离对照；其余配置（模型/并行/题目）保持一致。
REPAIR_MODE = os.environ.get("N2A_REPAIR_MODE", "classifier").lower()
# P2 变更集修复开关（默认开）：修复步（step>=1）用局部补丁 + 快照回滚，
# 替代整文件重吐，直接缓解 T7 类大文件输出超时与回归抖动。
# 设 N2A_CHANGESET=0 可退回 P1（整文件重写）；ab_compare 会按 arm 显式覆盖它。
CHANGESET_REPAIR = os.environ.get("N2A_CHANGESET", "1").lower() in {"1", "true", "yes"}
# P3 quality gates switch (default on): after task tests pass, run impacted/contract/
# regression tests (L0/L1/L2/L3) to catch cross-module breaks mock tests hide.
# Set N2A_QUALITY_GATES=0 to fall back to P2 (single task-test gate); ab_compare overrides per arm.
QUALITY_GATES = os.environ.get("N2A_QUALITY_GATES", "1").lower() in {"1", "true", "yes"}
# P4 interface governance switch (default on): freeze public signatures on approval,
# framework-generate structural contract tests, and handle interface_change_request
# (controlled interface changes + auto-reopen of affected callers). ab_compare overrides per arm.
INTERFACES = os.environ.get("N2A_INTERFACES", "1").lower() in {"1", "true", "yes"}
# P5 dynamic replanning switch (default on): when a task keeps failing on a wrong
# boundary (repeated unknown/real failures, reviewer replan_request, or an oversized
# task about to be blocked), locally re-plan — split/supersede the task, patch the DAG,
# and auto-reopen affected tasks — instead of just blocking. ab_compare overrides per arm.
REPLAN = os.environ.get("N2A_REPLAN", "1").lower() in {"1", "true", "yes"}
# 默认完整保存每次模型输入和输出；设 0 才退回 300 字预览。
TRANSCRIPT_FULL_MESSAGES = os.environ.get("N2A_TRANSCRIPT_FULL_MESSAGES", "1").lower() in {"1", "true", "yes"}
MAX_STEPS_PER_TASK = int(os.environ.get("N2A_MAX_STEPS_PER_TASK", "6"))
MAX_LLM_CALLS = int(os.environ.get("N2A_MAX_LLM_CALLS", "200"))
# 人为派发间隔（秒）：错开各请求抢账号的时机，从源头减少容量碰撞（参考翻译插件“分开发”不报错）。
# 默认 3s；想更激进可调小，容易撞容量可调大。
SPACING = float(os.environ.get("N2A_SPACING", "3"))
# 内存盘总开关：设了 N2A_RAMROOT（Windows 的 RAM 盘盘符如 R:\，或 Linux 的 /dev/shm）后，
# 本项目所有产物（代码树 / project.json / transcript.jsonl / .debug）以及一切临时文件
# 都写到内存盘，硬盘写入量为 0。不设则维持原来的 ./project_ws（写硬盘）。
_RAMROOT = os.environ.get("N2A_RAMROOT", "").strip()
if _RAMROOT:
    try:
        os.makedirs(_RAMROOT, exist_ok=True)
        import tempfile as _tf
        _tf.tempdir = _RAMROOT                 # tempfile.mkdtemp 等默认落内存盘
        os.environ["TMPDIR"] = _RAMROOT        # 子进程（pytest 等）临时文件也进内存盘
        os.environ["TMP"] = _RAMROOT
        os.environ["TEMP"] = _RAMROOT
    except Exception as _e:
        print(f"[ramroot] 警告：{_RAMROOT} 不可用（{_e}），改用硬盘。", flush=True)
        _RAMROOT = ""
_DEFAULT_WS = os.path.join(_RAMROOT, "project_ws") if _RAMROOT else "./project_ws"
# WS 为相对路径（相对你敲命令时所在的目录）；也可用环境变量 N2A_WS 覆盖。
WS = os.environ.get("N2A_WS", _DEFAULT_WS)

# 备选题目（宽 DAG，10 个独立模块 + 1 个集成任务）：偏并发调度/协议漂移，
# 但几乎没有跨模块不变量，无法体现 P0 确定性地板的价值。默认不用，见文件末尾 GOAL。
GOAL_PYTOOLBOX = """实现一个纯 Python 标准库的小型工具包 pytoolbox，目标是压力测试多 agent 并行编码框架。要求包结构清晰、无第三方依赖、pytest 全部通过。

项目包含 10 个彼此独立的功能模块，每个模块必须有独立测试文件。Planner 必须优先拆成 10 个无依赖并行任务，最后再加 1 个集成任务。

模块要求：

1. pytoolbox/money.py
- parse_money(s) -> int：金额字符串转分，支持 "12", "12.3", "12.30", "-0.01"
- 禁止 float
- 非法：空字符串、超过两位小数、多个小数点、非数字、科学计数法、NaN、Infinity
- format_money(cents) -> str：分转两位小数字符串

2. pytoolbox/dates.py
- parse_date(s) -> datetime.date
- 严格 YYYY-MM-DD，不能接受 2023-1-1、2023-07- 4、前后空格
- month_range("YYYY-MM") -> (start_date, end_date)
- 支持闰年
- month_range("9999-12") 必须合法返回 9999-12-01 到 9999-12-31，不能通过构造 10000-01-01 导致溢出

3. pytoolbox/slugs.py
- slugify(text) -> str
- 小写、去首尾、非字母数字转 "-"
- 连续分隔符合并
- 空结果返回 "n-a"

4. pytoolbox/csvlite.py
- rows_to_csv(rows: list[dict]) -> str
- csv_to_rows(text: str) -> list[dict]
- 使用标准库 csv
- 保持字段顺序
- 正确处理逗号、引号、换行

5. pytoolbox/jsonstore.py
- JsonStore(path)
- load() / save(data)
- 文件不存在返回 {}
- 原子写入：临时文件 + os.replace
- JSON 损坏抛 ValueError
- save 只接受 dict

6. pytoolbox/textstats.py
- count_words(text) -> int
- top_words(text, n) -> list[tuple[str,int]]
- 忽略大小写和标点
- 支持 Unicode 字母单词
- 英文单词内部的 apostrophe 可保留，如 o'clock；首尾 apostrophe 不能算作单词内容
- 允许多个内部 apostrophe，例如 rock'n'roll 算一个单词
- 相同次数按字母序排序

7. pytoolbox/validators.py
- is_email(s) -> bool
- is_url(s) -> bool
- validate_required(data, fields) -> list[str]
- 不要求完美 RFC，但需覆盖常见合法/非法输入
- URL host 必须是有效域名、IPv4 或 IPv6；非法端口必须拒绝
- 显式空端口必须拒绝：例如 http://example.com: 和 http://example.com:/path 都是非法
- 方括号 IPv6 后不能带额外 host 字符：例如 http://[::1]evil.com 必须非法

8. pytoolbox/table.py
- render_table(rows: list[dict]) -> str
- 输出 GitHub Markdown 表格
- 自动按最长内容对齐
- 空 rows 返回空字符串
- 表头和数据单元格里的 | 都必须转义为 \\|
- 按转义后的显示文本计算列宽

9. pytoolbox/cache.py
- ttl_cache(seconds) 装饰器
- seconds 必须严格为 int 且不能为 bool
- 相同参数命中缓存
- 缓存键必须区分参数类型，例如 1 和 1.0 不能互相命中
- 超时后重新计算；到期边界不能命中缓存
- 缓存写入时间应以被装饰函数执行完成后的时间为准，避免慢函数刚返回就过期
- 支持 clear_cache()

10. pytoolbox/config.py
- load_env_file(path) -> dict
- 支持 KEY=VALUE
- 忽略空行和 # 开头的注释行
- 支持带引号 value
- VALUE 中允许出现 #，例如 KEY="value#part"
- 非法行抛 ValueError

集成任务：
- pytoolbox/__init__.py 导出所有公开函数/类
- tests/test_integration.py 验证多个模块组合使用
- 所有测试必须通过：pytest -q

约束：
- 只使用 Python 标准库
- 每个模块职责单一
- 每个功能模块必须有对应 tests/test_xxx.py
- 测试必须覆盖正常路径、边界条件、非法输入
- 不允许为了通过测试而硬编码
- 每个并行任务只能修改自己的模块文件和对应测试文件；只有最终集成任务可以修改 __init__.py 和集成测试
- 不要求各模块隐藏内部导入的标准库名称；对外公共 API 以 pytoolbox/__init__.py 导出为准，Reviewer 不应因模块 vars() 里存在 re、csv、ipaddress 等内部导入而打回
"""


# ===== 当下（P0）能力对照题目：确定性 tick 世界引擎 microworld =====
# 相比 pytoolbox 的宽并行 DAG，这题带真正的跨模块不变量、接口契约和依赖链，
# 失败会集中在 interface/integration/contract/regression 类，正好考验 P0 的
# 确定性地板（WORLD_SPEC + 契约 + 依赖签名）在 repair 阶段是否真的有用。
# 同时它是有界的（约 6 模块 + 集成），不需要 P2-P6 的隔离/影响图也能收敛。
GOAL_MICROWORLD = """实现一个纯 Python 标准库的确定性 tick 世界引擎 microworld，用来测试多 agent 协作编码框架在“跨模块不变量 + 接口契约 + 依赖链”下的修复与收敛能力（对应 P0 确定性地板）。要求：包结构清晰、无第三方依赖、完全确定（禁止使用 time、os.urandom、random 模块全局状态等不确定来源；所有随机必须来自种子化 RNG）、pytest 全部通过。

这是一个微型文字游戏内核：世界由实体、事件日志、时间和一个种子化随机数发生器组成；玩家命令经由命令服务修改世界；世界可存档与读档，且读档后必须能与原世界产生完全相同的后续回放。

【必须遵守的跨模块不变量（Planner 请据此产出 world_spec，每条给稳定 ID）】
- WS-STATE-01：领域状态只能经 CommandService 修改；events、save、序列化层不得直接修改 WorldState 字段。
- WS-TIME-01：每个成功执行的命令使 world_time 恰好 +1；查询和非法命令都不推进 tick。
- WS-RNG-01：所有随机来自 WorldState 内的单一种子 RNG；存档必须保存 rng 状态，读档必须恢复，使读档后的随机序列与原世界一致。
- WS-EVENT-01：领域事件按发生顺序追加到事件日志；命令执行必须返回它本次产生的事件列表。
- WS-SAVE-01：存档必须包含 schema_version、world_time、rng_state、entities、events；load(save(state)) 往返后这些内容必须一致。

【模块与依赖（Planner 必须用 deps 表达依赖链，不要全拆成无依赖并行）】

1. microworld/events.py（无依赖）
- DomainEvent：包含 type(str)、payload(dict)、tick(int)
- EventLog：append(event)、__len__、events() 返回按顺序的列表、since(tick) 返回该 tick 之后的事件
- 事件顺序即追加顺序，不得重排

2. microworld/entities.py（无依赖）
- Entity：id(str)、name(str)、hp(int)、pos(int)
- EntityRegistry：add(entity)、get(id)、remove(id)、all() 按 id 升序返回、to_dict()/from_dict(data) 用于序列化
- get 不存在的 id 抛 KeyError

3. microworld/rng.py（无依赖）
- DeterministicRNG(seed:int)：randint(a,b)、choice(seq)
- get_state() 返回可 JSON 序列化的状态；set_state(state) 恢复
- 关键：set_state 之后产生的序列必须与保存时点之后完全一致
- 禁止使用全局 random；内部可用 random.Random 实例

4. microworld/state.py（依赖 events、entities、rng）
- WorldState(seed:int)：字段 world_time(int，初始 0)、rng、registry、event_log
- advance_tick()：world_time += 1
- emit(type, payload)：以当前 world_time 作为 tick 追加一个事件到 event_log
- 只提供状态容器与低层操作，不做命令校验（校验属于 commands 层，遵守 WS-STATE-01）

5. microworld/commands.py（依赖 state）
- MoveCommand(entity_id, delta)、AttackCommand(attacker_id, target_id)
- CommandService.apply(state, command) -> list[DomainEvent]
- 成功执行：world_time 恰好 +1，返回本次产生的事件；Move 改变实体 pos 并 emit "moved"；Attack 用 state.rng 计算伤害、减少目标 hp、emit "attacked"，若目标 hp<=0 追加 emit "defeated"
- 非法命令（实体不存在、attacker==target、delta 非整数等）必须抛异常，且不推进 tick、不写任何事件
- 契约 C-CMD-01：apply 的返回值必须等于本次追加到 event_log 的事件

6. microworld/save.py（依赖 state、commands）
- SaveManager.save(state) -> dict：含 schema_version=1、world_time、rng_state、entities、events
- SaveManager.load(data) -> WorldState：重建 world_time、rng（通过 set_state）、registry、event_log
- 契约 C-SAVE-01：对任意世界，load(save(state)) 往返后 world_time、entities、event_log 完全一致，且两个世界继续执行同一串命令产生的事件序列完全一致（回放确定性，依赖 rng_state 正确恢复）

集成任务（依赖以上全部）：
- microworld/__init__.py 导出公开 API：WorldState、EntityRegistry、Entity、DomainEvent、EventLog、DeterministicRNG、CommandService、MoveCommand、AttackCommand、SaveManager
- tests/test_integration.py：用固定 seed 建立世界与若干实体，执行一串脚本化命令，断言 world_time 与事件顺序符合预期；随后 save 到 dict、load 成新世界，断言两者 world_time/entities/event_log 一致；再对原世界与读档世界执行同一串后续命令，断言两者产生的事件序列逐一相同（验证 WS-RNG-01 / C-SAVE-01）

约束：
- 只使用 Python 标准库；完全确定，禁止任何不确定来源
- 每个模块职责单一；每个功能模块必须有对应 tests/test_xxx.py，覆盖正常路径、边界条件、非法输入
- 不允许为通过测试而硬编码期望值
- 每个并行任务只能修改自己的模块文件和对应测试文件；只有集成任务可以修改 __init__.py 和集成测试
- Planner 必须先定义 world_spec 与 contracts，再拆任务 DAG；用 deps 表达 state -> commands -> save 的依赖链；每个任务声明它需遵守的 world_rule_ids
"""


# multi_agent_framework_v3：更难的对照题（自举/dogfooding）。
# 让被测的多 agent 系统去构建一个“迷你多 agent 编排框架 miniagents”。
# 相比 microworld，跨模块不变量更多、更紧（逻辑时钟 + 消息总线确定性排序 +
# 任务 DAG 拓扑执行 + 黑板版本化 + 重试预算 + 检查点回放确定性），
# 目的是让能力适中的模型（如 gemini 3.5 flash）在 legacy 臂上自然在
# 集成/契约/回归类失败，从而给 P0 地板留出发挥空间（首过率、完成率、返工差异）。
GOAL_MULTIAGENT = """实现一个纯 Python 标准库的确定性“迷你多 agent 编排框架” miniagents，用来压力测试多 agent 协作编码框架在“强跨模块不变量 + 接口契约 + 依赖 DAG + 检查点回放”下的修复与收敛能力（对应 P0 确定性地板）。要求：包结构清晰、无任何第三方依赖、完全确定（禁止使用 time、wallclock、threading、os.urandom、random 模块全局状态等不确定来源；一切随机与调度顺序必须来自种子化 RNG 与单一逻辑时钟）、每个模块配独立测试文件、pytest 全部通过。

[全局世界规则 WORLD_SPEC（跨模块不变量，Planner 必须先产出并让所有任务遵守）]
- MA-CLOCK-01：全局只有一个逻辑时钟 LogicalClock（在 Scheduler 内持有）；每成功派发一条消息，tick 恰好 +1；查询/无派发不推进；严禁用真实时间或线程驱动控制流。
- MA-MSG-01：Message 为不可变对象（frozen），字段含 id、sender、recipient、topic、payload、tick；id 由唯一的 MessageFactory 单调递增产生，禁止在别处自造 id。
- MA-BUS-01：MessageBus 对每个 recipient 保持 FIFO；全局确定性顺序按 (tick, message_id) 排序；相同输入必得相同投递顺序。
- MA-DAG-01：Orchestrator 按任务依赖的拓扑序执行，某任务只有在其全部依赖 done 后才可运行；存在环必须报错，不得死锁或乱序。
- MA-STATE-01：Blackboard 是唯一的共享可变状态；agent 只能通过 Blackboard API 读写；每次写入产生递增 version；提供 snapshot/restore。
- MA-RETRY-01：任务失败按 max_attempts 重试并计数；超限置为 blocked，且不得泄漏半成品状态（失败任务对 Blackboard 的部分写入必须回滚或不可见）。
- MA-CKPT-01：checkpoint 捕获 schema_version、clock、blackboard、各 recipient 队列、任务状态；load 后 resume 必须产出与不中断整跑“逐字节一致”的后续消息轨迹与最终黑板（回放确定性）。

[模块与依赖 DAG（每个模块一个任务，配独立测试文件；无依赖的任务可并行）]
- T1 miniagents/messages.py（无依赖）：Message(frozen dataclass)；MessageFactory.make(sender,recipient,topic,payload)->Message，id 单调递增；tick 由调用方传入或由工厂在 make 时读取。
- T2 miniagents/clock.py（无依赖）：LogicalClock，now()->int、advance()->int（+1 并返回），初始为 0。
- T3 miniagents/blackboard.py（无依赖）：Blackboard.get/set/keys/version(key)、snapshot()->dict、restore(snapshot)；写入递增版本；get 缺失键抛 KeyError。
- T4 miniagents/bus.py（依赖 T1）：MessageBus.post(msg)、pull(recipient)->Optional[Message]（FIFO）、pending()、ordered()->list[Message]（按 (tick,id)）。契约 C-BUS-01：ordered() 对相同输入稳定且确定。
- T5 miniagents/agents.py（依赖 T1,T3）：Agent 基类 handle(msg, blackboard)->list[Message]；示例角色 ProducerAgent、ReducerAgent；agent 不得直接改共享状态，只经 Blackboard。
- T6 miniagents/scheduler.py（依赖 T2,T4）：Scheduler.dispatch_once()->Optional[Message]（拉一条、advance clock、投递并返回派发的消息），run_until_idle()；契约 C-SCHED-01：每次成功 dispatch 使 clock 恰好 +1，空闲时不推进。
- T7 miniagents/orchestrator.py（依赖 T3,T5,T6）：Orchestrator 接收任务 DAG（task_id -> deps 与其对应 agent/初始消息），按拓扑序执行，含 max_attempts 重试与 blocked 处理；契约 C-ORCH-01：拓扑序 + 失败回滚 + 超限 blocked，且返回可复现的执行轨迹。
- T8 miniagents/checkpoint.py（依赖 T7）：CheckpointManager.save(orchestrator)->dict、load(dict)->可 resume 的编排器；契约 C-CKPT-01：跑到一半 save，load 后 resume 的最终 blackboard 与消息轨迹，必须与不中断整跑完全一致。
- T9 集成（依赖全部）：miniagents/__init__.py 导出上述公共 API；tests/test_integration.py 跑一个端到端场景（多个 Producer 产出、Reducer 归并，经 bus+scheduler 驱动），在中途 checkpoint、restore 后继续，断言最终黑板与消息轨迹与整跑一致，并验证拓扑序与 (tick,id) 排序不变量。

[约束]
- 只用标准库；完全确定；每模块独立测试文件；测试里不得写死具体随机值，而应通过同种子重跑或 snapshot 对照来验证确定性。
- 并行任务只改自己的文件；Planner 必须先产出 world_spec 与各任务的 contract_ids，并把 state/agents -> bus/scheduler -> orchestrator -> checkpoint 的依赖关系表达清楚。
- Reviewer 关注跨模块不变量是否被真正满足（时钟推进、投递顺序、拓扑序、回放一致），而非仅单模块通过。
"""


# 默认用 multi_agent_framework_v3（miniagents，当下更难的对照题）。
# 想跑上一版更简单的 microworld：把下一行改成 GOAL = GOAL_MICROWORLD；
# 想跑最初的宽 DAG 并行题：GOAL = GOAL_PYTOOLBOX；或用 N2A_GOAL / N2A_GOAL_FILE 覆盖。
GOAL = GOAL_MULTIAGENT


def resolve_goal() -> str:
    """允许压测脚本/环境变量覆盖目标，不必每轮手改 run.py。"""
    goal_file = os.environ.get("N2A_GOAL_FILE", "").strip()
    if goal_file:
        with open(goal_file, "r", encoding="utf-8") as f:
            return f.read()
    return os.environ.get("N2A_GOAL", GOAL)


def main():
    # max_concurrency = 并发硬上限（= 期望并行度）；客户端会用 AIMD 从 start 起自适应逼近，
    # 遇容量型 429 自动减半、耐心等冷却，不再因它崩整轮。
    client = N2AClient(ClientConfig(base_url=BASE_URL, api_key=API_KEY, account_count=ACCOUNT_COUNT,
                                    max_concurrency=PARALLEL,
                                    timeout_sec=TIMEOUT_SEC,
                                    dispatch_spacing_sec=SPACING))
    ws = Workspace(WS)
    print(f"[paths] 代码产物目录（相对当前目录）：{WS}")
    print(f"[paths]   实际绝对路径：{os.path.abspath(WS)}")
    print(f"[paths] 模型回复日志：{os.path.join(WS, '.debug')}  (每次请求一个文件)")
    print(f"[paths] 任务板：{os.path.join(WS, 'project.json')}")
    print(f"[paths] 运行审计日志：{os.path.join(WS, 'transcript.jsonl')}  (一行一次调用，与任务板同级)")
    state = ProjectState.load_or_create(os.path.join(WS, "project.json"), goal=resolve_goal())
    # runner 修复后直接重跑旧工作区时，自动重新开放 blocked 任务；保留既有反馈，
    # 但重置尝试计数，避免一领取就再次 blocked。设 N2A_RETRY_BLOCKED=0 可关闭。
    if os.environ.get("N2A_RETRY_BLOCKED", "1") != "0":
        reopened = state.reopen_blocked(reset_attempts=True)
        if reopened:
            print(f"[resume] 重新开放 blocked 任务：{reopened}")
    task_sandbox = os.environ.get("N2A_TASK_SANDBOX", "1") != "0"
    structured_contracts = os.environ.get("N2A_STRUCTURED_CONTRACTS", "1") != "0"
    broker = os.environ.get("N2A_BROKER", "1") != "0"
    explore = os.environ.get("N2A_EXPLORE", "1") != "0"
    single_file_write = os.environ.get("N2A_SINGLE_FILE", "1") != "0"
    shadow_workspace = os.environ.get("N2A_SHADOW_WORKSPACE", "1") != "0"
    print(f"[runtime] max_steps={MAX_STEPS_PER_TASK} max_attempts={MAX_ATTEMPTS} max_llm_calls={MAX_LLM_CALLS} parallel={PARALLEL}")
    print(f"[layers] P2任务沙箱={task_sandbox} P4结构化契约={structured_contracts} P6上下文经纪人={broker} EXPLORE={explore} 单文件施工={single_file_write} ShadowWorkspace={shadow_workspace}")
    orch = Orchestrator(
        client, ws, state,
        lead_model=LEAD_MODEL,
        reviewer_model=REVIEWER_MODEL,
        converter_model=CONVERTER_MODEL,
        max_steps_per_task=MAX_STEPS_PER_TASK, max_attempts=MAX_ATTEMPTS, max_llm_calls=MAX_LLM_CALLS,
        max_parallel=PARALLEL,
        prompt_full=PROMPT_FULL,
        prompt_full_after_attempts=PROMPT_FULL_AFTER_ATTEMPTS,
        repair_mode=REPAIR_MODE,
        changeset_repair=CHANGESET_REPAIR,
        quality_gates=QUALITY_GATES,
        interfaces=INTERFACES,
        replan=REPLAN,
        task_sandbox=task_sandbox,
        structured_contracts=structured_contracts,
        broker=broker,
        explore=explore,
        single_file_write=single_file_write,
        shadow_workspace=shadow_workspace,
        transcript_full_messages=TRANSCRIPT_FULL_MESSAGES,
    )
    return orch.run()


if __name__ == "__main__":
    try:
        raise SystemExit(0 if main() else 1)
    except KeyboardInterrupt:
        print("\n[中断] 已停止。进度已实时落盘到 project.json，直接重跑 run.py 即可从断点续跑。")
        raise SystemExit(130)
