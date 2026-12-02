"""
工具执行层：在无 function call 的前提下，用“JSON 动作协议 + 编排器真执行”补上工具能力。

agent 输出必须包含一个 JSON 对象（可带或不带代码围栏），形如：
```json
{"actions": [
  {"type": "write_file", "path": "src/foo.py", "content": "..."},
  {"type": "read_file", "path": "src/foo.py"},
  {"type": "run", "cmd": "pytest -q"},
  {"type": "message", "to": "reviewer", "text": "..."},
  {"type": "done", "summary": "..."}
]}
```
编排器解析并在沙盒目录里真执行，把 observation 回灌给 agent。

解析健壮性（重要）：不依赖代码围栏正则（围栏可能是 `json / ``` / ~~~ / 无，且字符串内部可能含有反引号与三反引号），
而是用花括号配平扫描（遇到字符串会正确跳过内部的 { } 与引号），再用 json.loads(strict=False) 容忍字符串内的字面换行。
"""
from __future__ import annotations

import json
import hashlib
import os
import re
import signal
import shutil
import subprocess
import sys
import time
import threading
try:
    import psutil  # optional: child-tree RSS/CPU watchdog
except Exception:
    psutil = None
from dataclasses import dataclass
from typing import Iterator, List, Optional

# 保留（仅作兵底）：不再依赖它做主解析
_JSON_BLOCK = re.compile(r"```(?:json)?\s*(.*?)```", re.DOTALL)


def _iter_balanced_json(text: str) -> Iterator[str]:
    """从 text 里按花括号配平依次产出候选 JSON 对象子串。正确处理字符串与转义，
    因此字符串内部的 { } ` 不会干扰配平。"""
    n = len(text)
    i = 0
    while i < n:
        if text[i] == "{":
            depth = 0
            in_str = False
            esc = False
            j = i
            while j < n:
                c = text[j]
                if in_str:
                    if esc:
                        esc = False
                    elif c == "\\":
                        esc = True
                    elif c == '"':
                        in_str = False
                else:
                    if c == '"':
                        in_str = True
                    elif c == "{":
                        depth += 1
                    elif c == "}":
                        depth -= 1
                        if depth == 0:
                            yield text[i : j + 1]
                            break
                j += 1
            i = j + 1
        else:
            i += 1


def find_json(text: str, keys: List[str]) -> Optional[dict]:
    """返回第一个能解析且包含任一指定 key 的 JSON 对象。"""
    for cand in _iter_balanced_json(text or ""):
        for strict in (True, False):
            try:
                obj = json.loads(cand, strict=strict)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and any(k in obj for k in keys):
                return obj
            break
    return None


def find_json_with_key(text: str, key: str) -> Optional[dict]:
    """兵容写法：返回第一个能解析且包含指定单个 key 的 JSON 对象。"""
    return find_json(text, [key])


def _iter_json_values(text: str) -> Iterator[object]:
    """依次解析回复中的 JSON 对象或数组。

    一些模型会把动作直接输出为顶层数组；另一些会使用 ``action/file/command``
    等近义键。协议执行层应做兼容，而不是为纯格式差异再调用一次转换模型。
    """
    decoder = json.JSONDecoder(strict=False)
    text = text or ""
    i = 0
    n = len(text)
    while i < n:
        ch = text[i]
        if ch not in "[{":
            i += 1
            continue
        try:
            value, end = decoder.raw_decode(text[i:])
        except json.JSONDecodeError:
            i += 1
            continue
        yield value
        # 跳过整个已解析 JSON，避免把同一对象内部的嵌套 dict 重复当成动作。
        i += max(end, 1)


_ACTION_ALIASES = {
    "write": "write_file", "writefile": "write_file", "edit_file": "write_file",
    "read": "read_file", "readfile": "read_file",
    "execute": "run", "execute_command": "run", "run_command": "run",
    "run_tests": "run", "run_test": "run", "test": "run", "shell": "run", "terminal": "run",
    "finish": "done", "finished": "done", "complete": "done", "completed": "done",
    "ready": "ready_to_write", "ready_to_write": "ready_to_write",
    "request": "request_context", "requestcontext": "request_context",
    "signature": "get_signature", "getsignature": "get_signature",
    "callers": "find_callers", "findcaller": "find_callers",
    "showtest": "show_test",
}


def normalize_action(action: dict) -> Optional[dict]:
    """把常见的协议近义写法归一化为 runner 的内部动作格式。"""
    if not isinstance(action, dict):
        return None
    # 兼容模型输出的“裸文件对象”：{"path":"a.py", "content":"..."}
    # 以及顶层数组里的一组裸文件对象。以前这类回复会落入 no_actions -> converter_empty。
    if not (action.get("type") or action.get("action")) and (action.get("path") or action.get("file")) and "content" in action:
        return {"type": "write_file", "path": action.get("path") or action.get("file"), "content": action.get("content", "")}
    out = dict(action)
    kind = out.get("type") or out.get("action")
    if not isinstance(kind, str):
        return None
    kind = _ACTION_ALIASES.get(kind.strip().lower(), kind.strip().lower())
    out["type"] = kind
    if "path" not in out and "file" in out:
        out["path"] = out["file"]
    if kind == "run" and "cmd" not in out:
        out["cmd"] = out.get("command", "")
    return out


