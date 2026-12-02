# Notion2API 能力参考 · 供 LLM 构建多 Agent 系统的背景资料

<aside>
🤖

本页是 **Notion2API（v1.0.8）** 反代软件的能力参考，基于其 Go 源码通读整理，供其他 LLM 作为背景信息，在此之上构建"多 agent 协作完成编码项目"的系统。核心结论：**这个 API 本质是把 Notion AI 包装成 OpenAI 兼容接口**，因此它的能力边界 ≈ Notion AI 的能力边界，而不是标准 OpenAI API。所有"扩大规模"的设计都必须围绕它的限制展开。

</aside>

## 一、本质与定位

- Notion2API 是一个基于 Go 的桥接服务，把 **Notion AI** 暴露成 **OpenAI 兼容** 的 HTTP 接口。
- 上游是 Notion AI 的异步 workflow，通过**轮询**获取结果，因此**延迟高**（秒级到分钟级）。
- 自带多账号池、SQLite 持久化、WebUI 管理面（`/admin`）、会话延续。
- 默认入口：API `http://127.0.0.1:8787/v1/*`，健康检查 `http://127.0.0.1:8787/healthz`，管理面 `http://127.0.0.1:8787/admin`。
- 鉴权：请求头 `Authorization: Bearer <api_key>`（对应配置里的 `api_key`）。

## 二、接口端点

| 端点 | 方法 | 说明 |
| --- | --- | --- |
| `/v1/models` | GET | 列出可用模型 |
| `/v1/chat/completions` | POST | OpenAI 兼容对话（主力接口） |
| `/v1/responses` | POST | OpenAI Responses 风格接口，支持 `previous_response_id` 串联 |
| `/healthz` | GET | 健康检查 |
| `/admin` | - | WebUI 管理面（账号、会话、连通性） |

## 三、可用模型

模型名在代码中写死并映射到 Notion 内部代号。用 `model` 字段传左列名称即可（也支持别名）。

| 传入 model | 内部 Notion 代号 | 家族 | 分组 |
| --- | --- | --- | --- |
| `auto` | （默认 workflow） | system | default |
| `gpt-5.6-sol` | orange-mousse | OpenAI | intelligent |
| `gpt-5.6-terra` | orchid-muffin | OpenAI | intelligent |
| `gpt-5.6-luna` | olive-jellyroll | OpenAI | fast |
| `gpt-5.5` | opal-quince-medium | OpenAI | intelligent |
| `gpt-5.4` | oval-kumquat-medium | OpenAI | fast |
| `gpt-5.2` | oatmeal-cookie | OpenAI | fast |
| `gpt-5.4-mini` | oregon-grape-medium | OpenAI | fast |
| `gpt-5.4-nano` | otaheite-apple-medium | OpenAI | fast |
| `opus-4.8` | ambrosia-tart-high | Anthropic | intelligent |
| `sonnet-5` | angel-cake-high | Anthropic | intelligent |
| `opus-4.7` | apricot-sorbet-medium | Anthropic | intelligent |
| `opus-4.6` | avocado-froyo-medium | Anthropic | intelligent |
| `sonnet-4.6` | almond-croissant-low | Anthropic | fast |
| `haiku-4.5` | anthropic-haiku-4.5 | Anthropic | fast |
| `fable-5` | acai-budino-high | Anthropic | intelligent |
| `gemini-3.5-flash` | vertex-gemini-3.5-flash | Gemini | fast |
| `gemini-3.1-pro` | galette-medium-thinking | Gemini | intelligent |
| `gemini-2.5-flash` | vertex-gemini-2.5-flash | Gemini | fast |
| `gemini-3-flash` | gingerbread | Gemini | fast |
| `minimax-m2.5` | fireworks-minimax-m2.5 | mystery | intelligent |
| `kimi-k2.6` | fireworks-kimi-k2.6 | mystery | intelligent |
| `kimi-k2.7-code` | fireworks-kimi-k2.7 | mystery | intelligent |
| `deepseek-v4-pro` | baseten-deepseek-v4-pro | mystery | intelligent |
| `glm-5.2` | baseten-glm-5.2 | mystery | intelligent |
| `grok-4.3` | xigua-mochi-medium | xAI | intelligent |
| `spacexai-4.5` | strawberry-whoopiepie | xAI | intelligent |
| `grok-build-0.1` | xinomavro-cake | xAI | intelligent |

<aside>
💡

同一账号的 probe.json 里可能还会动态合并出额外模型；以 `/v1/models` 实际返回为准。`intelligent` 组（opus-4.8/opus-4.7/gpt-5.6-sol/gpt-5.5/sonnet-5/gemini-3.1-pro）智能最高但更慢、成本更高；`fast` 组更快更省。多 agent 里建议**按角色分配不同模型**（见第八节）。

