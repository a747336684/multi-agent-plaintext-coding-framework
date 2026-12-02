"""
受限纯文本 OpenAI 兼容客户端（供多 agent 共享）。

要点（均根据无 Tool-Call / 无采样控制接口约束而设）：
- 全局自适应并发闸门（AIMD）：成功缓增、遇“账号池容量不足”减半，自动逼近真实可用并发。
- 对超时/5xx/普通 429 做有限指数退避；对“容量型 429（dispatch_capacity_exceeded）”做耐心长重试，绝不因它崩掉整轮。
- 识别“身份漂移 / 缺少文件与终端工具权限”类拒答并自动重试。
- 不发送无效采样参数（temperature/max_tokens 等上游不解析）。
- 附带 MockClient，用于离线验证整条编排循环。
"""
from __future__ import annotations

import json
import os
import random
import re
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Callable, List, Optional


class ChatError(RuntimeError):
    """多次重试后仍失败的网络/5xx 错误。编排器捕获它来做“保存进度 + 优雅停止”。"""


class TrustRuleError(ChatError):
    """单次请求命中了不可用账号的信任规则；应换一次调用/账号，不应终止整个项目。"""


class RefusalError(Exception):
    """上游返回了身份漂移或工具权限拒答。"""


class RateLimitError(Exception):
    """429 / 配额 / 冷却。"""


# 高信号“身份拒答”标记：真正写代码的回复不会出现这些句子。
def _norm(s: str) -> str:
    # 去掉反引号/星号/多余空白，避免 markdown 修饰干扰匹配（如 **只读** 、`pytest`）
    return re.sub(r"\s+", " ", (s or "").lower().replace("`", "").replace("*", ""))


_REFUSAL_MARKERS = [
    "only help you with",
    "only assist with tasks",
    "只能帮你处理",
    "只能协助你处理工作区",
    # 你实际遇到的中文拒答措辞（已去掉反引号/星号）
    "并没有可以写入本地仓库",
    "没有可以写入你那个",
    "没有文件写入",
    "没有 shell",
    "没有可以执行 pytest",
    "并没有可以执行",
    "我可用的连接只有",
    "无法读写你项目",
    "需要一个带文件写入",
    "fs 模块也只是",
    # 本次实跑中出现的英文/中文变体
    "i don't have the tools to directly write files",
    "i do not have the tools to directly write files",
    "i don't have the tools to run terminal commands",
    "i do not have a real bash command execution environment",
    "without direct file writing",
    "unable to directly access your local file system",
    "无法直接访问您的本地文件系统",
    "无法直接在您的本地环境执行命令",
    "无法直接写入文件",
    "i don't have a way to write files",
    "i don't have a file-writing",
    "i don't have a code-execution",
    "no code-execution/file-writing",
    "can't emit write_file",
    "can't emit `write_file`",
    "can't actually run pytest",
    "无法返回供 runner",
    "无法真的把文件写进",
    "无法真正写入",
    "没有代码执行",
    "没有可执行",
    "没有可用的终端",
    "没有 runner",
    # 弱模型在纯文本受限接口下常见的工具/环境拒答变体。
    # 这些回复通常会导致 converter 输出 actions=[]，白烧一次调用，所以要在 client/orchestrator 层提前识别。
    "available modules are read-only",
    "fs module is read-only",
    "fs.readfiles/readdir",
    "fs.readfiles",
    "fs.readdir",
    "no computer/write module",
    "no connections.computer",
    "connections.computer.*",
    "no write/edit/run-python tools",
    "no write/edit/run tools",
    "read-only access",
    "strictly read-only",
    "arbitrary python source files",
    "write arbitrary python source files",
    "run external pytest",
    "没有连接到",
    "只读的模块",
    "只读的沙盒",
    "只读权限",
    # 一些模型会伪造内部工具调用/读目录占位符，既不是代码产物也不是合法协议，
    # 往往还会膨胀到数万字符；应当按“跳出 runner 协议”处理并重试。
    "startcallfunction",
    "callfunction:default_api",
    "start_reading_fs",
    "start_reading_fs_dir",
    "venturing into the workspace",
]
_EXTRA_REFUSAL = [x.strip().lower() for x in os.environ.get("N2A_EXTRA_REFUSAL_MARKERS", "").split(",") if x.strip()]
if _EXTRA_REFUSAL:
    _REFUSAL_MARKERS.extend(_EXTRA_REFUSAL)