def _compound_actions_from_obj(value: dict) -> List[dict]:
    """把弱模型常见的复合动作对象拆成基础动作。

    例：
    - {"action":"write", "files": {"a.py": "..."}}
    - {"action":"write_and_test", "files": {...}, "command":"pytest ..."}
    - {"writes": {"a.py": "..."}}
    """
    if not isinstance(value, dict):
        return []
    action_name = str(value.get("action") or value.get("type") or "").strip().lower()
    out: List[dict] = []

    def add_files(files) -> None:
        if isinstance(files, dict):
            for path, content in files.items():
                if isinstance(path, str) and isinstance(content, str):
                    out.append({"type": "write_file", "path": path, "content": content})
        elif isinstance(files, list):
            for item in files:
                if isinstance(item, dict):
                    path = item.get("path") or item.get("file")
                    if path:
                        out.append({"type": "write_file", "path": path, "content": item.get("content", "")})

    if action_name in {"write", "write_file", "write_files", "writefiles", "write_and_test"}:
        add_files(value.get("files"))
        add_files(value.get("writes"))
    elif "files" in value and isinstance(value.get("files"), (dict, list)):
        add_files(value.get("files"))
    elif "writes" in value and isinstance(value.get("writes"), (dict, list)):
        add_files(value.get("writes"))

    if out and (value.get("command") or value.get("cmd")):
        out.append({"type": "run", "cmd": value.get("command") or value.get("cmd")})
    if out and (value.get("done") is True or action_name == "write_and_test"):
        out.append({"type": "done", "summary": "done"})
    return out


def _normalize_tool_call_action(action: dict) -> List[dict]:
    """兼容模型误输出的“真实工具调用形状”。

    弱模型经常把协议误写成：
      {"function":"connections.computer.writeFiles", "args":{"files":[...]}}
    这里把它降级为本 runner 支持的 write_file/run 动作，避免再烧一次转换模型。
    """
    fn = str(action.get("function") or action.get("tool") or "").lower()
    args = action.get("args") if isinstance(action.get("args"), dict) else {}
    if not fn:
        return []
    if fn.endswith("writefiles") or fn.endswith("write_files"):
        files = args.get("files") if isinstance(args.get("files"), list) else []
        out = []
        for f in files:
            if isinstance(f, dict) and (f.get("path") or f.get("file")):
                out.append({"type": "write_file", "path": f.get("path") or f.get("file"),
                            "content": f.get("content", "")})
        return out
    if fn.endswith("writefile") or fn.endswith("write_file"):
        path = args.get("path") or args.get("file")
        if path:
            return [{"type": "write_file", "path": path, "content": args.get("content", "")}]
    if fn.endswith("readfiles") or fn.endswith("read_files"):
        files = args.get("files") if isinstance(args.get("files"), list) else []
        return [{"type": "read_file", "path": p} for p in files if isinstance(p, str)]
    if fn.endswith("readfile") or fn.endswith("read_file"):
        path = args.get("path") or args.get("file")
        if path:
            return [{"type": "read_file", "path": path}]
    if fn.endswith("terminal") or fn.endswith("run") or fn.endswith("runcommand") or fn.endswith("run_command") or fn.endswith("execute"):
        cmd = args.get("command") or args.get("cmd")
        if cmd:
            return [{"type": "run", "cmd": cmd}]
    return []


def parse_actions(text: str) -> List[dict]:
    """抽取并归一化动作；兼容对象、顶层数组、多个 JSON 块及常见字段别名。"""
    # 弱模型常在观察到“测试已过/文件已写入”后只回一个 done 或 All set。
    # 这类回复不值得再调用 converter；直接进入测试/审查闸门即可。
    low_text = (text or "").strip().lower().strip("` ")
    if low_text in {"done", "all set", "complete", "completed"}:
        return [{"type": "done", "summary": low_text}]
    if low_text in {"ready", "ready_to_write", "ready to write"}:
        return [{"type": "ready_to_write"}]

    chunks: List[dict] = []
    for value in _iter_json_values(text):
        raw = None
        if isinstance(value, dict) and isinstance(value.get("actions"), list):
            # 兼容 {"actions": [], "done": true}
            raw = list(value["actions"])
            if value.get("command") or value.get("cmd"):
                raw.append({"type": "run", "cmd": value.get("command") or value.get("cmd")})
            if value.get("done") is True and not raw:
                raw.append({"type": "done", "summary": "done"})
        elif isinstance(value, dict) and str(value.get("action") or value.get("type") or "").lower() in {"write_files", "writefiles", "write_and_test"}:
            raw = _compound_actions_from_obj(value)
        elif isinstance(value, dict) and isinstance(value.get("write_files"), list):
            raw = [{"type": "write_file", **x} for x in value["write_files"] if isinstance(x, dict)]
        elif isinstance(value, dict) and isinstance(value.get("writes"), list):
            # Grok 常用 {"writes": [{"path": ..., "content": ...}]}
            raw = [{"type": "write_file", **x} for x in value["writes"] if isinstance(x, dict)]
        elif isinstance(value, dict) and isinstance(value.get("writes"), dict):
            raw = _compound_actions_from_obj(value)
        elif isinstance(value, dict) and isinstance(value.get("files"), list):
            raw = [{"type": "write_file", **x} for x in value["files"] if isinstance(x, dict)]
            if value.get("done") is True:
                raw.append({"type": "done", "summary": str(value.get("status") or "done")})
        elif isinstance(value, dict) and isinstance(value.get("files"), dict):
            # Grok 等模型有时输出 {"files": {"path.py": "content"}}
            raw = _compound_actions_from_obj(value)
        elif isinstance(value, dict) and value.get("done") is True:
            raw = [{"type": "done", "summary": "done"}]
        elif isinstance(value, dict) and str(value.get("status") or "").strip().lower() in {"done", "complete", "completed", "passed"}:
            # 兼容 {"status":"done"}。不要为这种小差异再调 converter。
            raw = [{"type": "done", "summary": str(value.get("status"))}]
        elif isinstance(value, dict) and (value.get("path") or value.get("file")) and "content" in value:
            raw = [value]
        elif isinstance(value, dict) and (
            value.get("type") or value.get("action") or value.get("function") or value.get("tool")
        ):
            # 单个动作对象，例如 {"action":"done"} 或 {"function":"...writeFiles"}
            raw = _compound_actions_from_obj(value) or [value]
        elif isinstance(value, list) and any(isinstance(x, dict) for x in value):
            raw = value
        if raw is None:
            continue
        for item in raw:
            if not isinstance(item, dict):
                continue
            tool_actions = _normalize_tool_call_action(item)
            if tool_actions:
                chunks.extend(tool_actions)
                continue
            a = normalize_action(item)
            if a is not None:
                chunks.append(a)
    if chunks:
        return chunks

    # 最后一个极轻量兜底：模型用散文说“上一步测试已过/任务完成/done”，但没给 JSON。
    # 这不直接判最终成功，只是结束本轮 coding，随后仍会跑真实 pytest + reviewer。
    low = re.sub(r"\s+", " ", (text or "").strip().lower())
    done_markers = [
        "任务已完成", "任务完成", "测试全部通过", "测试已全部通过",
        "tests passed", "all tests passed", "pytest passed", "100% 通过",
    ]
    refusal_markers = [
        "无法", "不能", "没法", "没有工具", "没有可以", "只读", "手动", "自行粘贴",
        "can't", "cannot", "don't have", "do not have", "read-only", "copy", "paste",
    ]
    if (len(low) <= 1200 and any(m in low for m in done_markers)
            and not any(x in low for x in ["todo", "not done", "failed", "失败", "traceback"])
            and not any(x in low for x in refusal_markers)):
        return [{"type": "done", "summary": "done"}]
    return chunks