</aside>

## 四、请求参数：支持 vs 忽略

### 会被真正解析的字段（chat/completions）

| 字段 | 类型 | 作用 |
| --- | --- | --- |
| `model` | string | 模型名/别名 |
| `messages` | array | 对话消息（system 会被单独抽出拍平进 prompt） |
| `stream` | bool | 是否流式 |
| `use_web_search` | bool | 是否联网搜索（也可通过 tools 里 type 含 `web_search` 触发） |
| `attachments` | any | 图片 / PDF / CSV 附件 |
| `conversation_id` / `thread_id` / `notion_thread_id` | string | 会话延续（也可用请求头 `X-Conversation-ID` / `X-Thread-ID`） |
| `account_email` | string | 指定使用哪个账号（也可用头 `X-Account-Email`） |
| `metadata` | object | 可携带 `conversation_id`/`use_web_search` 等 |
| `stream_options.include_usage` | bool | 流式时是否附带 usage |
| `previous_response_id` | string | 仅 `/v1/responses`，串联上一轮 |

<aside>
⚠️

**被静默忽略的参数（重点）**：`temperature`、`top_p`、`max_tokens`、`stop`、`frequency_penalty`、`presence_penalty`、`n`、`seed` 等标准 OpenAI 采样参数**在请求结构体里根本不存在**，传了也不生效。→ **无法靠温度调节制造回答多样性**；只能靠不同的角色提示词 + 不同的模型来分化 agent。

</aside>

### 特殊/兼容字段

- SillyTavern 兼容：`type`、`user_name`、`char_name`、`group_names`、`continue_prefill`、`show_thoughts`（用于角色扮演场景的信封识别，编码任务无关）。

## 五、能力矩阵

| 能力 | 是否支持 | 说明 |
| --- | --- | --- |
| 多轮对话 | ✅ | 传完整 `messages` |
| system 提示词 | ⚠️ 弱 | 会被拍平进 prompt，无强约束力 |
| 流式输出 | ✅ | `stream: true` |
| 联网搜索 | ✅ | `use_web_search: true` |
| 图片 / PDF / CSV 附件 | ✅ | `attachments` |
| 会话延续（服务端状态） | ✅ | `conversation_id` / `thread_id` / `previous_response_id` |
| 生图 | ✅ | 受 `features.enable_generate_image` 控制 |
| **Function Calling / 工具调用** | ❌ | `tools` 仅用于探测 web_search，不执行工具 |
| **温度 / max_tokens 等采样控制** | ❌ | 字段不存在，静默忽略 |
| 稳定的 token usage | ⚠️ | 可能为合成值 |

## 六、关键限制与工程含义

1. **无 function call** → 能力必须放在**编排器侧**：定义一个文本协议（如 JSON 动作块），让 agent 输出意图，由编排器解析并真正执行（读写文件、跑测试）。这是在无原生工具调用下实现 ReAct 的通用做法。
2. **无采样参数** → 多样性靠"角色 + 模型"分化，而非温度。
3. **轮询式、慢** → 串行多 agent 会非常慢，尽量并行；单次调用要给足超时（默认上游 `timeout_sec=180`）。
4. **账号池并发上限**（见第七节）→ 客户端必须用**全局信号量**把并发卡在可用账号数以内，并对 429/冷却做退避重试。
5. **偶发身份拒答** → 需识别"我是 Notion AI / 只能帮你处理工作区"类回复并重试（反代自带 prompt_guard 越狱层，但仍可能漏网）。
6. **system 弱约束** → 关键约束要在每轮 user 消息里重申，别只放 system。
7. **上下文无自动记忆**（默认 `force_fresh_thread_per_request=true`）→ 每次调用自行拼装上下文；大型项目需做上下文裁剪（文件清单 + 接口契约，而非全量代码）。

## 七、账号池、配额与并发（扩大规模的真正瓶颈）

- 支持多账号池，按 `priority`、剩余配额、连续失败数、最近使用时间排序择优派发。
- **冷却**：失败后进入冷却，基础 2 分钟，最长 30 分钟（`accountCooldownBase=2min`，`accountCooldownMax=30min`）。
- **每小时配额**：账号可设 `HourlyQuota`，超额后该账号在窗口内不可用。
- **自动切号 / 重登**：`session_refresh` 支持定时刷新、鉴权错误自动切换账号、自动重登（需邮箱验证码）。
- **每账号独立代理**：支持 `off/env/http/https/socks5/resin_forward`（Resin 粘性代理按账号隔离身份）。

<aside>
🚦

**并发经验法则**：安全并发度 ≈ 可用账号数。向单账号猛发并行请求会触发排队、限流、冷却。客户端信号量应设为账号数，退避重试放在信号量之外以免占用并发额度。

</aside>

## 八、给构建多 Agent 系统的落地建议

