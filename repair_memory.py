"""
v11 代码正确性（logic_own）攻坚：确定性的高信号返工上下文。

两件事，全程鲁棒、只增、零额外 LLM 调用：
  1) 断言证据（extract_assertion_evidence）：从失败输出里抽 pytest 的
     expected vs actual —— 失败 assert 源行（`>` 行）+ 断言明细（`E` 行）。
     这是 logic_own / 契约类失败最关键、却最容易被地板淹没的信号，置顶给 Coder。
  2) 历次失败记忆（record_failed_attempt / render_repair_history）：把本任务每次
     失败的 kind / 失败用例 / 断言摘要落到 task.repair_notes，返工时回灌
     “你已经这样试过且仍失败，请换根因假设 / 换实现策略，勿重复同一改法”。
     直接对治 logic_own 反复用同一种错法震荡的长尾。

本模块不依赖 orchestrator / project（只 duck-type 读写 task.repair_notes 与
task.attempts），便于 pytest-free 单测；任何解析异常一律降级为空串 / 不记录，
绝不影响主流程。
"""
from __future__ import annotations

import re

# pytest 断言明细行：整行 lstrip 后以 'E' 开头（E 后接空白或行尾）。
_E_PREFIX = re.compile(r'^E(\s|$)')
# 失败断言源行标记：pytest 短 traceback 用 '>' 指向失败那一行。
_GT_PREFIX = re.compile(r'^>(\s|$)')


def _norm(line: str) -> str:
    return (line or "").rstrip()


def extract_assertion_evidence(output: str, max_lines: int = 16,
                               max_chars: int = 1400) -> str:
    """抽 pytest 断言证据块（expected vs actual）。无则返回空串。

    只取 `>`（失败 assert 源行）与 `E`（断言明细/求值）两类行，保持原始顺序，
    去掉相邻重复，并对行数/字符数设上界（精准且有界，不比地板更慷慨）。
    """
    try:
        if not output:
            return ""
        picked: list = []
        prev = None
        for raw in output.splitlines():
            s = raw.strip()
            if not s:
                continue
            if _GT_PREFIX.match(s) or _E_PREFIX.match(s):
                # 跳过纯箭头行 '>' / 'E' 本身
                if s in (">", "E"):
                    continue
                if s == prev:
                    continue
                picked.append(s)
                prev = s
                if len(picked) >= max_lines:
                    break
        if not picked:
            return ""
        body = "\n".join(picked)
        if len(body) > max_chars:
            body = body[:max_chars] + "\n… (断言证据已截断)"
        header = ("[断言证据 expected vs actual —— 先据此定位真实数值差异，"
                  "再改实现；不要臆测]")
        return header + "\n" + body
    except Exception:
        return ""


def assertion_digest(output: str, max_len: int = 200) -> str:
    """从失败输出提取一行断言摘要，用于历次失败记忆去重/回放。无则空串。"""
    try:
        if not output:
            return ""
        # 优先取第一条含 assert 的 E 行；否则取第一条 E 行；否则第一条 `>` 行。
        e_lines, gt_lines = [], []
        for raw in output.splitlines():
            s = raw.strip()
            if _E_PREFIX.match(s) and s not in ("E",):
                e_lines.append(s)
            elif _GT_PREFIX.match(s) and s not in (">",):
                gt_lines.append(s)
        cand = ""
        for s in e_lines:
            if "assert" in s.lower():
                cand = s
                break
        if not cand and e_lines:
            cand = e_lines[0]
        if not cand and gt_lines:
            cand = gt_lines[0]
        cand = re.sub(r"\s+", " ", cand).strip()
        if len(cand) > max_len:
            cand = cand[:max_len] + "…"
        return cand
    except Exception:
        return ""