_SALVAGE_PATH_RE = re.compile(
    r"`([A-Za-z0-9_][\w./-]*\.(?:py|pyi|md|txt|json|toml|cfg|ini|ya?ml|sh|js|ts|tsx|html|css))`"
)
_SALVAGE_BAREPATH_RE = re.compile(
    r"(?m)^\s*#{0,6}\s*\*{0,2}([A-Za-z0-9_][\w./-]*/[\w./-]*\.(?:py|pyi|md|txt|json|toml|cfg|ini|ya?ml|sh|js|ts|tsx|html|css))\*{0,2}\s*:?\s*$"
)
_SALVAGE_FILE_LABEL_RE = re.compile(
    r"(?im)^\s*FILE\s*:\s*`?([A-Za-z0-9_][\w./-]*\.(?:py|pyi|md|txt|json|toml|cfg|ini|ya?ml|sh|js|ts|tsx|html|css))`?\s*$"
)
_SALVAGE_FENCE_RE = re.compile(r"```([^\n`]*)\n(.*?)```", re.DOTALL)
# 像 shell/终端命令的正文（如 "pytest -q tests/x.py"）不能当作文件内容落盘
_SHELL_LANGS = {"bash", "sh", "shell", "console", "shell-session", "shellsession", "zsh"}
_SHELL_CMD_RE = re.compile(
    r"^\s*(?:\$\s*|>\s*|PS>\s*)?(?:pytest|python3?|pip3?|cd|ls|cat|bash|sh|export|set|py)\b"
)


def _looks_like_shell(body: str) -> bool:
    """正文的每一非空行都像终端命令 -> 判定为 shell 块（不是文件）。
    要求“所有行”都匹配���避免误伤含偶尔 set(...) 等行的真实代码。"""
    lines = [ln for ln in body.strip().splitlines() if ln.strip()]
    return bool(lines) and all(_SHELL_CMD_RE.match(ln) for ln in lines)


_PY_DEF_RE = re.compile(r"(?m)^(?:async\s+def|def|class)\s+([A-Za-z_]\w*)")


def _py_top_level_defs(src: str) -> set:
    """抽取一个 .py 源码里的顶层 def/class 名字集合（用于覆盖回归检测）。"""
    return set(_PY_DEF_RE.findall(src or ""))


def salvage_file_blocks(text: str) -> List[dict]:
    """兑底解析：当模型不按 JSON 动作协���、而是用 markdown 代码块交付文件时，
    从“路径标注 + 代码块”里抢救出 write_file 动作。

    只抢救紧挨在文件路径标注（反引号包裹的 `a/b.py`，或独占一行的路径标题）之后的代码块，
    以避免把示例/说明性代码块误当成文件。返回 write_file 动作列表（可能为空）。"""
    results: List[dict] = []
    index: dict = {}
    for m in _SALVAGE_FENCE_RE.finditer(text):
        lang = (m.group(1) or "").strip().lower()
        body = m.group(2)
        # 1) 明确的 shell 代码块、或正文整体就是终端命令 -> 绝不当文件（根因修复：
        #    弱模型常在结尾写“然后运行：```bash pytest -q tests/x.py```”，
        #    旧逻辑会按最近路径把它覆盖成测试文件内容，导致 pytest 退出码 2）
        if lang in _SHELL_LANGS or _looks_like_shell(body):
            continue
        # 有些模型把“目标文件：`path.py`”与代码块之间塞进一段说明，200 字窗口不够，
        # 会只抢救到测试文件或完全漏救；适当扩大窗口，仍取最靠近代码块的路径。
        window = text[max(0, m.start() - 800):m.start()]
        # 从所有支持的路径标注中取离代码块最近的一个。不能用 A or B：首选 FILE
        # 标签若与更早的反引号示例同时存在，旧写法会误取示例路径。
        located = []
        for rx in (_SALVAGE_PATH_RE, _SALVAGE_BAREPATH_RE, _SALVAGE_FILE_LABEL_RE):
            for pm in rx.finditer(window):
                located.append((pm.end(), pm.group(1)))
        cands = [max(located)[1]] if located else []
        # 也兼容把路径写在代码块第一行的常见交付：# src/x.py
        if not cands:
            inner = re.match(r"\s*(?:#|//|;|--)\s*([A-Za-z0-9_][\w./-]*\.(?:py|pyi|md|txt|json|toml|cfg|ini|ya?ml|sh|js|ts|tsx|html|css))\s*$",
                             body.splitlines()[0] if body.splitlines() else "")
            if inner:
                cands = [inner.group(1)]
        if not cands:
            continue
        path = cands[-1].strip()  # 取最靠近代码块的那个路径
        if path in index:
            # 2) 同一文件多次出现：只保留“更实”（更长）的那份，避免结尾的碎片/示例块
            #    覆盖掉前面正确的完整文件
            if len(body) > len(index[path]["content"]):
                index[path]["content"] = body
        else:
            act = {"type": "write_file", "path": path, "content": body}
            index[path] = act
            results.append(act)
    return results


