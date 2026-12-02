"""
Structured behavior contracts (P4+ governance).

This module is the canonical in-process model for Planner / Reviewer contract
clauses.  CONTRACTS.md is only a rendered audit view; CONTRACTS.json and
ProjectState.contracts are the machine-readable source of truth.

Design goals:
- deterministic normalization from planner/reviewer/replanner shapes;
- stable contract ids;
- task.contract_ids must resolve to known clauses;
- graceful diagnostics for malformed optional fields, but no silent unknown refs.
"""
from __future__ import annotations

import json
import re
from typing import Any, Iterable

ALLOWED_KINDS = {"behavior", "invariant", "interface", "error", "performance", "security", "compat", "other"}
ALLOWED_SCOPES = {"global", "module", "task", "symbol", "project", ""}


def _clean_id(raw: Any, fallback: str) -> str:
    s = str(raw or "").strip()
    if not s:
        s = fallback
    s = re.sub(r"[^A-Za-z0-9_.:-]+", "-", s).strip("-")
    return s or fallback


def _as_list(v: Any) -> list:
    if v is None:
        return []
    if isinstance(v, (list, tuple, set)):
        return [x for x in v]
    return [v]


def _clause_iter(raw: Any) -> Iterable[dict]:
    """Yield dict-like clauses from accepted external shapes."""
    if raw is None or raw == "":
        return []
    if isinstance(raw, dict):
        if isinstance(raw.get("clauses"), list):
            return [c for c in raw.get("clauses") if isinstance(c, dict)]
        # Already normalized {id: clause}; skip private indexes.
        if all(isinstance(v, dict) for k, v in raw.items() if not str(k).startswith("_")):
            out = []
            for k, v in raw.items():
                if str(k).startswith("_"):
                    continue
                c = dict(v)
                c.setdefault("id", k)
                out.append(c)
            return out
    if isinstance(raw, list):
        return [c for c in raw if isinstance(c, dict)]
    # Legacy markdown/string fallback: one project-level clause.
    if isinstance(raw, str) and raw.strip():
        return [{"id": "C-LEGACY-01", "scope": "project", "kind": "behavior", "text": raw.strip(), "source": "legacy"}]
    return []


def normalize_contracts(raw: Any, *, source: str = "planner") -> tuple[dict, list[str]]:
    """Normalize planner/reviewer/replanner contract shapes to {id: clause}.

    Returns (clauses, diagnostics).  Invalid clauses without observable text,
    symbols, or module are dropped; duplicate IDs keep the first clause and get
    a deterministic suffix for later duplicates.
    """
    out: dict[str, dict] = {}
    diagnostics: list[str] = []
    clauses = list(_clause_iter(raw))
    for i, c in enumerate(clauses):
        cid = _clean_id(c.get("id"), f"C-{i + 1:03d}")
        base = cid
        n = 2
        while cid in out:
            cid = f"{base}-{n}"
            n += 1
        if cid != base:
            diagnostics.append(f"duplicate id {base!r} renamed to {cid!r}")
        scope = str(c.get("scope", "") or "").strip().lower()
        if scope not in ALLOWED_SCOPES:
            diagnostics.append(f"{cid}: unknown scope {scope!r}; using module/project fallback")
            scope = "module" if c.get("module") else "project"
        kind = str(c.get("kind", "") or "").strip().lower()
        if kind not in ALLOWED_KINDS:
            if kind:
                diagnostics.append(f"{cid}: unknown kind {kind!r}; using other")
            kind = "other"
        module = str(c.get("module", "") or c.get("path", "") or "").strip().replace("\\", "/")
        symbols = []
        for s in _as_list(c.get("symbols")):
            ss = str(s or "").strip()
            if ss and ss not in symbols:
                symbols.append(ss)
        text = str(c.get("text", "") or c.get("description", "") or c.get("rule", "") or "").strip()
        if not (text or symbols or module):
            diagnostics.append(f"{cid}: dropped empty clause")
            continue
        out[cid] = {
            "id": cid,
            "scope": scope or ("module" if module else "project"),
            "module": module,
            "kind": kind,
            "symbols": symbols,
            "text": text,
            "source": str(c.get("source") or source),
        }
        # Preserve optional test linkage without trusting unknown blob fields.
        test_paths = []
        for tp in _as_list(c.get("test_paths") or c.get("test_path")):
            p = str(tp or "").strip().replace("\\", "/")
            if p and p.endswith(".py") and p not in test_paths:
                test_paths.append(p)
        if test_paths:
            out[cid]["test_paths"] = test_paths
            out[cid]["test_path"] = test_paths[0]  # backward-compatible primary path
    return out, diagnostics


def _test_contract_ids(t: dict) -> list[str]:
    ids = []
    for key in ("contract_id", "contract_ids", "contracts"):
        for x in _as_list(t.get(key)):
            s = str(x or "").strip()
            if s and s not in ids:
                ids.append(s)
    return ids