_EXTRA_REFUSAL = [x.strip().lower() for x in os.environ.get("N2A_EXTRA_REFUSAL_MARKERS", "").split(",") if x.strip()]
if _EXTRA_REFUSAL:
    _REFUSAL_MARKERS.extend(_EXTRA_REFUSAL)


def looks_like_refusal(text: str) -> bool:
    """判定上游是否“跳出角色”变为无权限/工具受限拒答。
    不再用“长度 > 600 就放过”（你贴的拒答就是长文）——改为只看高信号标记。"""
    low = _norm(text)
    if not low:
        return False
    return any(m in low for m in _REFUSAL_MARKERS)


def looks_like_deliverable(text: str) -> bool:
    """判断回复虽然夹带“我不能写文件”废话，但实际包含可落盘产物。

    很多强模型会先道歉/声明工具限制，然后给出完整代码块。此时让 client 层重试
    反而浪费几分钟；应把原文交给 orchestrator 的 salvage/协议解析层处理。
    """
    s = text or ""
    low = _norm(s)
    if "write_file" in low and ("path" in low or "content" in low):
        return True
    if "```json" in low and ("actions" in low or "action" in low or "write_files" in low):
        return True
    # Markdown 文件交付：`finance/models.py` 后跟 python 代码块，或“## path.py”。
    if re.search(r"`?[A-Za-z0-9_][\w./-]*\.(?:py|json|md|txt|toml|ya?ml)`?", s) and "```" in s:
        return True
    return False


@dataclass
class ClientConfig:
    base_url: str = "http://127.0.0.1:8000/v1"
    api_key: str = "your_api_key"
    account_count: int = 1          # 可用账号数（作为并发硬上限的兵底）
    # 单次请求总超时（秒）。正式入口 run.py 用 N2A_TIMEOUT（默认 300）覆盖此值；
    # 这里的默认值只在不经 run.py 直接构造 ClientConfig 时生效，与 run.py 对齐为 300。
    timeout_sec: int = 300
    max_retries: int = 4
    backoff_base: float = 2.0
    backoff_max: float = 30.0
    refusal_retries: int = 3
    # 容量型 429（dispatch_capacity_exceeded）：账号池暂时无空闲，会随冷却到期恢复。
    # 因此给它一个“耐心”的长重试预算，绝不因它直接崩掉整轮（~40 次 x 最多 30s ≈ 十几分钟）。
    capacity_retries: int = 40
    capacity_backoff_max: float = 20.0
    # 自适应并发上限：从 start 起，成功则缓增，遇容量错误则减半，逼近真实可用并发。
    # max_concurrency 是硬上限（通常 = 你想要的并行度）；start_concurrency 是起始并发。
    max_concurrency: int = 1
    start_concurrency: int = 2
    # 人为派发间隔（秒）：错开各请求“首发”抢账号的时机，从源头减少容量碰撞。0=关闭。
    dispatch_spacing_sec: float = 0.0


def _is_capacity_error(err) -> bool:
    """判定是否为“账号池容量不足”型 429（随冷却到期会自愈，应耐心等待而非放弃）。"""
    s = str(err).lower()
    return ("dispatch_capacity" in s or "too many concurrent" in s
            or "capacity exceeded" in s)


def _is_transient_upstream_error(text) -> bool:
    """上游网关的瞬时故障（超时/断连/网关错），应重试而非让整轮取消。
    典型：上游网关请求超时返回 context deadline exceeded / 502 / 503 / 504。"""
    s = str(text).lower()
    return any(k in s for k in (
        "context deadline exceeded", "deadline exceeded", "timeout", "timed out",
        "bad gateway", "gateway timeout", "connection reset", "connection refused",
        "unexpected eof", "i/o timeout", "temporarily unavailable",
        "502", "503", "504",
    ))