def extract_verdict(text: str) -> Optional[dict]:
    """Reviewer 裁决：抽取含 approved 字段的 json。"""
    return find_json(text, ["approved"])


@dataclass
class ActionResult:
    ok: bool
    observation: str
    done: bool = False
    summary: str = ""
    messages: Optional[List[dict]] = None


class Workspace:
    """共享沙盒目录（黑板）：所有 agent 读写同一个项目目录。"""

    def __init__(self, root: str, run_timeout: int = 120):
        self.root = os.path.abspath(root)
        os.makedirs(self.root, exist_ok=True)
        self.run_timeout = run_timeout

    def _safe(self, path: str) -> str:
        full = os.path.abspath(os.path.join(self.root, path))
        if os.path.commonpath([self.root, full]) != self.root:
            raise ValueError(f"path escapes workspace: {path}")
        return full

    def write_file(self, path: str, content: str, allow_remove_defs: bool = False) -> str:
        full = self._safe(path)
        # 跨任务/截断覆盖守卫：若正在覆盖一个已存在的 .py 文件，而新内容删掉了原有的
        # 顶层 def/class（弱模型常见：截断输出、或某任务的 coder 越界重写别人已完成的
        # 文件却只吐半份），则拒绝写入并把原因回灌，避免像 T3 的 coder 把只剩
        # validate_date 的半个 models.py 覆盖掉整份、丢失 Transaction 导致 T1 成果被毁。
        if path.endswith((".py", ".pyi")) and os.path.exists(full):
            try:
                with open(full, "r", encoding="utf-8", errors="replace") as f:
                    old = f.read()
                lost = _py_top_level_defs(old) - _py_top_level_defs(content)
                if allow_remove_defs:
                    # 任务可修复误写的目标文件，但不能静默删掉已经存在的测试用例。
                    lost = {n for n in lost if n.startswith("test_") or n.startswith("Test")}
                if lost:
                    return (f"[拒绝写入] {path}：新内容删除了原有顶层定义 {sorted(lost)}"
                            f"（疑似截断输出或越界覆盖已完成文件）。请输出该文件的完整内容"
                            f"并保留所有既有定义；若本任务不应改动该文件，请不要写它。")
            except OSError:
                pass
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(content)
        return f"wrote {path} ({len(content)} bytes)"

    def read_file(self, path: str, max_bytes: int = 20000) -> str:
        full = self._safe(path)
        if not os.path.exists(full):
            return f"[not found] {path}"
        with open(full, "r", encoding="utf-8", errors="replace") as f:
            data = f.read(max_bytes)
        return data

    def snapshot(self, paths):
        """P2：对给定相对路径拍快照，返回 {path: content|None}（None=当前不存在）。"""
        snap = {}
        for p in paths:
            full = self._safe(p)
            if os.path.exists(full):
                with open(full, "r", encoding="utf-8", errors="replace") as f:
                    snap[p] = f.read()
            else:
                snap[p] = None
        return snap

    def restore(self, snap):
        """P2：把 snapshot 的内容写回；None 表示删除该文件（回到打补丁前）。"""
        for p, content in (snap or {}).items():
            full = self._safe(p)
            if content is None:
                if os.path.exists(full):
                    os.remove(full)
                continue
            d = os.path.dirname(full)
            if d:
                os.makedirs(d, exist_ok=True)
            with open(full, "w", encoding="utf-8") as f:
                f.write(content)

    def debug_dump(self, name: str, content: str) -> str:
        """把模型原始回复落盘到 .debug/ ，便于排查解析失败。返回相对路径。"""
        rel = os.path.join(".debug", name)
        full = self._safe(rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w", encoding="utf-8") as f:
            f.write(content or "")
        return rel

    def append_debug(self, name: str, text: str) -> str:
        """追加写入 .debug/ 下的文件（用于 transcript.jsonl 这种流式日志）。返回相对路径。"""
        rel = os.path.join(".debug", name)
        full = self._safe(rel)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "a", encoding="utf-8") as f:
            f.write(text)
        return rel

    def append_file(self, path: str, text: str) -> str:
        """追加写入��作区根目录下的文件（如 transcript.jsonl，与 project.json 同级）。"""
        full = self._safe(path)
        d = os.path.dirname(full)
        if d:
            os.makedirs(d, exist_ok=True)
        with open(full, "a", encoding="utf-8") as f:
            f.write(text)
        return path

    def _kill_tree(self, proc) -> None:
        """强杀整个进程树，避免子进程/孙进程残留继续吃内存与 CPU。"""
        try:
            if os.name == "nt":
                subprocess.run(f"taskkill /F /T /PID {proc.pid}", shell=True,
                               capture_output=True, timeout=10)
            else:
                try:
                    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass
        except Exception:
            pass
        finally:
            try:
                proc.kill()
            except Exception:
                pass

    def _tree_rss(self, proc) -> int:
        """进程树常驻内存字节数（best-effort，无 psutil 时返回 0，不阻断主流程）。"""
        if psutil is None:
            return 0
        try:
            root = psutil.Process(proc.pid)
            procs = [root] + root.children(recursive=True)
            total = 0
            for pr in procs:
                try:
                    total += pr.memory_info().rss
                except Exception:
                    pass
            return total
        except Exception:
            return 0

    def _tree_cpu_percent(self, proc, cache: dict) -> float:
        """进程树 CPU% 合计（best-effort）。多核/多进程合计可超过 100，无 psutil 时返回 0。

        关键：psutil.Process.cpu_percent(interval=None) 是增量测量，用「本次调用」与
        「上一次在**同一个 Process 实例**上调用」之间的 CPU time / 墙钟 差计算；对某个对象
        的首次调用必然返回 0.0。因此必须按 pid 缓存并**复用同一批 Process 对象**——绝不能
        每轮新建对象（旧实现每轮 psutil.Process(...) + children() 都是全新对象，导致每次都是
        “首次调用”恒返回 0，CPU 熔断永远不触发）。"""
        if psutil is None:
            return 0.0
        try:
            if proc.pid not in cache:
                cache[proc.pid] = psutil.Process(proc.pid)
            # children() 每轮仍返回新对象，只用它来发现 pid，测量一律走缓存里的老对象
            procs = [cache[proc.pid]] + cache[proc.pid].children(recursive=True)
        except Exception:
            return 0.0
        total = 0.0
        alive = {proc.pid}
        for pr in procs:
            try:
                pid = pr.pid
                alive.add(pid)
                if pid not in cache:
                    # 新出现的子进程：缓存该对象并 prime 一次，本轮不计入
                    cache[pid] = pr
                    pr.cpu_percent(None)
                    continue
                total += float(cache[pid].cpu_percent(None) or 0.0)
            except Exception:
                pass
        # 丢掉已退出的子进程对象，避免缓存无限涨（根进程始终保留）
        for pid in [p for p in cache if p not in alive]:
            cache.pop(pid, None)
        return total

    def run(self, cmd: str) -> tuple[int, str]:
        exe = f'"{sys.executable}"'
        original = cmd
        stripped = cmd.lstrip()
        if (m := re.match(r"pytest\b", stripped)):
            cmd = f"{exe} -m pytest" + stripped[m.end():]
        elif (m := re.match(r"pip3?\b", stripped)):
            cmd = f"{exe} -m pip" + stripped[m.end():]
        elif (m := re.match(r"python3?\b", stripped)):
            cmd = exe + stripped[m.end():]
        print(f"  [run] {original.strip()}", flush=True)

        # 内存/CPU 安全：stdout/stderr 仍进内存（不写磁盘临时文件），但有硬上限；
        # 后台线程增量读取 PIPE，主循环轮询：输出体积 / 进程树 RSS / CPU 持续高占用 /
        # 墙钟超时，任一命中即强杀进程树。不降低并行度。
        # 环境变量：
        #   N2A_RUN_OUTPUT_CAP_MB   默认 16    输出缓冲上限(MB)，超限杀
        #   N2A_RUN_MEM_CAP_MB      默认 1536  进程树 RSS 上限(MB)，需 psutil
        #   N2A_RUN_CPU_LIMIT_PCT   默认 60    进程树 CPU% 合计阈值（可>100 若多核）
        #   N2A_RUN_CPU_SUSTAIN_SEC 默认 30    CPU 持续超限多久才杀（防短刺误杀）
        #   N2A_RUN_CPU_KILL=0               关闭 CPU 熔断
        cap_out = int(os.environ.get("N2A_RUN_OUTPUT_CAP_MB", "16")) * 1024 * 1024
        cap_mem = int(os.environ.get("N2A_RUN_MEM_CAP_MB", "1536")) * 1024 * 1024
        cpu_limit = float(os.environ.get("N2A_RUN_CPU_LIMIT_PCT", "60"))
        cpu_sustain = float(os.environ.get("N2A_RUN_CPU_SUSTAIN_SEC", "30"))
        cpu_kill = os.environ.get("N2A_RUN_CPU_KILL", "1").lower() not in {"0", "false", "no"}
        poll = 0.2

        buf = bytearray()
        buf_lock = threading.Lock()
        overflow = threading.Event()

        def _reader(stream):
            try:
                while True:
                    chunk = stream.read(8192)
                    if not chunk:
                        break
                    with buf_lock:
                        if len(buf) < cap_out:
                            need = cap_out - len(buf)
                            if len(chunk) <= need:
                                buf.extend(chunk)
                            else:
                                buf.extend(chunk[:need])
                                overflow.set()
                        else:
                            overflow.set()
                    if overflow.is_set():
                        # 已超上限：继续把管道排空，避免子进程堵在 write 上，但不再扩 buf
                        try:
                            while stream.read(65536):
                                pass
                        except Exception:
                            pass
                        break
            except Exception:
                pass

        kill_reason = ""
        proc = None
        try:
            kw = dict(
                shell=True, cwd=self.root,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                bufsize=0,
            )
            if os.name == "nt":
                kw["creationflags"] = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                kw["start_new_session"] = True
            proc = subprocess.Popen(cmd, **kw)
            t_reader = threading.Thread(
                target=_reader, args=(proc.stdout,), name="n2a-run-reader", daemon=True,
            )
            t_reader.start()

            t0 = time.time()
            cpu_cache: dict = {}
            cpu_high_since = None  # 首次持续超限的时刻；掉下去则清零
            # 先 prime 一次 CPU 采样（首次调用返回 0，需忽略）
            self._tree_cpu_percent(proc, cpu_cache)

            while proc.poll() is None:
                now = time.time()
                if now - t0 > self.run_timeout:
                    kill_reason = (f"[timeout after {self.run_timeout}s] "
                                   f"进程疑似死循环/卡死，已强制杀死进程树。{original.strip()}")
                    self._kill_tree(proc)
                    break

                if overflow.is_set():
                    kill_reason = (f"[output>{cap_out // 1024 // 1024}MB] "
                                   f"进程输出爆炸（疑似��息爆炸/狂打日志），已强制杀死进程树。"
                                   f"{original.strip()}")
                    self._kill_tree(proc)
                    break

                rss = self._tree_rss(proc)
                if rss and rss > cap_mem:
                    kill_reason = (f"[rss>{cap_mem // 1024 // 1024}MB] "
                                   f"进程内存爆炸，已强制杀死进程树。{original.strip()}")
                    self._kill_tree(proc)
                    break

                if cpu_kill and psutil is not None and cpu_limit > 0 and cpu_sustain > 0:
                    cpu = self._tree_cpu_percent(proc, cpu_cache)
                    if cpu >= cpu_limit:
                        if cpu_high_since is None:
                            cpu_high_since = now
                        elif now - cpu_high_since >= cpu_sustain:
                            kill_reason = (
                                f"[cpu>={cpu_limit:g}% for {cpu_sustain:g}s] "
                                f"进程 CPU 持续飙高（疑似死循环），已强制杀死进程树。"
                                f"last_cpu={cpu:.1f}% {original.strip()}"
                            )
                            self._kill_tree(proc)
                            break
                    else:
                        cpu_high_since = None

                time.sleep(poll)

            try:
                proc.wait(timeout=5)
            except Exception:
                self._kill_tree(proc)
            # 等 reader 把残留排完（短等）
            t_reader.join(timeout=2.0)

            # 子进程可能在主循环下一次 poll 前就自己退出：若期间已触发输出上限，
            # 仍按熔断处理（不能返回 rc=0 把输出爆炸当成成功）。
            if not kill_reason and overflow.is_set():
                kill_reason = (f"[output>{cap_out // 1024 // 1024}MB] "
                               f"进程输出爆炸（疑似消息爆炸/狂打日志），已强制杀死进程树。"
                               f"{original.strip()}")
                if proc.poll() is None:
                    self._kill_tree(proc)

            with buf_lock:
                raw = bytes(buf)
            try:
                tail = raw.decode("utf-8", errors="replace")
            except Exception:
                tail = ""
            rc = proc.returncode if proc.returncode is not None else 124
            if kill_reason:
                return 124, kill_reason + "\n---output tail---\n" + tail[-4000:]
            return rc, tail[-8000:]
        finally:
            if proc is not None and proc.stdout is not None:
                try:
                    proc.stdout.close()
                except Exception:
                    pass

    def repo_map(self, max_files: int = 200) -> str:
        """文件清单 + 大小（不含内容），用于上下文按需加载，避免把整个仓塞进 prompt。"""
        lines = []
        for dirpath, dirs, files in os.walk(self.root):
            # 排除非项目产物目录：.debug 里是模型回复日志（文件名含任务id），切不可
            # 泄入给模型看的“仓库清单”，否则会无界增长并污染上下文。
            dirs[:] = [d for d in dirs if d not in ("__pycache__", ".git", ".pytest_cache", ".debug", ".n2a_shadow", ".n2a")]
            for name in sorted(files):
                # 编排产物（任务板/审计日志）不属于项目代码，不该出现在给模型看的仓库清单里
                if name in ("project.json", "transcript.jsonl"):
                    continue
                full = os.path.join(dirpath, name)
                rel = os.path.relpath(full, self.root)
                try:
                    size = os.path.getsize(full)
                except OSError:
                    size = 0
                lines.append(f"  {rel} ({size}B)")
                if len(lines) >= max_files:
                    return "\n".join(lines) + "\n  ...(truncated)"
        return "\n".join(lines) if lines else "  (empty)"