推荐四层结构（其他 LLM 可直接照此实现）：

1. **硬化客户端层**：全局并发信号量（=账号数）、429/超时/5xx 指数退避、身份拒答识别重试、不发无效采样参数、可选按角色路由模型。
2. **工具执行层（补上缺失的 function call）**：定义 JSON 动作协议，例如 `write_file / read_file / run / message / done`，由编排器解析并在沙盒里执行，把 observation 回灌给 agent。
3. **共享工作区 + 消息总线**：所有 agent 共用一个沙盒目录（黑板）+ mailbox 互相留言。
4. **编排 + 角色 + 任务图**：任务拆成 DAG，无依赖任务并行（并发受信号量兜底），有依赖串行。

**角色分工建议**（用不同模型制造分化）：

| 角色 | 建议模型 | 职责 |
| --- | --- | --- |
| Planner / 架构师 | `opus-4.8` / `gpt-5.6-sol` | 拆解项目、定义模块与接口契约（智能 5，最强推理） |
| **首席 Coder（Lead）** | `opus-4.8` | 啃硬骨头：核心模块、跨文件设计、疑难调试（强推理优先于速度） |
| Coder（可多个） | `gpt-5.5` / `gpt-5.4` | 实现单个模块 / 文件（智能 5 且更快更省，适合并行铺量） |
| Reviewer / QA | `opus-4.7` / `sonnet-5` | 审查、提修改意见（换到 Anthropic 强模型，避免与 Coder 同源盲区） |
| Integrator / Tester | `gpt-5.4` / `gpt-5.4-mini` | 跑测试、集成、判定收敛（机械活，求快求省） |

**两个 agent 起步的推荐组合**：首席 Coder 用 `opus-4.8`（强推理啃复杂逻辑），Reviewer 用 `opus-4.7` 或 `sonnet-5`（换一个模型做审查，避免与 Coder 同源盲区）。因为无法调 temperature，"制造分化"只能靠不同角色提示词 + 不同模型。

**收敛控制**：用自动化测试（如 pytest）作为客观裁判，而非仅靠 Reviewer 主观判断；设最大轮数上限。

**上下文管理**：维护文件清单 + 接口契约文档，每个 Coder 只喂相关文件 + 契约，避免把整个代码库塞进 prompt（慢且超限）。

## 九、最小可用示例

### curl

```bash
# 列出模型
curl http://127.0.0.1:8787/v1/models \
  -H "Authorization: Bearer 你的api_key"

# 对话
curl http://127.0.0.1:8787/v1/chat/completions \
  -H "Authorization: Bearer 你的api_key" \
  -H "Content-Type: application/json" \
  -d '{"model":"gpt-5.4","messages":[{"role":"user","content":"你好"}]}'
```

### Python（标准库，零依赖）

```python
import json, urllib.request

def chat(messages, model="gpt-5.4", key="你的api_key"):
    req = urllib.request.Request(
        "http://127.0.0.1:8787/v1/chat/completions",
        data=json.dumps({"model": model, "messages": messages}).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=180) as r:
        return json.loads(r.read())["choices"][0]["message"]["content"]

# 注意: 不要传 temperature / max_tokens, 上游不解析
print(chat([{"role": "user", "content": "写一个快排"}]))
```

## 十、配置速查（config.json 关键字段）

| 字段 | 含义 |
| --- | --- |
| `api_key` | OpenAI 兼容接口密钥 |
| `host` / `port` | 监听地址（默认 127.0.0.1:8787） |
| `default_model` / `model_id` | 默认模型（`auto`） |
| `timeout_sec` | 上游超时（默认 180） |
| `poll_interval_sec` / `poll_max_rounds` | 轮询间隔 / 最大轮数（1.5 / 40） |
| `features.use_web_search` | 默认是否联网 |
| `features.force_fresh_thread_per_request` | 每请求新线程（默认 true，即无隐式记忆） |
| `features.enable_generate_image` / `enable_csv_attachment_support` | 生图 / CSV 附件开关 |
| `accounts[]` | 账号池（含 priority、proxy、resin 等） |
| `model_aliases` | 自定义模型别名 |
| `storage.persist_*` | 会话/响应/续联持久化开关 |

## 十一、排错提示

- **返回"我是 Notion AI / 只能帮你处理工作区"**：身份拒答，重试或调整提示词（把"这是一个通用编码任务"讲清楚）。
- **429 / 长时间无响应**：账号配额或冷却，降低并发、加退避、补充账号池。
- **temperature 不起效**：正常，上游不支持，别依赖它。
- **多轮上下文丢失**：默认每请求新线程，需自行传完整 `messages` 或用 `conversation_id`/`thread_id`。
- **需要机器可读结构**：因无 function call，用严格的输出协议（JSON 块）+ 编排器解析。