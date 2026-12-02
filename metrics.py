#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
metrics.py \u2014 \u5355\u6b21\u8fd0\u884c\uff08single-run\uff09\u8bca\u65ad\u5206\u6790\u5668\uff08\u6307\u5357 \u00a721\uff09\u3002

\u76ee\u7684\uff1a\u4e0d\u518d\u9700\u8981\u6210\u5bf9 A/B \u624d\u80fd\u62ff\u5230\u4fe1\u53f7\u3002\u5bf9\u4efb\u610f\u4e00\u6b21\u8fd0\u884c\u7684 project.json
\uff08\u6216\u4e00\u4e2a arm/round \u76ee\u5f55\uff09\u505a\u6df1\u5ea6\u7edf\u8ba1\u3002

\u8f93\u51fa\uff1a
- \u6210\u529f\u7387\u6307\u6807\uff08\u00a721.1\uff09first-pass / final success / mean attempts / blocked
- \u5931\u8d25\u7c7b\u578b\u5206\u5e03\uff08\u00a721.2\uff09failure_classified kind \u76f4\u65b9\u56fe
- \u9000\u51fa\u7801\u5206\u89e3 + \u5173\u952e\u8bca\u65ad\uff1atimeout=124 / collection=2 /
  no-summary-kill\uff08\u9000\u51fa\u975e0 \u4f46 pytest \u65e0 passed/failed \u6458\u8981\uff09
- unknown \u5f52\u56e0\uff1a\u628a unknown \u6309\u201c\u6700\u8fd1\u4e00\u6b21\u540c\u4efb\u52a1\u6d4b\u8bd5\u7684\u9000\u51fa\u7801\u201d\u62c6\u5f00
- \u5de5\u7a0b\u8d28\u91cf\u6307\u6807\uff08\u00a721.4\uff09gate_failed / rollback / interface / replan
- \u6210\u672c\uff1amean llm_calls / elapsed\uff08\u82e5 manifest.json \u53ef\u8bfb\uff09

\u7528\u6cd5\uff1a
  python metrics.py <project.json \u6216 \u76ee\u5f55>
  python metrics.py <arm_dir> --json out.json