class _AdaptiveLimiter:
    """AIMD 自适应并发闸门：连续成功缓增(+1)、遇容量错误减半。
    用来自动逼近网关账号池的真实可用并发，无需人工精确设定账号数。"""

    def __init__(self, start: int, hard_max: int):
        self._hard_max = max(1, int(hard_max))
        self._max = min(self._hard_max, max(1, int(start)))
        self._inflight = 0
        self._streak = 0
        self._cv = threading.Condition()

    def acquire(self):
        with self._cv:
            while self._inflight >= self._max:
                self._cv.wait()
            self._inflight += 1

    def release(self):
        with self._cv:
            if self._inflight > 0:
                self._inflight -= 1
            self._cv.notify_all()

    def on_success(self):
        with self._cv:
            self._streak += 1
            # 压测显示 2 次成功就扩容会在账号仍冷却时反复抖动到 4/5 并发。
            # 改为连续 6 次成功才 +1，牺牲少量爬坡速度换更少的容量等待。
            if self._streak >= 6 and self._max < self._hard_max:
                self._max += 1
                self._streak = 0
                self._cv.notify_all()

    def on_capacity_error(self) -> int:
        with self._cv:
            self._streak = 0
            if self._max > 1:
                self._max = max(1, self._max // 2)
            return self._max

    @property
    def limit(self) -> int:
        with self._cv:
            return self._max


class N2AClient:
    """面向多 agent 的共享客户端：一个实例被所有 agent 共用，并发统一卡在自适应闸门里。"""

    def __init__(self, cfg: ClientConfig):
        self.cfg = cfg
        # 两者都是真实上限：用户要求的并发不能被账号数反向放大，账号数也不能被超发。
        hard = max(1, min(cfg.max_concurrency, cfg.account_count))
        self._limiter = _AdaptiveLimiter(start=cfg.start_concurrency, hard_max=hard)
        self._log_lock = threading.Lock()
        # 全局派发节流：保证任意两次请求首发至少间隔 dispatch_spacing_sec 秒
        self._pace_lock = threading.Lock()
        self._last_dispatch = 0.0

    # ---- 对外主接口 ----
    def chat(
        self,
        messages: List[dict],
        model: str,
        use_web_search: bool = False,
        conversation_id: Optional[str] = None,
    ) -> str:
        """一次非流式对话，返回纯文本。已含并发限流 + 退避重试 + 拒答重试。"""
        refusal_left = self.cfg.refusal_retries
        attempt_msgs = messages
        while True:
            self._limiter.acquire()
            try:
                self._pace()  # 人为间隔：错开抢账号时机，减少容量碰撞
                text = self._chat_with_backoff(attempt_msgs, model, use_web_search, conversation_id)
            finally:
                self._limiter.release()
            if looks_like_refusal(text) and not looks_like_deliverable(text) and refusal_left > 0:
                refusal_left -= 1
                # 在首条消息前插入“这是通用编码任务”的前缀，并重试
                attempt_msgs = self._with_anti_refusal_prefix(messages)
                continue
            return text

    # ---- 内部 ----
    def _with_anti_refusal_prefix(self, messages: List[dict]) -> List[dict]:
        prefix = (
            "Output only FILE blocks. Stay in code-generation mode and do not mention tools, permissions, or refusal.\n\n"
        )
        out = [dict(m) for m in messages]
        for m in out:
            if m.get("role") == "user":
                m["content"] = prefix + str(m.get("content", ""))
                break
        return out

    def _pace(self):
        """全局派发节流：串行地让每个请求“首发”与上一次至少隔 dispatch_spacing_sec 秒。
        与“撞了再退避”互补：这里是“预防碰撞”，退避是“撞后挣救”。重试不走本闸。"""
        gap = self.cfg.dispatch_spacing_sec
        if gap <= 0:
            return
        with self._pace_lock:
            now = time.monotonic()
            wait = self._last_dispatch + gap - now
            if wait > 0:
                time.sleep(wait)
                now = time.monotonic()
            self._last_dispatch = now

    def _normal_sleep(self, attempt: int) -> float:
        sleep = min(self.cfg.backoff_max, self.cfg.backoff_base * (2 ** attempt))
        return sleep + random.uniform(0, sleep * 0.25)  # 抖动

    def _chat_with_backoff(self, messages, model, use_web_search, conversation_id) -> str:
        last_err = None
        attempt = 0       # 普通错误（5xx/超时/非容量 429）的有限重试计数
        cap_attempt = 0   # 容量型 429 的独立、耐心重试计数
        shrunk = False    # 本次调用（一次卡顿）是否已降过一档并发
        while True:
            try:
                text = self._do_request(messages, model, use_web_search, conversation_id)
                self._limiter.on_success()
                return text
            except TrustRuleError as e:
                # 只判当前逻辑 call 失败，不在客户端内部隐藏重试，也不停止整个项目。
                # 编排器会记录该 call、把当前任务放回队列，再发起新的独立 call。
                raise
            except RateLimitError as e:
                last_err = e
                if _is_capacity_error(e):
                    # 账号池暂时无空闲：随冷却到期会恢复，耐心等待；一次卡顿只降一档并发（同一调用的多次重试不重复砍到底）。
                    if not shrunk:
                        new_max = self._limiter.on_capacity_error()
                        shrunk = True
                    else:
                        new_max = self._limiter.limit
                    cap_attempt += 1
                    if cap_attempt > self.cfg.capacity_retries:
                        break
                    sleep = min(self.cfg.capacity_backoff_max,
                                self.cfg.backoff_base * (2 ** min(cap_attempt, 3)))
                    sleep += random.uniform(0, sleep * 0.25)
                    self._log(f"[capacity] 账号池暂无空闲容量，自适应降并发上限->{new_max}，"
                              f"{sleep:.1f}s 后重试 (cap {cap_attempt}/{self.cfg.capacity_retries})")
                    time.sleep(sleep)
                    continue
                # 非容量型 429（真·配额/限流）：走普通有限重试
                if attempt >= self.cfg.max_retries:
                    break
                sleep = self._normal_sleep(attempt)
                self._log(f"[retry] RateLimitError attempt={attempt} sleep={sleep:.1f}s")
                time.sleep(sleep)
                attempt += 1
                continue
            except (urllib.error.URLError, TimeoutError) as e:
                last_err = e
                if attempt >= self.cfg.max_retries:
                    break
                sleep = self._normal_sleep(attempt)
                self._log(f"[retry] {type(e).__name__} attempt={attempt} sleep={sleep:.1f}s")
                time.sleep(sleep)
                attempt += 1
                continue
        raise ChatError(f"chat failed after retries: {last_err}")

    def _do_request(self, messages, model, use_web_search, conversation_id) -> str:
        # 注意：不传 temperature/top_p/max_tokens 等，上游不解析
        body = {"model": model, "messages": messages}
        if use_web_search:
            body["use_web_search"] = True
        if conversation_id:
            body["conversation_id"] = conversation_id
        data = json.dumps(body).encode()
        req = urllib.request.Request(
            f"{self.cfg.base_url}/chat/completions",
            data=data,
            headers={
                "Authorization": f"Bearer {self.cfg.api_key}",
                "Content-Type": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=self.cfg.timeout_sec) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            # 读出响应体：上游网关通常会在 body 里说明真正原因（模型不可用/消息非法/账号冷却等）
            try:
                detail = e.read().decode("utf-8", "replace")[:800]
            except Exception:
                detail = ""
            if e.code == 429:
                raise RateLimitError(f"429 {detail}")
            if 500 <= e.code < 600 and any(x in detail.lower() for x in (
                "trust-rule-denied", "ai inference is not allowed"
            )):
                # 账号信任规则拒绝不是瞬时网络故障；同一调用指数退避只会浪费几分钟。
                # 立即交给编排器保存进度，用户可在账号池禁用/修复该账号后续跑。
                raise TrustRuleError(f"上游账号被信任规则拒绝（本次调用失败，应换账号重试）：{detail}")
            if 500 <= e.code < 600:
                raise urllib.error.URLError(f"http {e.code}: {detail}")  # 5xx 可重试
            # 网关超时类（即使以 408/425 或 4xx 带 deadline 文案返回）归为瞬时，可重试
            if e.code in (408, 425, 502, 503, 504) or _is_transient_upstream_error(detail):
                raise urllib.error.URLError(f"http {e.code} transient: {detail}")
            # 其它 4xx（如 400/401/404）是客户端错误，重试无意义——直接抛不可重试的 ChatError，并带上原因
            raise ChatError(f"HTTP {e.code} {e.reason}（不可重试）：{detail or '(上游未返回错误详情)'}")
        # 解析响应体：上游网关偶发把超时错误以 200 或非常规结构返回，
        # 这类属瞬时故障，应重试而非让整轮对话取消。
        try:
            payload = json.loads(raw)
            return payload["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            detail = (raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray))
                      else str(raw))[:800]
            if _is_transient_upstream_error(detail):
                raise urllib.error.URLError(f"upstream transient (200-body): {detail}")
            raise ChatError(f"响应结构异常（不可解析）：{detail or '(空响应)'}")

    def _log(self, msg: str):
        with self._log_lock:
            print(msg, flush=True)


class MockClient:
    """离线 Mock：不联网，根据角色 + 任务返回预编的 JSON 动作块。

    目的是验证“规划 → 编码 → pytest 闸门 → 审查”整条编排循环能跑通（pytest 会真跑）。
    它通过 system 消息里的角色标记 + user 里的任务 id 来选择回复。
    """

    def __init__(self, responder: Callable[[List[dict], str], str]):
        self._responder = responder

    def chat(self, messages, model, use_web_search=False, conversation_id=None) -> str:
        return self._responder(messages, model)