def attach_contract_tests(contracts: dict, tests: Any) -> tuple[dict, list[dict], list[str]]:
    """Attach planner-provided contract tests to explicit contract ids.

    ``tests`` entries should contain ``path`` and ``code`` plus ``contract_id``
    or ``contract_ids``.  If the id is omitted, we infer only when a known
    contract id appears literally in the path or code.  Unknown ids are reported
    as diagnostics and never create dangling linkage.

    Returns (updated_contracts, accepted_tests, diagnostics).  accepted_tests
    contain normalized path/code/contract_ids and are ready for disk write.
    """
    updated = {k: dict(v) for k, v in (contracts or {}).items() if isinstance(v, dict)}
    known = set(updated.keys())
    accepted, diagnostics = [], []
    if not isinstance(tests, list):
        return updated, accepted, diagnostics
    for i, t in enumerate(tests):
        if not isinstance(t, dict):
            diagnostics.append(f"test[{i}]: skipped non-dict entry")
            continue
        path = str(t.get("path") or "").strip().replace("\\", "/")
        code = t.get("code")
        if not path.endswith(".py") or not isinstance(code, str) or not code.strip():
            diagnostics.append(f"test[{i}]: skipped invalid path/code")
            continue
        ids = _test_contract_ids(t)
        if not ids:
            hay = path + "\n" + code
            ids = [cid for cid in sorted(known) if cid and cid in hay]
            if ids:
                diagnostics.append(f"test[{i}]: inferred contract_ids {ids} from path/code")
        unknown = [cid for cid in ids if cid not in known]
        ids = [cid for cid in ids if cid in known]
        if unknown:
            diagnostics.append(f"test[{i}] {path}: unknown contract_ids {unknown}")
        if not ids:
            diagnostics.append(f"test[{i}] {path}: no resolvable contract_id linkage")
        for cid in ids:
            paths = list(updated[cid].get("test_paths") or [])
            if path not in paths:
                paths.append(path)
            updated[cid]["test_paths"] = paths
            updated[cid]["test_path"] = paths[0]
        accepted.append({"path": path, "code": code, "contract_ids": ids})
    return updated, accepted, diagnostics


def contract_test_governance(contracts: dict) -> dict:
    """Return governance diagnostics for behavior/invariant contract coverage."""
    required_kinds = {"behavior", "invariant"}
    missing = []
    covered = []
    for cid in sorted((contracts or {}).keys()):
        c = contracts[cid]
        if not isinstance(c, dict):
            continue
        kind = str(c.get("kind", "") or "").lower()
        paths = [p for p in (c.get("test_paths") or ([c.get("test_path")] if c.get("test_path") else [])) if p]
        if paths:
            covered.append({"id": cid, "kind": kind, "test_paths": paths})
        elif kind in required_kinds:
            missing.append({"id": cid, "kind": kind, "module": c.get("module", ""),
                            "symbols": list(c.get("symbols") or []),
                            "text": str(c.get("text", ""))[:220]})
    return {"missing_behavior_tests": missing, "covered": covered,
            "missing_count": len(missing), "covered_count": len(covered)}