_SHADOW_SKIP_DIRS = {"__pycache__", ".git", ".pytest_cache", ".debug", ".n2a_shadow", ".n2a"}
_SHADOW_SKIP_FILES = {"project.json", "project.json.tmp", "transcript.jsonl", "RUN_METRICS.json", "RUN_METRICS.md", "failure_dump.jsonl"}
# Framework governance artifacts are derived from durable ProjectState and can be
# regenerated deterministically on the control workspace.  Treating them as
# ordinary shadow files caused false merge conflicts under parallel runs
# (INTERFACES.md and generated structural contract tests racing between tasks).
_GOVERNANCE_SHADOW_FILES = {"INTERFACES.md", "CONTRACTS.md", "CONTRACTS.json", "CONTRACT_TEST_GOVERNANCE.md"}

def is_governance_shadow_path(path: str) -> bool:
    rel = (path or "").replace("\\", "/").lstrip("./")
    base = rel.rsplit("/", 1)[-1]
    return rel in _GOVERNANCE_SHADOW_FILES or (rel.startswith("tests/contract/") and base.startswith("test_contract_"))


def _iter_project_files(root: str):
    root = os.path.abspath(root)
    for dirpath, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if d not in _SHADOW_SKIP_DIRS]
        for name in sorted(files):
            if name in _SHADOW_SKIP_FILES:
                continue
            full = os.path.join(dirpath, name)
            rel = os.path.relpath(full, root).replace("\\", "/")
            yield rel, full


