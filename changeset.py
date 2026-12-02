"""P2：变更集（局部补丁）协议。

目标：修复步（step>=1）不再整文件重吐，而是只发 SEARCH/REPLACE 局部补丁，
直接缓解 T7 类大文件输出超时（context canceled）与全量重写导致的回归抖动。

约束：无 function call、纯文本协议、完全确定。apply_patch_text 是纯函数；
每段 SEARCH 必须在原文中逐字符恰好出现一次（0=未找到，>1=不唯一，均拒绝）。

文本协议（容忍 5~9 个标记字符）：
    PATCH: 相对路径
    <<<<<<< SEARCH
    需替换的原文（逐字符一致、且文件内唯一）
    =======
    替换后的新片段
    >>>>>>> REPLACE
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional, Tuple


@dataclass
class FilePatch:
    path: str
    edits: List[Tuple[str, str]] = field(default_factory=list)


@dataclass
class PatchResult:
    ok: bool
    applied: int = 0
    observation: str = ""
    reason: str = ""  # missing_file / apply_failed / write_rejected / parse_empty


# PATCH 头：行首（允许前导空白）PATCH: 路径
_HDR_RE = re.compile(r"(?im)^[ \t]*PATCH:[ \t]*(?P<path>\S.*?)[ \t]*$")
# SEARCH/REPLACE 块：容忍 5~9 个标记字符，DOTALL。
_EDIT_RE = re.compile(
    r"<{5,9}[ \t]*SEARCH[ \t]*\r?\n(?P<search>.*?)\r?\n={5,9}[ \t]*\r?\n"
    r"(?P<replace>.*?)\r?\n>{5,9}[ \t]*REPLACE",
    re.DOTALL,
)


def looks_like_patch(text: str) -> bool:
    """快速判断：同时含 PATCH 头与至少一个 SEARCH 标记才算补丁输出。"""
    if not text:
        return False
    return bool(_HDR_RE.search(text)) and bool(re.search(r"<{5,9}[ \t]*SEARCH", text))


def _strip_path(raw: str) -> str:
    p = (raw or "").strip().strip("`").strip().strip('"').strip("'").strip()
    return p


def parse_patches(text: str) -> List[FilePatch]:
    """把一段回复解析为若干 FilePatch。按 PATCH 头切分；无任何 edit 的头丢弃。"""
    if not text:
        return []
    headers = list(_HDR_RE.finditer(text))
    if not headers:
        return []
    patches: List[FilePatch] = []
    for i, m in enumerate(headers):
        seg_start = m.end()
        seg_end = headers[i + 1].start() if i + 1 < len(headers) else len(text)
        segment = text[seg_start:seg_end]
        path = _strip_path(m.group("path"))
        if not path:
            continue
        edits: List[Tuple[str, str]] = []
        for em in _EDIT_RE.finditer(segment):
            search = em.group("search")
            replace = em.group("replace")
            edits.append((search, replace))
        if edits:  # 无 edit 的 PATCH 头丢弃
            patches.append(FilePatch(path=path, edits=edits))
    return patches


def apply_patch_text(original: str, edits: List[Tuple[str, str]]) -> Tuple[Optional[str], str]:
    """纯函数：将若干 (search, replace) 顺序应用到 original。

    每个 SEARCH 必须在当前文本中恰好出现一次：
      - 0 次 -> 返回 (None, "not found: ...")
      - >1 次 -> 返回 (None, "ambiguous: ...")
      - 空 SEARCH -> 拒绝
    成功返回 (new_text, "")。
    """
    if not edits:
        return None, "no edits"
    text = original
    for idx, (search, replace) in enumerate(edits):
        if search == "":
            return None, f"edit#{idx + 1}: empty SEARCH is not allowed"
        count = text.count(search)
        if count == 0:
            preview = search.strip().splitlines()[0][:80] if search.strip() else search[:80]
            return None, f"edit#{idx + 1}: SEARCH not found: {preview!r}"
        if count > 1:
            preview = search.strip().splitlines()[0][:80] if search.strip() else search[:80]
            return None, f"edit#{idx + 1}: SEARCH ambiguous ({count}x): {preview!r}"
        text = text.replace(search, replace, 1)
    return text, ""


def apply_patches(ws, patches: List[FilePatch], allowed_write_paths=None) -> PatchResult:
    """将若干 FilePatch 应用到工作区 ws。

    先计算所有新内容（任一失败则零写入，原子），再统一写回。
    读取用 ws.read_file（[not found] 视为缺文件）；写入用 ws.write_file
    （目标路径允许 allow_remove_defs，与整文件重写一致）。
    """
    if not patches:
        return PatchResult(ok=False, reason="parse_empty", observation="[changeset] 未解析出任何补丁")
    allowed = set(allowed_write_paths) if allowed_write_paths else None
    new_contents = {}
    total_edits = 0
    for fp in patches:
        original = ws.read_file(fp.path, max_bytes=2_000_000)
        if isinstance(original, str) and original.startswith("[not found]"):
            return PatchResult(
                ok=False, reason="missing_file",
                observation=f"[changeset] 目标文件不存在，无法打补丁：{fp.path}（首次实现请用完整 FILE）",
            )
        new_text, err = apply_patch_text(original, fp.edits)
        if new_text is None:
            return PatchResult(
                ok=False, reason="apply_failed",
                observation=f"[changeset] {fp.path} 补丁应用失败：{err}。请重新给出精确匹配的 SEARCH。",
            )
        new_contents[fp.path] = new_text
        total_edits += len(fp.edits)
    # 所有补丁都能应用才写入
    applied_files = 0
    for path, content in new_contents.items():
        allow_defs = (allowed is None) or (path in allowed)
        res = ws.write_file(path, content, allow_remove_defs=allow_defs)
        if isinstance(res, str) and res.startswith("[拒绝写入]"):
            return PatchResult(
                ok=False, reason="write_rejected",
                observation=f"[changeset] {path} 写入被拒：{res}",
            )
        applied_files += 1
    return PatchResult(
        ok=True, applied=applied_files,
        observation=f"[changeset] 已应用 {applied_files} 个文件、共 {total_edits} 处局部补丁（省去整文件重吐）",
    )


# ============================================================================
# P2/P3 任务级 ChangeSet（事务元数据 + manifest，对应指南 §10）
# ============================================================================
# This is still the minimal file-snapshot implementation (not shadow workspace or
# git worktree yet), but the transaction now has the metadata the control system
# needs: stable id, manifest/files, writes, diff_summary and tests_run.

from dataclasses import dataclass as _dataclass, field as _field
from typing import Any as _Any, Dict as _Dict, List as _List, Optional as _Optional
import difflib as _difflib
import hashlib as _hashlib
import time as _time
import uuid as _uuid


def _now() -> str:
    return _time.strftime("%Y-%m-%dT%H:%M:%SZ", _time.gmtime())


def _norm_path(p: str) -> str:
    return (p or "").replace("\\", "/")


def _revision_for_snapshot(snapshot: dict) -> str:
    h = _hashlib.sha1()
    for path in sorted((snapshot or {}).keys()):
        h.update(path.encode("utf-8", "replace"))
        h.update(b"\0")
        val = snapshot.get(path)
        if val is None:
            h.update(b"<MISSING>")
        else:
            h.update(str(val).encode("utf-8", "replace"))
        h.update(b"\0")
    return h.hexdigest()[:16]


def _hash_text(value) -> str:
    """Stable sha1 for text content; empty string represents a missing file."""
    if value is None:
        return ""
    return _hashlib.sha1(str(value).encode("utf-8", "replace")).hexdigest()


def _unified_diff(path: str, before, after, *, limit: int = 12000) -> str:
    """Compact unified diff for audit/replay artifacts.

    The full file contents stay out of project.json; this bounded patch gives
    reviewers/replay tools enough provenance to inspect what changed without
    bloating the durable state.
    """
    before_s = "" if before is None else str(before)
    after_s = "" if after is None else str(after)
    diff = "".join(_difflib.unified_diff(
        before_s.splitlines(True), after_s.splitlines(True),
        fromfile=f"a/{_norm_path(path)}", tofile=f"b/{_norm_path(path)}",
        lineterm="",
    ))
    if len(diff) > limit:
        return diff[:limit] + f"\n...<diff truncated {len(diff) - limit} chars>...\n"
    return diff


def _line_diff_stats(before: str, after: str) -> dict:
    if before is None:
        before = ""
    if after is None:
        after = ""
    added = removed = 0
    for ln in _difflib.ndiff(str(before).splitlines(), str(after).splitlines()):
        if ln.startswith("+ "):
            added += 1
        elif ln.startswith("- "):
            removed += 1
    return {"added": added, "removed": removed}


def _diff_summary_from_writes(writes: list) -> str:
    if not writes:
        return ""
    parts = []
    for w in writes[-20:]:
        stats = w.get("stats") or {}
        parts.append(f"{w.get('path')}: +{stats.get('added', 0)}/-{stats.get('removed', 0)} ({w.get('source', 'write')})")
    if len(writes) > 20:
        parts.append(f"... {len(writes) - 20} more writes")
    return "; ".join(parts)


def changeset_manifest(paths) -> list:
    """Deterministic file manifest for the current minimal transaction.

    A later phase will use this to drive one-file-at-a-time writes.  For now it
    records the intended order and status for observability.
    """
    def rank(path: str) -> tuple:
        p = _norm_path(path)
        base = p.rsplit("/", 1)[-1]
        is_test = base.startswith("test_") or "/tests/" in "/" + p
        if base == "__init__.py":
            k = 50
        elif is_test and ("integration" in p or "contract" in p):
            k = 70
        elif is_test:
            k = 60
        elif any(x in p for x in ("type", "model", "schema", "result", "entity")):
            k = 10
        elif any(x in p for x in ("interface", "protocol", "ports")):
            k = 20
        elif any(x in p for x in ("service", "manager", "command")):
            k = 30
        else:
            k = 40
        return (k, p)
    out = []
    for p in sorted({_norm_path(x) for x in (paths or []) if x}, key=rank):
        out.append({"path": p, "status": "pending", "order": len(out) + 1})
    return out


def _manifest_set_hashes(cs, path: str, *, before=None, after=None) -> None:
    """Persist before/after hashes on the manifest row for auditability."""
    if cs is None:
        return
    path = _norm_path(path)
    row = None
    for r in cs.manifest or []:
        if r.get("path") == path:
            row = r
            break
    if row is None:
        row = {"path": path, "status": "pending", "order": len(cs.manifest or []) + 1, "ad_hoc": True}
        cs.manifest.append(row)
    if "base_hash" not in row:
        row["base_hash"] = _hash_text(before)
    row["after_hash"] = _hash_text(after)


@_dataclass
class TaskChangeSet:
    task_id: str
    paths: _List[str] = _field(default_factory=list)
    snapshot: _Dict[str, _Any] = _field(default_factory=dict)
    status: str = "open"      # open / testing / committed / rolled_back
    reason: str = ""
    id: str = ""
    base_revision: str = ""
    files: _List[str] = _field(default_factory=list)
    manifest: _List[dict] = _field(default_factory=list)
    writes: _List[dict] = _field(default_factory=list)
    artifacts: _List[dict] = _field(default_factory=list)
    diff_summary: str = ""
    tests_run: _List[dict] = _field(default_factory=list)
    created_at: str = ""
    committed_at: _Optional[str] = None
    rolled_back_at: _Optional[str] = None

    def __post_init__(self):
        if not self.id:
            self.id = f"cs-{self.task_id}-{_uuid.uuid4().hex[:8]}"
        self.paths = [_norm_path(p) for p in (self.paths or [])]
        if not self.files:
            self.files = list(self.paths)
        if not self.manifest:
            self.manifest = changeset_manifest(self.files)
        if not self.created_at:
            self.created_at = _now()
        if not self.base_revision:
            self.base_revision = _revision_for_snapshot(self.snapshot)

    def to_meta(self) -> dict:
        return {
            "id": self.id,
            "task": self.task_id,
            "task_id": self.task_id,
            "base_revision": self.base_revision,
            "paths": list(self.paths),
            "files": list(self.files),
            "manifest": list(self.manifest),
            "status": self.status,
            "reason": self.reason,
            "writes": list(self.writes[-80:]),
            "artifacts": list(self.artifacts[-80:]),
            "diff_summary": self.diff_summary,
            "tests_run": list(self.tests_run[-80:]),
            "created_at": self.created_at,
            "committed_at": self.committed_at,
            "rolled_back_at": self.rolled_back_at,
        }


def begin_task_changeset(ws, task_id, paths) -> TaskChangeSet:
    """任务开始：对 paths 拍快照，返回一个打开的 TaskChangeSet。异常降级为空事务。"""
    norm = []
    for p in paths or []:
        p = _norm_path(p)
        if p and p not in norm:
            norm.append(p)
    try:
        snap = ws.snapshot(norm)
    except Exception:
        snap = {}
    return TaskChangeSet(task_id=str(task_id), paths=norm, files=list(norm),
                         snapshot=snap, status="open")


def _manifest_mark_written(cs: TaskChangeSet, path: str) -> None:
    path = _norm_path(path)
    found = False
    for row in cs.manifest or []:
        if row.get("path") == path:
            row["status"] = "written"
            found = True
    if not found:
        cs.manifest.append({"path": path, "status": "written", "order": len(cs.manifest) + 1, "ad_hoc": True})
    if path not in cs.files:
        cs.files.append(path)
    if path not in cs.paths:
        cs.paths.append(path)




def mark_manifest_status(cs: TaskChangeSet, path: str, status: str) -> None:
    """Update one manifest row status, adding an ad-hoc row if needed."""
    if cs is None:
        return
    path = _norm_path(path)
    for row in cs.manifest or []:
        if row.get("path") == path:
            row["status"] = status
            return
    cs.manifest.append({"path": path, "status": status, "order": len(cs.manifest) + 1, "ad_hoc": True})


def next_manifest_file(cs: TaskChangeSet, task_files=None) -> str:
    """Return the next file that should be written according to manifest order."""
    if cs is None:
        return ""
    allowed = {_norm_path(p) for p in (task_files or []) if p}
    rows = sorted(cs.manifest or [], key=lambda r: int(r.get("order") or 0))
    for row in rows:
        path = _norm_path(row.get("path", ""))
        if allowed and path not in allowed:
            continue
        if row.get("status") in {"pending", "retry"}:
            return path
    return ""


def manifest_all_written(cs: TaskChangeSet, task_files=None) -> bool:
    """True when every manifest row for task_files has been written/committed."""
    if cs is None:
        return False
    allowed = {_norm_path(p) for p in (task_files or []) if p}
    rows = [r for r in (cs.manifest or []) if not allowed or _norm_path(r.get("path", "")) in allowed]
    return bool(rows) and all(r.get("status") in {"written", "committed"} for r in rows)

def record_changeset_write(cs: TaskChangeSet, path: str, before: str = None,
                           after: str = None, source: str = "write",
                           step: int = None, ok: bool = True,
                           note: str = "") -> None:
    """Record a write into an open changeset.  Does not mutate files."""
    if cs is None:
        return
    path = _norm_path(path)
    stats = _line_diff_stats(before or "", after or "")
    before_hash = _hash_text(before)
    after_hash = _hash_text(after)
    patch = _unified_diff(path, before, after)
    row = {
        "t": _now(), "path": path, "source": source, "ok": bool(ok),
        "stats": stats,
        "before_hash": before_hash,
        "after_hash": after_hash,
    }
    if step is not None:
        row["step"] = step
    if note:
        row["note"] = str(note)[:300]
    cs.writes.append(row)
    cs.artifacts.append({
        "path": path,
        "source": source,
        "step": step,
        "before_hash": before_hash,
        "after_hash": after_hash,
        "stats": stats,
        "unified_diff": patch,
        "diff_chars": len(patch or ""),
    })
    _manifest_mark_written(cs, path)
    _manifest_set_hashes(cs, path, before=before, after=after)
    cs.diff_summary = _diff_summary_from_writes(cs.writes)


def record_changeset_tests(cs: TaskChangeSet, gate=None, *, level: str = "", exit_code: int = 0,
                           command: str = "", output_tail: str = "") -> None:
    """Record tests/gates run against this changeset."""
    if cs is None:
        return
    cs.status = "testing" if cs.status == "open" else cs.status
    if gate is not None:
        row = {
            "t": _now(),
            "ok": bool(getattr(gate, "ok", False)),
            "level": getattr(gate, "level", "") or level,
            "exit_code": int(getattr(gate, "exit_code", 0) or 0),
            "ran_levels": list(getattr(gate, "ran_levels", []) or []),
            "failed_nodeids": list(getattr(gate, "failed_nodeids", []) or []),
            "regressed_nodeids": list(getattr(gate, "regressed_nodeids", []) or []),
            "contract_failures": list(getattr(gate, "contract_failures", []) or []),
            "impacted_files": list(getattr(gate, "impacted_files", []) or []),
        }
    else:
        row = {"t": _now(), "ok": int(exit_code or 0) == 0, "level": level,
               "exit_code": int(exit_code or 0), "command": command,
               "output_tail": (output_tail or "")[-1200:]}
    cs.tests_run.append(row)


def record_merge_artifacts(cs: TaskChangeSet, merge: dict | None) -> None:
    """Attach shadow/mainline merge provenance to a ChangeSet.

    ``merge`` is the dictionary returned by tools.merge_shadow_workspace().  It
    contains per-file hashes for merged/deleted/conflicted files.  This makes a
    committed ChangeSet auditable even after the ephemeral shadow directory is
    deleted.
    """
    if cs is None or not isinstance(merge, dict):
        return
    rows = list(merge.get("artifacts") or [])
    if not rows:
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        item = dict(row)
        item.setdefault("t", _now())
        item.setdefault("source", "shadow_merge")
        cs.artifacts.append(item)
        path = item.get("path")
        if path:
            path = _norm_path(path)
            status = "merge_conflict" if item.get("status") == "conflict" else "merged"
            mark_manifest_status(cs, path, status)
            _manifest_set_hashes(cs, path, before=None, after=None)
            for m in cs.manifest or []:
                if _norm_path(m.get("path", "")) == path:
                    if item.get("base_hash"):
                        m["base_hash"] = item.get("base_hash")
                    if item.get("after_hash") is not None:
                        m["after_hash"] = item.get("after_hash")
                    if item.get("main_before_hash") is not None:
                        m["main_before_hash"] = item.get("main_before_hash")
                    if item.get("shadow_hash") is not None:
                        m["shadow_hash"] = item.get("shadow_hash")
                    break


def apply_merge_artifacts_to_meta(meta: dict, merge: dict | None) -> dict:
    """Apply shadow merge provenance to a serialized ChangeSet metadata dict."""
    if not isinstance(meta, dict) or not isinstance(merge, dict):
        return meta
    rows = [r for r in (merge.get("artifacts") or []) if isinstance(r, dict)]
    if not rows:
        return meta
    artifacts = list(meta.get("artifacts") or [])
    manifest = list(meta.get("manifest") or [])
    files = list(meta.get("files") or meta.get("paths") or [])
    for row in rows:
        item = dict(row)
        item.setdefault("t", _now())
        item.setdefault("source", "shadow_merge")
        artifacts.append(item)
        path = _norm_path(item.get("path", ""))
        if not path:
            continue
        if path not in files:
            files.append(path)
        target = None
        for m in manifest:
            if isinstance(m, dict) and _norm_path(m.get("path", "")) == path:
                target = m
                break
        if target is None:
            target = {"path": path, "order": len(manifest) + 1, "ad_hoc": True}
            manifest.append(target)
        target["status"] = "merge_conflict" if item.get("status") == "conflict" else "merged"
        for src, dst in (("base_hash", "base_hash"), ("main_before_hash", "main_before_hash"),
                         ("after_hash", "after_hash"), ("shadow_hash", "shadow_hash")):
            if item.get(src) is not None:
                target[dst] = item.get(src)
    meta["artifacts"] = artifacts[-80:]
    meta["manifest"] = manifest
    meta["files"] = files
    meta["paths"] = list(dict.fromkeys(list(meta.get("paths") or []) + files))
    if merge.get("conflicts"):
        meta["merge_conflicts"] = list(merge.get("conflicts") or [])
    return meta


def commit_task_changeset(cs) -> "TaskChangeSet":
    """任务 DONE：提交（丢弃快照即可，磁盘保留当前实现）。"""
    if cs is None:
        return cs
    cs.status = "committed"
    cs.committed_at = _now()
    cs.diff_summary = cs.diff_summary or _diff_summary_from_writes(cs.writes)
    cs.snapshot = {}
    for row in cs.manifest or []:
        if row.get("path") in set(cs.files or []) and row.get("status") in {"pending", "written"}:
            row["status"] = "committed"
    return cs


def rollback_task_changeset(ws, cs, reason: str = "") -> bool:
    """任务 BLOCKED/异常：把目标文件回滚到任务开始前，阻止污染下游。
    返回是否真正回滚了。任何异常降级为不回滚。"""
    if cs is None or cs.status not in {"open", "testing"} or not cs.snapshot:
        return False
    try:
        ws.restore(cs.snapshot)
        cs.status = "rolled_back"
        cs.reason = reason or "blocked"
        cs.rolled_back_at = _now()
        for row in cs.manifest or []:
            if row.get("status") in {"pending", "written"}:
                row["status"] = "rolled_back"
        cs.snapshot = {}
        return True
    except Exception:
        return False