def render_contract_test_governance(report: dict) -> str:
    lines = ["# CONTRACT TEST GOVERNANCE", "", "> 记录 behavior/invariant 契约是否有显式 contract test linkage。", ""]
    missing = (report or {}).get("missing_behavior_tests") or []
    covered = (report or {}).get("covered") or []
    lines.append(f"- covered: {len(covered)}")
    lines.append(f"- missing_behavior_tests: {len(missing)}")
    lines.append("")
    if missing:
        lines.append("## Missing behavior/invariant contract tests")
        for m in missing:
            syms = ", ".join(m.get("symbols") or [])
            lines.append(f"- [{m.get('id')}] {m.get('kind')} module={m.get('module') or '(n/a)'} symbols={syms or '(n/a)'}")
            if m.get("text"):
                lines.append(f"  - {m.get('text')}")
        lines.append("")
    if covered:
        lines.append("## Covered contracts")
        for c in covered:
            lines.append(f"- [{c.get('id')}] {', '.join(c.get('test_paths') or [])}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def contract_test_task_id(contract_id: str) -> str:
    """Stable task id for a generated contract-test task."""
    safe = re.sub(r"[^A-Za-z0-9]+", "-", str(contract_id or "C")).strip("-") or "C"
    return "CT-" + safe[:48]


def suggested_contract_test_path(contract_id: str, clause: dict | None = None) -> str:
    """Deterministic pytest path for a missing behavior/invariant contract."""
    safe = re.sub(r"[^A-Za-z0-9]+", "_", str(contract_id or "contract")).strip("_").lower() or "contract"
    module = str((clause or {}).get("module") or "").replace("\\", "/")
    stem = ""
    if module.endswith(".py"):
        stem = re.sub(r"[^A-Za-z0-9]+", "_", module[:-3]).strip("_").lower()
    suffix = ("_" + stem[:50]) if stem else ""
    return f"tests/contract/test_{safe}{suffix}.py"


def contract_test_task_specs(contracts: dict, existing_task_ids=None, existing_files=None) -> list[dict]:
    """Create deterministic task specs for missing behavior/invariant tests.

    The function returns plain dictionaries to avoid importing project.Task and
    creating circular dependencies.  Orchestrator is responsible for attaching
    dependency ids based on the current task graph.
    """
    existing_task_ids = {str(x) for x in (existing_task_ids or [])}
    existing_files = {str(x).replace("\\", "/") for x in (existing_files or [])}
    specs = []
    report = contract_test_governance(contracts or {})
    for m in report.get("missing_behavior_tests") or []:
        cid = str(m.get("id") or "")
        if not cid or cid not in (contracts or {}):
            continue
        tid = contract_test_task_id(cid)
        path = suggested_contract_test_path(cid, (contracts or {}).get(cid) or {})
        if tid in existing_task_ids or path in existing_files:
            continue
        clause = (contracts or {}).get(cid) or {}
        syms = ", ".join(str(x) for x in (clause.get("symbols") or []) if x) or "(未声明符号)"
        text = str(clause.get("text") or "").strip()
        specs.append({
            "id": tid,
            "title": f"补充行为契约测试 {cid}",
            "detail": (
                f"为结构化契约 {cid} 编写真实可运行的 pytest 行为/不变量测试。\n"
                f"契约类型：{clause.get('kind', '')}\n"
                f"涉及模块：{clause.get('module', '') or '(未指定)'}\n"
                f"涉及符号：{syms}\n"
                f"契约文本：{text}\n"
                "只写测试，不改实现；测试必须断言可观察行为，不要只做 import/smoke。"
            ),
            "files": [path],
            "deps": [],
            "acceptance": f"pytest -q {path} 通过，且测试覆盖契约 {cid} 的可观察行为/不变量。",
            "test_cmd": f"pytest -q {path}",
            "contract_ids": [cid],
            "world_rule_ids": [],
            "bounded_context": "contract_test_governance",
        })
    return specs


def validate_task_contract_refs(tasks: Iterable[Any], contracts: dict) -> list[dict]:
    known = set((contracts or {}).keys())
    problems = []
    for t in tasks or []:
        refs = [str(x) for x in (getattr(t, "contract_ids", None) if not isinstance(t, dict) else t.get("contract_ids")) or [] if x]
        unknown = [x for x in refs if x not in known]
        if unknown:
            problems.append({"task": getattr(t, "id", None) if not isinstance(t, dict) else t.get("id"),
                             "unknown": unknown})
    return problems


def filter_known_contract_refs(task: Any, contracts: dict) -> list[str]:
    known = set((contracts or {}).keys())
    refs = []
    for x in getattr(task, "contract_ids", []) or []:
        s = str(x)
        if s in known and s not in refs:
            refs.append(s)
    return refs


def contracts_for_task(contracts: dict, task: Any) -> list[dict]:
    refs = list(getattr(task, "contract_ids", []) or [])
    if refs:
        return [contracts[r] for r in refs if r in contracts]
    # No explicit refs: only inject truly global/project clauses as deterministic floor.
    return [c for c in (contracts or {}).values()
            if isinstance(c, dict) and str(c.get("scope", "")).lower() in {"global", "project"}]


def render_contracts_md(contracts: dict, *, title: str = "CONTRACTS（结构化契约条款）") -> str:
    lines = [f"# {title}", "", "> CONTRACTS.json / ProjectState.contracts 是机器可读主模型；本文件为审计视图。", ""]
    for cid in sorted((contracts or {}).keys()):
        c = contracts[cid]
        if not isinstance(c, dict):
            continue
        kind = c.get("kind") or ""
        scope = c.get("scope") or ""
        module = c.get("module") or ""
        syms = ", ".join(c.get("symbols") or [])
        head = f"## [{cid}]" + (f" ({kind})" if kind else "")
        lines.append(head)
        if scope:
            lines.append(f"- scope: {scope}")
        if module:
            lines.append(f"- module: {module}")
        if syms:
            lines.append(f"- symbols: {syms}")
        tps = c.get("test_paths") or ([c.get("test_path")] if c.get("test_path") else [])
        if tps:
            lines.append(f"- test_paths: {', '.join(tps)}")
        lines.append(f"- text: {c.get('text', '')}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def render_contracts_json(contracts: dict) -> str:
    return json.dumps({"version": 1,
                       "governance": contract_test_governance(contracts),
                       "clauses": [contracts[k] for k in sorted((contracts or {}).keys())]},
                      ensure_ascii=False, indent=2) + "\n"


def render_task_contracts(contracts: dict, task: Any) -> str:
    picked = contracts_for_task(contracts, task)
    if not picked:
        return "(无本任务专属契约条款)"
    return render_contracts_md({c["id"]: c for c in picked}, title="当前任务相关结构化契约")