def _file_sha1(path: str) -> str:
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def workspace_file_hashes(ws: Workspace) -> dict:
    """Return {relpath: sha1} for project files visible to a task shadow."""
    out = {}
    for rel, full in _iter_project_files(ws.root):
        try:
            out[rel] = _file_sha1(full)
        except OSError:
            pass
    return out


def create_shadow_workspace(src_ws: Workspace, shadow_root: str, *, clean: bool = True) -> Workspace:
    """Create a deterministic task shadow copy of the project workspace.

    Control-plane artifacts (.debug, project.json, transcript/RUN_METRICS, and
    prior shadows) are intentionally excluded so models/tests see only project
    files plus durable docs such as CONTRACTS.md / INTERFACES.md.
    """
    shadow_root = os.path.abspath(shadow_root)
    if clean and os.path.exists(shadow_root):
        shutil.rmtree(shadow_root, ignore_errors=True)
    os.makedirs(shadow_root, exist_ok=True)
    for rel, full in _iter_project_files(src_ws.root):
        dst = os.path.join(shadow_root, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(full, dst)
    return Workspace(shadow_root, run_timeout=getattr(src_ws, "run_timeout", 120))


def changed_files_since(ws: Workspace, base_hashes: dict) -> list:
    """Return files changed/created/deleted in ws compared with base_hashes."""
    cur = workspace_file_hashes(ws)
    files = set(base_hashes or {}) | set(cur)
    return sorted(p for p in files if (base_hashes or {}).get(p) != cur.get(p))


def merge_shadow_workspace(shadow_ws: Workspace, main_ws: Workspace, base_hashes: dict,
                           *, allowed_paths=None) -> dict:
    """Merge project-file changes from shadow into main with conflict checks.

    A file is safe to merge when the main workspace still has the same sha1 it
    had when the shadow was forked.  This prevents concurrent task commits from
    overwriting one another.  Deletions are supported for allowed changed files.
    """
    allowed = {p.replace("\\", "/") for p in (allowed_paths or []) if p} if allowed_paths is not None else None
    cur_main = workspace_file_hashes(main_ws)
    cur_shadow = workspace_file_hashes(shadow_ws)
    candidates = sorted((set(base_hashes or {}) | set(cur_shadow)) - set(_SHADOW_SKIP_FILES))
    merged, conflicts, skipped = [], [], []
    artifacts = []
    for rel in candidates:
        if (base_hashes or {}).get(rel) == cur_shadow.get(rel):
            continue
        if is_governance_shadow_path(rel):
            # Do not let deterministic, globally regenerated governance artifacts
            # fail a task merge.  The orchestrator regenerates them from
            # ProjectState on the main workspace after the business-file merge.
            skipped.append(rel)
            artifacts.append({
                "path": rel,
                "status": "governance_skipped",
                "base_hash": (base_hashes or {}).get(rel, ""),
                "main_hash": cur_main.get(rel, ""),
                "shadow_hash": cur_shadow.get(rel, ""),
            })
            continue
        if allowed is not None and rel not in allowed:
            skipped.append(rel)
            continue
        if cur_main.get(rel) != (base_hashes or {}).get(rel):
            conflicts.append(rel)
            artifacts.append({
                "path": rel,
                "status": "conflict",
                "base_hash": (base_hashes or {}).get(rel, ""),
                "main_hash": cur_main.get(rel, ""),
                "shadow_hash": cur_shadow.get(rel, ""),
            })
            continue
        src = os.path.join(shadow_ws.root, rel)
        dst = os.path.join(main_ws.root, rel)
        if rel not in cur_shadow:
            if os.path.exists(dst):
                os.remove(dst)
            merged.append(rel)
            artifacts.append({
                "path": rel,
                "status": "deleted",
                "base_hash": (base_hashes or {}).get(rel, ""),
                "main_before_hash": cur_main.get(rel, ""),
                "after_hash": "",
            })
            continue
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        shutil.copy2(src, dst)
        merged.append(rel)
        artifacts.append({
            "path": rel,
            "status": "merged",
            "base_hash": (base_hashes or {}).get(rel, ""),
            "main_before_hash": cur_main.get(rel, ""),
            "after_hash": cur_shadow.get(rel, ""),
        })
    return {"ok": not conflicts, "merged": merged, "conflicts": conflicts,
            "skipped": skipped, "artifacts": artifacts}


def execute_actions(ws: Workspace, actions: List[dict], allowed_write_paths: Optional[set[str]] = None) -> ActionResult:
    """顺序执行一批动作，汇总 observation。遇到 done 则停。"""
    obs: List[str] = []
    outbox: List[dict] = []
    failed = False
    allowed_norm = {
        os.path.normcase(os.path.normpath(p)) for p in (allowed_write_paths or set())
    }
    for act in actions:
        t = act.get("type")
        try:
            if t == "write_file":
                path = act["path"]
                result = ws.write_file(path, act.get("content", ""),
                                       allow_remove_defs=(
                                           os.path.normcase(os.path.normpath(path)) in allowed_norm
                                       ))
                obs.append(result)
                failed = failed or result.startswith("[拒绝写入]")
            elif t == "read_file":
                obs.append(f"--- {act['path']} ---\n" + ws.read_file(act["path"]))
            elif t == "run":
                code, out = ws.run(act["cmd"])
                obs.append(f"$ {act['cmd']}\n[exit={code}]\n{out}")
                failed = failed or code != 0
            elif t == "message":
                outbox.append({"to": act.get("to", ""), "text": act.get("text", "")})
                obs.append(f"[message->{act.get('to','')}] queued")
            elif t == "done":
                # 写入被守卫拒绝或模型自己请求的测试失败时，不能让同批次的 done
                # 掩盖错误；把 observation 回灌，要求下一步修复。
                return ActionResult(not failed, "\n\n".join(obs), done=not failed,
                                    summary=act.get("summary", ""), messages=outbox)
            else:
                obs.append(f"[unknown action] {t}")
        except Exception as e:  # 单个动作出错不中断整批，回灌错误让 agent 自愈
            obs.append(f"[error in {t}] {e}")
            failed = True
    return ActionResult(not failed, "\n\n".join(obs), done=False, messages=outbox)



# ---------------------------------------------------------------------------
# EXPLORE / Pull protocol (read-only, bounded text function calling)
# ---------------------------------------------------------------------------
# These helpers implement the controlled JSON actions used before WRITE.  The
# Coder may pull more evidence, but cannot write files or run commands here.
# All returned content comes from the workspace or from the closed candidate menu
# built by context_index.py.

_EXPLORE_ALLOWED = {"read_file", "grep", "get_signature", "find_callers", "show_test", "request_context", "ready_to_write"}
_EXPLORE_DENIED = {"write_file", "run", "message", "done"}


def _explore_menu_map(menu) -> dict:
    return {m.get("id"): m for m in (menu or []) if isinstance(m, dict) and m.get("id")}


def _iter_workspace_files(ws: Workspace, roots=None, limit: int = 500):
    roots = roots or ["."]
    seen = set()
    skip_dirs = {".git", "__pycache__", ".debug", ".pytest_cache", "node_modules", ".venv", "venv"}
    for root in roots:
        root = str(root or ".").strip().replace("\\", "/")
        try:
            base = ws._safe(root)
        except Exception:
            continue
        if os.path.isfile(base):
            rel = os.path.relpath(base, ws.root).replace("\\", "/")
            if rel not in seen:
                seen.add(rel)
                yield rel
            continue
        if not os.path.isdir(base):
            continue
        for dirpath, dirs, files in os.walk(base):
            dirs[:] = [d for d in dirs if d not in skip_dirs]
            for name in sorted(files):
                rel = os.path.relpath(os.path.join(dirpath, name), ws.root).replace("\\", "/")
                if rel in seen:
                    continue
                seen.add(rel)
                yield rel
                if len(seen) >= limit:
                    return


def _explore_grep(ws: Workspace, query: str, paths=None, limit: int = 40) -> str:
    query = str(query or "")
    if not query:
        return "[grep] missing query"
    if isinstance(paths, str):
        roots = [paths]
    else:
        roots = list(paths or ["."])
    out = []
    try:
        rx = re.compile(query)
    except re.error:
        rx = None
    for rel in _iter_workspace_files(ws, roots, limit=500):
        if not rel.endswith((".py", ".pyi", ".md", ".txt", ".json", ".toml", ".yaml", ".yml", ".ini", ".cfg")):
            continue
        try:
            body = ws.read_file(rel, max_bytes=120000)
        except Exception:
            continue
        for i, line in enumerate((body or "").splitlines(), 1):
            hit = (query in line) or (bool(rx.search(line)) if rx is not None else False)
            if hit:
                out.append(f"{rel}:{i}: {line.strip()[:220]}")
                if len(out) >= int(limit or 40):
                    return "\n".join(out)
    return "\n".join(out) if out else "[grep] no matches"


def _explore_get_signature(ws: Workspace, symbol: str = "", path: str = "", menu=None) -> str:
    import context_index as CI
    symbol = str(symbol or "").strip()
    path = str(path or "").strip()
    if path:
        sigs = CI.extract_signatures(ws.read_file(path, max_bytes=120000))
        if symbol:
            sigs = [s for s in sigs if symbol in s]
        return "\n".join(sigs) or f"[get_signature] no signature in {path}"
    # First try menu payloads so request remains closed over indexed candidates.
    for m in menu or []:
        if m.get("kind") in {"dep_signature", "own_signature", "traceback_signature", "frozen_interface"}:
            payload = m.get("payload") or m.get("body") or ""
            if symbol and symbol not in payload:
                continue
            if payload:
                return payload
    if not symbol:
        return "[get_signature] missing symbol or path"
    chunks = []
    for rel in _iter_workspace_files(ws, ["."], limit=500):
        if not rel.endswith((".py", ".pyi")):
            continue
        sigs = [s for s in CI.extract_signatures(ws.read_file(rel, max_bytes=120000)) if symbol in s]
        if sigs:
            chunks.append(f"--- {rel} ---\n" + "\n".join(sigs))
            if len(chunks) >= 8:
                break
    return "\n\n".join(chunks) or f"[get_signature] no signature for {symbol}"


def _explore_show_test(ws: Workspace, nodeid: str, menu=None) -> str:
    import context_index as CI
    nodeid = str(nodeid or "").strip()
    if not nodeid:
        return "[show_test] missing nodeid"
    path = nodeid.split("::", 1)[0].replace("\\", "/")
    try:
        src = ws.read_file(path, max_bytes=120000)
    except Exception as e:
        return f"[show_test] {e}"
    name = nodeid.split("::")[-1].split("[", 1)[0] if "::" in nodeid else ""
    seg = CI.extract_test_function(src, name) if name else ""
    return f"--- {nodeid} ---\n" + (seg or src[:8000])


def execute_explore_action(ws: Workspace, action: dict, menu=None) -> ActionResult:
    """Execute one EXPLORE action.  This is read-only by construction.

    Returns ActionResult(done=True) only for ready_to_write.  Denied or malformed
    actions are ok=False so orchestrator can feed the observation back without
    mutating workspace state.
    """
    a = normalize_action(action or {}) or {}
    t = a.get("type")
    if t in _EXPLORE_DENIED:
        return ActionResult(False, f"[explore-denied] {t} is forbidden in EXPLORE; only read-only pull actions are allowed")
    if t not in _EXPLORE_ALLOWED:
        return ActionResult(False, f"[explore-denied] unknown or disallowed action: {t}")
    try:
        if t == "ready_to_write":
            return ActionResult(True, "[explore] ready_to_write", done=True)
        if t == "read_file":
            path = a.get("path") or a.get("file")
            if not path:
                return ActionResult(False, "[read_file] missing path")
            return ActionResult(True, f"--- {path} ---\n" + ws.read_file(path, max_bytes=int(a.get("max_bytes") or 20000)))
        if t == "grep":
            return ActionResult(True, _explore_grep(ws, a.get("query") or a.get("pattern") or "", a.get("paths") or a.get("path") or ["."], limit=int(a.get("limit") or 40)))
        if t == "get_signature":
            return ActionResult(True, _explore_get_signature(ws, a.get("symbol") or a.get("name") or "", a.get("path") or "", menu=menu))
        if t == "find_callers":
            import context_index as CI
            sym = a.get("symbol") or a.get("name") or ""
            callers = CI.find_callers(ws, str(sym), limit=int(a.get("limit") or 8))
            body = "\n".join(f"{p}:{n}: {txt}" for p, n, txt in callers) or f"[find_callers] no callers for {sym}"
            return ActionResult(True, body)
        if t == "show_test":
            return ActionResult(True, _explore_show_test(ws, a.get("nodeid") or a.get("test") or "", menu=menu))
        if t == "request_context":
            ids = a.get("ids") or a.get("id") or []
            if isinstance(ids, str):
                ids = [ids]
            by_id = _explore_menu_map(menu)
            parts, missing = [], []
            for cid in ids:
                m = by_id.get(cid)
                if not m:
                    missing.append(str(cid))
                    continue
                body = m.get("payload") or m.get("body") or ""
                parts.append(f"[context {cid} · {m.get('kind','')}] {m.get('title','')}\n{body}")
            obs = "\n\n".join(parts) if parts else "[request_context] no context returned"
            if missing:
                obs += "\n[request_context] ignored unknown ids: " + ", ".join(missing)
            return ActionResult(True, obs)
    except Exception as e:
        return ActionResult(False, f"[error in explore:{t}] {e}")
    return ActionResult(False, f"[explore-denied] unsupported action: {t}")


def execute_explore_actions(ws: Workspace, actions: List[dict], menu=None) -> ActionResult:
    """Execute at most one EXPLORE action per round (protocol rule)."""
    if not actions:
        return ActionResult(False, "[explore] no JSON action found")
    if len(actions) > 1:
        return ActionResult(False, "[explore-denied] exactly one JSON action is allowed per EXPLORE round")
    return execute_explore_action(ws, actions[0], menu=menu)