def record_failed_attempt(task, kind: str, output: str, nodeids=None,
                          max_notes: int = 6) -> None:
    """把一次失败的尝试记入 task.repair_notes（有界、去重）。异常降级为不记录。

    task 需可读写 .repair_notes（list）；.attempts 可选（用于标注第几次）。
    """
    try:
        notes = getattr(task, "repair_notes", None)
        if notes is None:
            notes = []
            try:
                task.repair_notes = notes
            except Exception:
                return
        nid = ""
        if nodeids:
            try:
                nid = str(nodeids[0]).split("::")[-1][:80]
            except Exception:
                nid = ""
        entry = {
            "attempt": int(getattr(task, "attempts", 0) or 0) + 1,
            "kind": (kind or "unknown"),
            "test": nid,
            "assertion": assertion_digest(output),
        }
        # 与上一条“同 kind 同断言”视为同一根因的重复失败：仅更新序号，不重复堆叠。
        if notes and notes[-1].get("kind") == entry["kind"] \
                and notes[-1].get("assertion") == entry["assertion"]:
            notes[-1]["attempt"] = entry["attempt"]
            notes[-1]["repeated"] = int(notes[-1].get("repeated", 1)) + 1
        else:
            notes.append(entry)
        if len(notes) > max_notes:
            del notes[: len(notes) - max_notes]
    except Exception:
        return


def render_repair_history(task, max_notes: int = 6, max_chars: int = 1200) -> str:
    """渲染历次失败记忆为“防重复”提示块。少于 1 条返回空串。"""
    try:
        notes = list(getattr(task, "repair_notes", None) or [])
        if len(notes) < 1:
            return ""
        lines = []
        for n in notes[-max_notes:]:
            seg = "· 第{}次 kind={}".format(n.get("attempt", "?"), n.get("kind", "?"))
            rep = int(n.get("repeated", 1) or 1)
            if rep > 1:
                seg += "（同一错法已重复{}次）".format(rep)
            if n.get("test"):
                seg += " 用例={}".format(n["test"])
            if n.get("assertion"):
                seg += " 断言={}".format(n["assertion"])
            lines.append(seg)
        body = "\n".join(lines)
        if len(body) > max_chars:
            body = body[:max_chars] + "\n… (历史已截断)"
        header = ("[历次失败尝试：本任务已失败 {} 次仍未通过 —— "
                  "请勿重复同一改法；换一个根因假设或实现策略，"
                  "并针对上面的断言证据做最小修复]").format(len(notes))
        return header + "\n" + body
    except Exception:
        return ""


def _digest_reviewer_feedback(feedback: str, max_len: int = 220) -> str:
    """把 reviewer 的编号 critique 压成一行去重摘要（取第一条要点/首句）。"""
    try:
        if not feedback:
            return ""
        import re as _re
        m = _re.search(r'(?m)^\s*1[\.\u3001\uff09\)]\s*(.+)$', feedback)
        if m:
            cand = m.group(1)
        else:
            lines = [ln for ln in feedback.strip().splitlines() if ln.strip()]
            cand = lines[0] if lines else feedback.strip()
        cand = _re.sub(r'\s+', ' ', cand).strip()
        return (cand[:max_len] + '\u2026') if len(cand) > max_len else cand
    except Exception:
        return ""


def record_reviewer_rejection(task, feedback: str, max_notes: int = 6) -> None:
    """把一次 reviewer 语义退回记入 task.repair_notes（有界、去重、计重复次数）。

    与 record_failed_attempt 互补：后者只覆盖 pytest 失败（有 E 行/断言），
    而 reviewer 在 exit==0 时基于复现推理的退回没有 pytest 断言，却是 T7/T7a
    这类从零构造大文件反复返工的主要信号源。不"记仇"就会每轮 step0 重来、
    重复同一错法。此函数让历次 reviewer 意见沉淀，供下轮 render_repair_history 回灌。
    """
    try:
        notes = getattr(task, "repair_notes", None)
        if notes is None:
            notes = []
            try:
                task.repair_notes = notes
            except Exception:
                return
        digest = _digest_reviewer_feedback(feedback)
        if not digest:
            return
        entry = {
            "attempt": int(getattr(task, "attempts", 0) or 0),
            "kind": "reviewer_reject",
            "test": "",
            "assertion": digest,
        }
        if notes and notes[-1].get("kind") == entry["kind"] \
                and notes[-1].get("assertion") == entry["assertion"]:
            notes[-1]["attempt"] = entry["attempt"]
            notes[-1]["repeated"] = int(notes[-1].get("repeated", 1) or 1) + 1
        else:
            notes.append(entry)
        if len(notes) > max_notes:
            del notes[: len(notes) - max_notes]
    except Exception:
        return