\u65e0\u7b2c\u4e09\u65b9\u4f9d\u8d56\uff1b\u5bb9\u5fcd utf-8-sig / CRLF\u3002
"""
from __future__ import annotations
import sys, os, json, glob, argparse
from collections import Counter
from datetime import datetime


def load_json(p):
    with open(p, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def find_projects(path):
    if os.path.isfile(path):
        return [path]
    if os.path.isdir(path):
        cand = sorted(glob.glob(os.path.join(path, "**", "project.json"), recursive=True))
        if cand:
            return cand
        direct = os.path.join(path, "project.json")
        if os.path.exists(direct):
            return [direct]
    return []


def t2s(t):
    s = str(t or "")
    for fmt in ("%H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt)
        except Exception:
            pass
    return None


def blank():
    return {
        "n_projects": 0,
        "tasks_total": 0, "done": 0, "blocked": 0, "todo": 0, "rework": 0, "other_status": 0,
        "attempts_done": [], "first_pass_done": 0,
        "hist_events": Counter(), "failure_kinds": Counter(),
        "test_exit": Counter(), "test_level": Counter(),
        "no_summary_kill": 0, "test_runs": 0,
        "unknown_by_exit": Counter(),
        "llm_calls": [], "elapsed": [],
    }


def analyze_one(pj_path, agg):
    d = load_json(pj_path)
    agg["n_projects"] += 1
    for t in d.get("tasks", []) or []:
        agg["tasks_total"] += 1
        st = (t.get("status") or "").lower()
        if st in ("done", "todo", "blocked", "rework"):
            agg[st] += 1
        else:
            agg["other_status"] += 1
        if st == "done":
            a = int(t.get("attempts") or 0)
            agg["attempts_done"].append(a)
            if a <= 1:
                agg["first_pass_done"] += 1
    hist = d.get("history", []) or []
    for h in hist:
        ev = h.get("event") or "?"
        agg["hist_events"][ev] += 1
        if ev == "failure_classified":
            agg["failure_kinds"][h.get("kind") or "unknown"] += 1
    th = d.get("test_history", []) or []
    for e in th:
        agg["test_runs"] += 1
        code = e.get("exit")
        agg["test_exit"][code] += 1
        agg["test_level"][str(e.get("level") or "?")] += 1
        passed = e.get("passed") or []
        failed = e.get("failed") or []
        if code not in (0, None) and not passed and not failed:
            agg["no_summary_kill"] += 1
    th_sorted = [e for e in th if t2s(e.get("t"))]
    for h in hist:
        if h.get("event") == "failure_classified" and h.get("kind") == "unknown":
            task = h.get("task"); tt = t2s(h.get("t"))
            best = None
            for e in th_sorted:
                if e.get("task") != task:
                    continue
                et = t2s(e.get("t"))
                if tt and et and et <= tt and (best is None or et > t2s(best.get("t"))):
                    best = e
            agg["unknown_by_exit"][best.get("exit") if best else "NO_MATCH"] += 1


def read_costs(path, agg):
    d = path if os.path.isdir(path) else os.path.dirname(path)
    mani = os.path.join(d, "manifest.json")
    if os.path.exists(mani):
        try:
            m = load_json(mani)
            for r in m.get("results", []) or []:
                if r.get("llm_calls_seen") is not None:
                    agg["llm_calls"].append(r["llm_calls_seen"])
                if r.get("elapsed_sec") is not None:
                    agg["elapsed"].append(r["elapsed_sec"])
        except Exception:
            pass


def mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def pct(n, d):
    return (100.0 * n / d) if d else 0.0


EXIT_NOTE = {0: "pass", 1: "test failed", 2: "collection/usage err",
             5: "no tests ran", 124: "TIMEOUT/kill"}


def build_report(agg):
    done = agg["done"]; tot = agg["tasks_total"]
    fc_total = sum(agg["failure_kinds"].values())
    lines = []
    lines.append("=" * 64)
    lines.append("metrics.py \u2014 single-run diagnostics")
    lines.append("=" * 64)
    lines.append(f"projects aggregated : {agg['n_projects']}")
    lines.append("")
    lines.append("-- success (\u00a721.1) --")
    lines.append(f"tasks total         : {tot}")
    lines.append(f"done                : {done}  ({pct(done,tot):.1f}%)  <- task_success_rate")
    lines.append(f"blocked             : {agg['blocked']}  ({pct(agg['blocked'],tot):.1f}%)")
    lines.append(f"todo/rework         : {agg['todo']}/{agg['rework']}")
    lines.append(f"first-pass done     : {agg['first_pass_done']}  ({pct(agg['first_pass_done'],done):.1f}% of done)")
    lines.append(f"mean attempts/done  : {mean(agg['attempts_done']):.2f}")
    lines.append("")
    lines.append("-- failure kinds (\u00a721.2) --")
    for k, c in agg["failure_kinds"].most_common():
        lines.append(f"  {k:<14}: {c:>4}  ({pct(c,fc_total):.1f}%)")
    lines.append(f"  {'TOTAL':<14}: {fc_total:>4}")
    lines.append("")
    lines.append("-- test exit codes --")
    for code, c in sorted(agg["test_exit"].items(), key=lambda kv: (-kv[1])):
        note = EXIT_NOTE.get(code, "")
        lines.append(f"  exit={str(code):<6}: {c:>4}  {note}")
    lines.append(f"  test runs total : {agg['test_runs']}")
    lines.append(f"  >> no-summary-kill (exit!=0 & empty passed+failed): {agg['no_summary_kill']}  "
                 f"({pct(agg['no_summary_kill'],agg['test_runs']):.1f}% of runs)")
    lines.append("")
    lines.append("-- unknown attribution (unknown classified -> nearest test exit) --")
    ub = agg["unknown_by_exit"]
    if sum(ub.values()) == 0:
        lines.append("  (no unknown classifications)")
    else:
        for code, c in sorted(ub.items(), key=lambda kv: (-kv[1])):
            note = EXIT_NOTE.get(code, "")
            lines.append(f"  via exit={str(code):<6}: {c:>4}  {note}")
        lines.append("  (exit=124 -> should be 'timeout'; exit=2 -> should be 'collection')")
    lines.append("")
    lines.append("-- test levels --")
    for lvl, c in sorted(agg["test_level"].items()):
        lines.append(f"  {lvl:<6}: {c}")
    lines.append("")
    lines.append("-- engineering quality (\u00a721.4) --")
    he = agg["hist_events"]
    def g(*names):
        return sum(he.get(n, 0) for n in names)
    lines.append(f"  gate_failed        : {g('gate_failed')}")
    lines.append(f"  changeset_rejected : {g('changeset_rejected')}")
    lines.append(f"  broker_apply_error : {g('broker_apply_error')}")
    lines.append(f"  replan/replanned   : {g('replan','replanned','replan_applied')}")
    lines.append(f"  interface_change   : {g('interface_change_request','interface_changed')}")
    lines.append("  (all history event types:)")
    for k, c in he.most_common():
        lines.append(f"    {k:<26}: {c}")
    lines.append("")
    lines.append("-- cost (\u00a721.3) --")
    lines.append(f"  mean llm_calls/round : {mean(agg['llm_calls']):.1f}  (n={len(agg['llm_calls'])})")
    lines.append(f"  mean elapsed/round s : {mean(agg['elapsed']):.1f}")
    if done:
        lines.append(f"  llm_calls per done   : {(sum(agg['llm_calls'])/done):.1f}" if agg['llm_calls'] else "  llm_calls per done   : n/a")
    lines.append("=" * 64)
    return "\n".join(lines)


def to_jsonable(agg):
    o = dict(agg)
    for k in ("hist_events", "failure_kinds", "test_exit", "test_level", "unknown_by_exit"):
        o[k] = {str(kk): vv for kk, vv in agg[k].items()}
    o["mean_attempts_per_done"] = mean(agg["attempts_done"])
    o["task_success_rate"] = agg["done"] / agg["tasks_total"] if agg["tasks_total"] else 0.0
    o["mean_llm_calls"] = mean(agg["llm_calls"])
    o["mean_elapsed"] = mean(agg["elapsed"])
    return o


def _plain_counter(hist):
    c = Counter()
    for h in hist or []:
        if isinstance(h, dict):
            c[h.get("event") or "?"] += 1
    return c


def _changeset_metrics(changesets):
    """Summarize the richer ChangeSet metadata introduced after P2/P4.

    The project state keeps a private ``_by_task`` index next to real changeset
    ids.  Metrics must skip that index and only aggregate dicts that look like
    ChangeSet metadata.
    """
    rows = []
    for cid, cs in (changesets or {}).items():
        if str(cid).startswith("_") or not isinstance(cs, dict) or not cs.get("id"):
            continue
        rows.append(cs)
    by_status = Counter(str(cs.get("status") or "unknown") for cs in rows)
    writes = sum(len(cs.get("writes") or []) for cs in rows)
    artifacts = sum(len(cs.get("artifacts") or []) for cs in rows)
    artifact_diff_chars = 0
    hash_covered_writes = 0
    merge_conflicts = 0
    merge_artifacts = 0
    for cs in rows:
        merge_conflicts += len(cs.get("merge_conflicts") or [])
        for w in cs.get("writes") or []:
            if isinstance(w, dict) and (w.get("before_hash") is not None or w.get("after_hash") is not None):
                hash_covered_writes += 1
        for a in cs.get("artifacts") or []:
            if not isinstance(a, dict):
                continue
            artifact_diff_chars += int(a.get("diff_chars") or len(str(a.get("unified_diff") or "")))
            if a.get("source") == "shadow_merge" or a.get("status") in {"merged", "deleted", "conflict"}:
                merge_artifacts += 1
    tests = sum(len(cs.get("tests_run") or []) for cs in rows)
    manifest_rows = sum(len(cs.get("manifest") or []) for cs in rows)
    ad_hoc = 0
    pending = 0
    for cs in rows:
        for m in cs.get("manifest") or []:
            if isinstance(m, dict):
                ad_hoc += 1 if m.get("ad_hoc") else 0
                pending += 1 if m.get("status") in {"pending", "retry"} else 0
    return {
        "total": len(rows),
        "by_status": dict(by_status),
        "writes_total": writes,
        "write_hash_coverage": hash_covered_writes,
        "artifacts_total": artifacts,
        "artifact_diff_chars": artifact_diff_chars,
        "merge_artifacts": merge_artifacts,
        "merge_conflicts": merge_conflicts,
        "tests_recorded_total": tests,
        "manifest_rows_total": manifest_rows,
        "manifest_ad_hoc_rows": ad_hoc,
        "manifest_pending_rows": pending,
    }


def _contract_governance_metrics(contracts):
    try:
        import contracts_model as CM
        return CM.contract_test_governance(contracts or {})
    except Exception:
        missing = []
        covered = []
        for cid, c in (contracts or {}).items():
            if not isinstance(c, dict):
                continue
            paths = c.get("test_paths") or ([c.get("test_path")] if c.get("test_path") else [])
            if paths:
                covered.append({"id": cid, "test_paths": paths})
            elif str(c.get("kind", "")).lower() in {"behavior", "invariant"}:
                missing.append({"id": cid, "kind": c.get("kind", "")})
        return {"missing_behavior_tests": missing, "covered": covered,
                "missing_count": len(missing), "covered_count": len(covered)}


def build_run_metrics(data):
    """Build a machine-readable, single-run metrics snapshot from project.json.

    This is intentionally derived from durable state only (project.json), so it
    works for completed runs, interrupted/resumed runs, and replay fixtures.
    """
    tasks = data.get("tasks", []) or []
    hist = data.get("history", []) or []
    th = data.get("test_history", []) or []
    ev = _plain_counter(hist)
    active = [t for t in tasks if not t.get("superseded_by")]
    done = sum(1 for t in active if t.get("status") == "done")
    blocked = sum(1 for t in active if t.get("status") == "blocked")
    first_pass = sum(1 for t in active if t.get("status") == "done" and int(t.get("attempts") or 0) <= 1)
    gate_levels = Counter(str(h.get("level") or h.get("gate_level") or "?")
                          for h in hist if h.get("event") in {"gate_failed", "tested"})
    test_levels = Counter(str(e.get("level") or "?") for e in th)
    contract_gov = _contract_governance_metrics(data.get("contracts") or {})
    run_llm_calls = 0
    for h in hist:
        if isinstance(h, dict) and h.get("event") == "run_summary":
            try:
                run_llm_calls = max(run_llm_calls, int(h.get("llm_calls") or 0))
            except Exception:
                pass
    return {
        "version": 1,
        "tasks": {
            "total": len(active),
            "including_superseded": len(tasks),
            "done": done,
            "blocked": blocked,
            "success_rate": (done / len(active)) if active else 0.0,
            "first_pass_done": first_pass,
            "first_pass_rate": (first_pass / done) if done else 0.0,
            "mean_attempts_done": mean([int(t.get("attempts") or 0) for t in active if t.get("status") == "done"]),
            "superseded": sum(1 for t in tasks if t.get("superseded_by")),
        },
        "llm": {
            "calls": max(run_llm_calls, ev.get("llm_call", 0) or ev.get("call", 0)),
            "call_events_visible": ev.get("llm_call", 0) or ev.get("call", 0),
        },
        "context": {
            "menus_built": ev.get("context_menu_built", 0),
            "menus_applied": ev.get("context_menu_applied", 0),
            "broker_errors": ev.get("broker_apply_error", 0) + ev.get("context_menu_error", 0),
        },
        "explore": {
            "actions": ev.get("explore_action", 0),
            "ready": ev.get("explore_ready", 0),
            "denied": ev.get("explore_denied", 0),
            "limit_hit": ev.get("explore_limit_hit", 0),
        },
        "single_file": {
            "violations": ev.get("single_file_violation", 0),
            "patch_violations": ev.get("single_file_patch_violation", 0),
        },
        "shadow_workspace": {
            "begun": ev.get("shadow_workspace_begin", 0),
            "merged": ev.get("shadow_workspace_merged", 0),
            "merge_conflicts": ev.get("shadow_workspace_merge_conflict", 0),
            "discarded": ev.get("shadow_workspace_discarded", 0),
            "errors": ev.get("shadow_workspace_error", 0),
        },
        "changesets": _changeset_metrics(data.get("changesets") or {}),
        "quality_gates": {
            "failed": ev.get("gate_failed", 0),
            "passed": ev.get("gate_passed", 0),
            "l2_nonblocking_fail": ev.get("gate_l2_nonblocking_fail", 0),
            "l2_errors": ev.get("gate_l2_error", 0),
            "tested_events": ev.get("tested", 0),
            "gate_levels": dict(gate_levels),
            "test_history_levels": dict(test_levels),
        },
        "contracts": {
            "count": len([1 for v in (data.get("contracts") or {}).values() if isinstance(v, dict)]),
            "governance": contract_gov,
            "governance_warnings": ev.get("contract_test_governance_warning", 0),
        },
        "replan": {
            "applied": ev.get("replan_applied", 0),
            "blocked_convergence": ev.get("replan_blocked_convergence", 0),
        },
        "interfaces": {
            "frozen": ev.get("interface_frozen", 0),
            "change_requests": ev.get("interface_change_request", 0),
        },
        "events": dict(ev),
    }


def render_run_metrics_md(m):
    lines = ["# RUN METRICS", "", "> Derived from project.json; safe for replay/comparison dashboards.", ""]
    t = m.get("tasks", {})
    lines += ["## Tasks", f"- total: {t.get('total', 0)}", f"- done: {t.get('done', 0)}", f"- blocked: {t.get('blocked', 0)}",
              f"- success_rate: {t.get('success_rate', 0):.3f}", f"- first_pass_rate: {t.get('first_pass_rate', 0):.3f}", ""]
    for section in ("context", "explore", "single_file", "shadow_workspace", "changesets", "quality_gates", "contracts", "replan", "interfaces"):
        lines.append(f"## {section}")
        obj = m.get(section, {}) or {}
        for k, v in obj.items():
            if isinstance(v, (dict, list)):
                lines.append(f"- {k}: `{json.dumps(v, ensure_ascii=False)[:1200]}`")
            else:
                lines.append(f"- {k}: {v}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def write_run_metrics(project_path):
    data = load_json(project_path)
    out_dir = os.path.dirname(os.path.abspath(project_path)) or "."
    m = build_run_metrics(data)
    json_path = os.path.join(out_dir, "RUN_METRICS.json")
    md_path = os.path.join(out_dir, "RUN_METRICS.md")
    with open(json_path, "w", encoding="utf-8") as f:
        json.dump(m, f, ensure_ascii=False, indent=2)
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(render_run_metrics_md(m))
    return {"json": json_path, "md": md_path, "metrics": m}


def main(argv=None):
    ap = argparse.ArgumentParser(description="single-run metrics over project.json")
    ap.add_argument("path", help="project.json or a dir (arm/round tree)")
    ap.add_argument("--json", dest="json_out", default=None, help="write machine-readable JSON")
    args = ap.parse_args(argv)
    projects = find_projects(args.path)
    if not projects:
        print(f"no project.json found under: {args.path}", file=sys.stderr)
        return 2
    agg = blank()
    for p in projects:
        try:
            analyze_one(p, agg)
        except Exception as e:
            print(f"[warn] failed to analyze {p}: {e}", file=sys.stderr)
    read_costs(args.path, agg)
    print(build_report(agg))
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(to_jsonable(agg), f, ensure_ascii=False, indent=2)
        print(f"\n[json] wrote {args.json_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
