#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
replay_bench.py \u2014 \u56de\u653e\u8bc4\u6d4b\u53f0\uff08\u6307\u5357 \u00a722\uff09\u3002

\u75db\u70b9\uff1a\u4e0d\u53ef\u80fd\u6bcf\u6539\u4e00\u70b9\u5c0f\u529f\u80fd\u5c31\u8dd1\u4e00\u6b21\u6210\u5bf9\u7aef\u5230\u7aef A/B\u3002
\u672c\u5de5\u5177\u628a\u5386\u53f2 project.json \u91cc\u7684\u201c\u5931\u8d25\u573a\u666f\u201d\u51bb\u7ed3\u6210\u8bed\u6599\uff0c\u4e4b\u540e\u53ea\u56de\u653e\n\u88ab\u6539\u52a8\u7684\u90a3\u4e00\u5c42\uff0c\u505a\u786e\u5b9a\u6027\u5bf9\u6bd4\u3002

\u5b50\u547d\u4ee4\uff1a
  freeze <arm_or_round_dir> -o corpus.jsonl
      \u4ece project.json \u6811\u91cc\u62bd\u53d6 failure_classified \u4e8b\u4ef6\uff0c\u5e76\u7528\u201c\u6700\u8fd1\u4e00\u6b21\u540c
      \u4efb\u52a1\u6d4b\u8bd5\u201d\u7684 exit/passed/failed \u5173\u8054\uff0c\u5199\u6210\u51bb\u7ed3\u8bed\u6599 JSONL\u3002

  check-classifier <corpus.jsonl> [--json out.json]
      \uff08\u786e\u5b9a\u6027\uff0c\u65e0\u9700 API\uff09\u628a\u51bb\u7ed3\u573a\u666f\u5582\u7ed9\u5f53\u524d failure_classifier\uff0c
      \u7edf\u8ba1\u65b0/\u65e7 kind \u6df7\u6dc6\u8868\uff0c\u5c24\u5176\u770b unknown \u662f\u5426\u88ab\u6b63\u786e\u6539\u5224\u4e3a
      timeout/collection\u3002\u2014\u2014 \u8fd9\u5c31\u662f\u4f60\u8fed\u4ee3\u5206\u7c7b\u5668/\u5f52\u56e0\u5c42\u7684\u79d2\u7ea7\u56de\u8def\u3002

  replay-repair <corpus.jsonl> --policy floor|floor_fc|broker
      \uff08\u9700\u6a21\u578b API\uff09\u6309\u6307\u5b9a context policy \u91cd\u5efa coder repair \u4e0a\u4e0b\u6587\uff0c
      \u8c03\u7528\u6a21\u578b\u6539\u5199\u76ee\u6807\u6587\u4ef6\uff0c\u7528 Workspace \u8dd1\u8be5\u4efb\u52a1\u6d4b\u8bd5\uff0c\u5f97\u5230\u786e\u5b9a
      \u53e3\u5f84\u7684 repair \u6210\u529f\u7387\u3002\u672c\u73af\u5883\u65e0\u7f51\u7edc\uff0c\u672a\u6267\u884c\uff1b\u5728\u4f60\u7684\u771f\u5b9e\u8fd0\u884c
      \u73af\u5883\uff08\u914d\u597d LLM \u5ba2\u6237\u7aef\uff09\u53ef\u76f4\u63a5\u7528\u3002

\u65e0\u7b2c\u4e09\u65b9\u4f9d\u8d56\uff08check/freeze\uff09\uff1b\u5bb9\u5fcd utf-8-sig\u3002
"""
from __future__ import annotations
import sys, os, json, glob, argparse, math
from collections import Counter
from datetime import datetime

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

try:
    import metrics as MET
except Exception:  # pragma: no cover - replay can still work without metrics.py
    MET = None


def load_json(p):
    with open(p, "r", encoding="utf-8-sig") as f:
        return json.load(f)


def load_jsonl(p, limit=0):
    out = []
    with open(p, "r", encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                out.append(json.loads(line))
            except Exception:
                continue
            if limit and len(out) >= limit:
                break
    return out


def _find_projects(path):
    if os.path.isfile(path) and os.path.basename(path) == "project.json":
        return [path]
    root = os.path.dirname(path) if os.path.isfile(path) else path
    direct = os.path.join(root, "project.json")
    if os.path.exists(direct):
        return [direct]
    return sorted(glob.glob(os.path.join(root, "**", "project.json"), recursive=True))


def _find_failure_dumps(path):
    if os.path.isfile(path) and os.path.basename(path) == "failure_dump.jsonl":
        return [path]
    root = os.path.dirname(path) if os.path.isfile(path) else path
    direct = os.path.join(root, "failure_dump.jsonl")
    if os.path.exists(direct):
        return [direct]
    return sorted(glob.glob(os.path.join(root, "**", "failure_dump.jsonl"), recursive=True))


def _load_run_metrics_for_project(pj):
    mp = os.path.join(os.path.dirname(pj), "RUN_METRICS.json")
    if os.path.exists(mp):
        try:
            return load_json(mp)
        except Exception:
            pass
    if MET is not None:
        try:
            return MET.build_run_metrics(load_json(pj))
        except Exception:
            pass
    return {}


def replay_source_summary(path, dump_limit=0):
    """Summarize replay inputs: project metrics + failure_dump fidelity.

    This is deterministic and API-free.  It exposes whether a corpus has the
    richer fields required for high-fidelity context-policy replay.
    """
    projects = _find_projects(path)
    dumps = _find_failure_dumps(path)
    out = {
        "projects": len(projects),
        "failure_dumps": len(dumps),
        "scenarios": 0,
        "kind_dist": {},
        "exit_dist": {},
        "fields": Counter(),
        "gate_levels": Counter(),
        "contract_ids_present": 0,
        "changeset_ids_present": 0,
        "metrics": {
            "runs_with_metrics": 0,
            "explore_actions": 0,
            "context_menus_built": 0,
            "single_file_violations": 0,
            "shadow_merges": 0,
            "shadow_merge_conflicts": 0,
            "changeset_writes": 0,
            "changeset_artifacts": 0,
            "changeset_merge_conflicts": 0,
            "gate_failures": 0,
            "contract_governance_missing": 0,
        },
    }
    kinds, exits = Counter(), Counter()
    for pj in projects:
        m = _load_run_metrics_for_project(pj)
        if not m:
            continue
        out["metrics"]["runs_with_metrics"] += 1
        out["metrics"]["explore_actions"] += int((m.get("explore") or {}).get("actions") or 0)
        out["metrics"]["context_menus_built"] += int((m.get("context") or {}).get("menus_built") or 0)
        out["metrics"]["single_file_violations"] += int((m.get("single_file") or {}).get("violations") or 0)
        out["metrics"]["shadow_merges"] += int((m.get("shadow_workspace") or {}).get("merged") or 0)
        out["metrics"]["shadow_merge_conflicts"] += int((m.get("shadow_workspace") or {}).get("merge_conflicts") or 0)
        out["metrics"]["changeset_writes"] += int((m.get("changesets") or {}).get("writes_total") or 0)
        out["metrics"]["changeset_artifacts"] += int((m.get("changesets") or {}).get("artifacts_total") or 0)
        out["metrics"]["changeset_merge_conflicts"] += int((m.get("changesets") or {}).get("merge_conflicts") or 0)
        out["metrics"]["gate_failures"] += int((m.get("quality_gates") or {}).get("failed") or 0)
        gov = ((m.get("contracts") or {}).get("governance") or {})
        out["metrics"]["contract_governance_missing"] += int(gov.get("missing_count") or 0)
    for dp in dumps:
        for scn in load_jsonl(dp, limit=dump_limit):
            out["scenarios"] += 1
            kinds[str(scn.get("kind") or "unknown")] += 1
            exits[str(scn.get("exit") if scn.get("exit") is not None else "?")] += 1
            for key in ("task_files", "contract_ids", "world_rule_ids", "changeset_id", "gate", "files", "observation"):
                if scn.get(key):
                    out["fields"][key] += 1
            if scn.get("contract_ids"):
                out["contract_ids_present"] += 1
            if scn.get("changeset_id"):
                out["changeset_ids_present"] += 1
            gate = scn.get("gate") or {}
            if isinstance(gate, dict):
                lvl = gate.get("level") or "?"
                out["gate_levels"][str(lvl)] += 1
    out["kind_dist"] = dict(kinds)
    out["exit_dist"] = dict(exits)
    out["fields"] = dict(out["fields"])
    out["gate_levels"] = dict(out["gate_levels"])
    return out


def _render_source_summary(s):
    lines = ["=" * 60, "replay source summary", "=" * 60]
    lines.append(f"projects        : {s.get('projects', 0)}")
    lines.append(f"failure_dumps   : {s.get('failure_dumps', 0)}")
    lines.append(f"scenarios       : {s.get('scenarios', 0)}")
    lines.append(f"kind_dist       : {s.get('kind_dist', {})}")
    lines.append(f"exit_dist       : {s.get('exit_dist', {})}")
    lines.append(f"field_coverage  : {s.get('fields', {})}")
    lines.append(f"gate_levels     : {s.get('gate_levels', {})}")
    lines.append("-- run metrics --")
    for k, v in (s.get("metrics") or {}).items():
        lines.append(f"  {k:<28}: {v}")
    return "\n".join(lines)


def _majority_threshold(samples: int) -> int:
    """Return the per-scenario majority-pass threshold for N replay samples."""
    samples = max(1, int(samples or 1))
    return (samples // 2) + 1


def _as_int(value, default=None):
    try:
        if value == "" or value is None:
            return default
        return int(value)
    except Exception:
        return default


def _policy_binary(row: dict, policy: str, threshold: int):
    """Collapse one policy/scenario to pass/fail/None for paired tests."""
    ran = _as_int(row.get(policy + "_ran"), 0)
    if ran <= 0:
        return None
    passed = _as_int(row.get(policy + "_pass"), 0)
    return 1 if passed >= threshold else 0


def _binomial_two_sided_p(k: int, n: int) -> float:
    """Exact two-sided binomial p-value for McNemar under p=0.5."""
    if n <= 0:
        return 1.0
    k = min(max(0, int(k)), int(n))
    tail = min(k, n - k)
    prob = sum(math.comb(n, i) for i in range(tail + 1)) / (2 ** n)
    return min(1.0, 2.0 * prob)


def _mcnemar_pair_stats(only_a: int, only_b: int) -> dict:
    discordant = int(only_a or 0) + int(only_b or 0)
    if discordant <= 0:
        chi = 0.0
        p_chi = 1.0
        p_exact = 1.0
    else:
        # Edwards/Yates continuity-corrected McNemar chi-square.
        chi = ((abs(only_a - only_b) - 1) ** 2) / discordant
        # chi-square df=1 survival function: erfc(sqrt(x/2)).
        p_chi = math.erfc(math.sqrt(max(chi, 0.0) / 2.0))
        p_exact = _binomial_two_sided_p(min(only_a, only_b), discordant)
    return {
        "discordant": discordant,
        "chi2_yates": chi,
        "p_chi2_approx": p_chi,
        "p_exact": p_exact,
        "significant_005": bool(p_exact < 0.05),
    }


def replay_pairwise_stats(per_scenario: list, policies: list[str], samples: int) -> dict:
    """Pairwise replay policy comparison over per_scenario rows.

    Each policy/scenario is reduced to binary success by majority pass across
    samples. Rows where either policy did not run are excluded for that pair.
    """
    threshold = _majority_threshold(samples)
    out = {"threshold": threshold, "samples": max(1, int(samples or 1)), "pairs": []}
    policies = [str(p) for p in policies or []]
    rows = list(per_scenario or [])
    for i in range(len(policies)):
        for j in range(i + 1, len(policies)):
            a, b = policies[i], policies[j]
            counts = {"both_pass": 0, "both_fail": 0, f"only_{a}": 0, f"only_{b}": 0,
                      "compared": 0, "skipped": 0}
            by_kind = {}
            for row in rows:
                pa = _policy_binary(row, a, threshold)
                pb = _policy_binary(row, b, threshold)
                kind = str(row.get("kind") or "unknown")
                if pa is None or pb is None:
                    counts["skipped"] += 1
                    continue
                counts["compared"] += 1
                kb = by_kind.setdefault(kind, {"both_pass": 0, "both_fail": 0,
                                               f"only_{a}": 0, f"only_{b}": 0,
                                               "compared": 0})
                kb["compared"] += 1
                if pa and pb:
                    counts["both_pass"] += 1
                    kb["both_pass"] += 1
                elif pa and not pb:
                    counts[f"only_{a}"] += 1
                    kb[f"only_{a}"] += 1
                elif pb and not pa:
                    counts[f"only_{b}"] += 1
                    kb[f"only_{b}"] += 1
                else:
                    counts["both_fail"] += 1
                    kb["both_fail"] += 1
            only_a = counts[f"only_{a}"]
            only_b = counts[f"only_{b}"]
            winner = a if only_a > only_b else (b if only_b > only_a else "tie")
            out["pairs"].append({
                "a": a,
                "b": b,
                "winner": winner,
                "net_wins_for_a": only_a - only_b,
                "counts": counts,
                "by_kind": by_kind,
                "mcnemar": _mcnemar_pair_stats(only_a, only_b),
            })
    return out


def render_pairwise_stats(pairwise: dict) -> str:
    if not pairwise or not pairwise.get("pairs"):
        return ""
    thr = pairwise.get("threshold")
    samples = pairwise.get("samples")
    lines = [f"\n-- pairwise policy comparison (majority pass >= {thr}/{samples}) --"]
    for p in pairwise.get("pairs") or []:
        a, b = p.get("a"), p.get("b")
        c = p.get("counts") or {}
        m = p.get("mcnemar") or {}
        lines.append(
            f"  {a} vs {b}: compared={c.get('compared', 0)} skipped={c.get('skipped', 0)} "
            f"both_pass={c.get('both_pass', 0)} both_fail={c.get('both_fail', 0)} "
            f"only-{a}={c.get('only_' + str(a), 0)} only-{b}={c.get('only_' + str(b), 0)} "
            f"winner={p.get('winner')} "
            f"McNemar exact p={m.get('p_exact', 1.0):.4f} "
            f"chi2_yates={m.get('chi2_yates', 0.0):.2f}"
        )
    return "\n".join(lines)


def evaluate_pairwise_gate(pairwise: dict, *, baseline: str = "", candidate: str = "",
                           min_compared: int = 0, min_net_wins=None,
                           max_p_exact=None, require_significant: bool = False,
                           fail_on_regression: bool = False) -> dict:
    """Evaluate CI-style thresholds over pairwise replay statistics.

    When baseline/candidate are provided, thresholds apply to that directed
    comparison and net wins are measured from the candidate's point of view.
    Without a directed pair, only corpus-level checks such as min_compared can
    be applied to all pairs.
    """
    failures = []
    checks = []
    pairs = list((pairwise or {}).get("pairs") or [])

    def _flt(v):
        try:
            if v is None or v == "":
                return None
            return float(v)
        except Exception:
            return None

    def _int_or_none(v):
        try:
            if v is None or v == "":
                return None
            return int(v)
        except Exception:
            return None

    min_compared = int(min_compared or 0)
    min_net = _int_or_none(min_net_wins)
    max_p = _flt(max_p_exact)
    baseline = str(baseline or "")
    candidate = str(candidate or "")

    directed = bool(baseline and candidate)
    selected = []
    if directed:
        for p in pairs:
            if {p.get("a"), p.get("b")} == {baseline, candidate}:
                selected = [p]
                break
        if not selected:
            failures.append(f"missing pair {baseline} vs {candidate}")
    else:
        selected = pairs

    for p in selected:
        a, b = p.get("a"), p.get("b")
        c = p.get("counts") or {}
        m = p.get("mcnemar") or {}
        compared = int(c.get("compared") or 0)
        p_exact = float(m.get("p_exact") if m.get("p_exact") is not None else 1.0)
        net_a = int(p.get("net_wins_for_a") or 0)
        if directed:
            candidate_net = net_a if a == candidate else -net_a
            label = f"{candidate} vs {baseline}"
        else:
            candidate_net = net_a
            label = f"{a} vs {b}"
        check = {"pair": label, "compared": compared, "candidate_net_wins": candidate_net,
                 "p_exact": p_exact, "passed": True, "failures": []}
        if min_compared and compared < min_compared:
            check["passed"] = False
            check["failures"].append(f"compared {compared} < min_compared {min_compared}")
        if min_net is not None and candidate_net < min_net:
            check["passed"] = False
            check["failures"].append(f"candidate_net_wins {candidate_net} < min_net_wins {min_net}")
        if fail_on_regression and candidate_net < 0:
            check["passed"] = False
            check["failures"].append(f"candidate regressed: net wins {candidate_net} < 0")
        if max_p is not None and p_exact > max_p:
            check["passed"] = False
            check["failures"].append(f"p_exact {p_exact:.6f} > max_p_exact {max_p}")
        if require_significant and p_exact >= 0.05:
            check["passed"] = False
            check["failures"].append(f"p_exact {p_exact:.6f} is not < 0.05")
        checks.append(check)
        failures.extend(check["failures"])

    passed = not failures
    return {"passed": passed, "failures": failures, "checks": checks,
            "baseline": baseline, "candidate": candidate,
            "thresholds": {"min_compared": min_compared, "min_net_wins": min_net,
                           "max_p_exact": max_p, "require_significant": bool(require_significant),
                           "fail_on_regression": bool(fail_on_regression)}}


def render_pairwise_gate(gate: dict) -> str:
    if not gate or not (gate.get("checks") or gate.get("failures")):
        return ""
    status = "PASS" if gate.get("passed") else "FAIL"
    lines = [f"\n-- replay compare gate: {status} --"]
    for c in gate.get("checks") or []:
        st = "PASS" if c.get("passed") else "FAIL"
        lines.append(f"  [{st}] {c.get('pair')}: compared={c.get('compared')} "
                     f"net={c.get('candidate_net_wins')} p_exact={float(c.get('p_exact') or 1.0):.4f}")
        for f in c.get("failures") or []:
            lines.append(f"        - {f}")
    for f in gate.get("failures") or []:
        if not any(f in (c.get("failures") or []) for c in (gate.get("checks") or [])):
            lines.append(f"  - {f}")
    return "\n".join(lines)


def _infer_policies_from_rows(rows: list) -> list[str]:
    names = []
    for row in rows or []:
        for k in row.keys():
            if k.endswith("_pass"):
                p = k[:-5]
                if p and p not in names:
                    names.append(p)
    return names


def t2s(t):
    s = str(t or "")
    for fmt in ("%H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s[:19], fmt)
        except Exception:
            pass
    return None


def _round_of(pj_path):
    parts = pj_path.replace("\\", "/").split("/")
    for seg in parts:
        if seg.startswith("round_"):
            return seg
    return "round_?"


def _arm_of(pj_path):
    parts = pj_path.replace("\\", "/").split("/")
    for seg in parts:
        if seg.startswith(("A_", "B_", "C_", "D_")):
            return seg
    return "arm_?"


def cmd_freeze(args):
    if os.path.isfile(args.src):
        projects = [args.src]
    else:
        projects = sorted(glob.glob(os.path.join(args.src, "**", "project.json"), recursive=True))
    if not projects:
        print(f"no project.json under {args.src}", file=sys.stderr)
        return 2
    scenarios = []
    for pj in projects:
        try:
            d = load_json(pj)
        except Exception as e:
            print(f"[warn] {pj}: {e}", file=sys.stderr)
            continue
        rnd, arm = _round_of(pj), _arm_of(pj)
        th = [e for e in (d.get("test_history") or []) if t2s(e.get("t"))]
        idx = 0
        for h in d.get("history") or []:
            if h.get("event") != "failure_classified":
                continue
            task = h.get("task"); tt = t2s(h.get("t"))
            best = None
            for e in th:
                if e.get("task") != task:
                    continue
                et = t2s(e.get("t"))
                if tt and et and et <= tt and (best is None or et > t2s(best.get("t"))):
                    best = e
            failed = (best or {}).get("failed") or []
            passed = (best or {}).get("passed") or []
            scenarios.append({
                "id": f"{arm}/{rnd}/{task}/{idx}",
                "arm": arm, "round": rnd, "task": task,
                "kind_logged": h.get("kind") or "unknown",
                "confidence_logged": h.get("confidence"),
                "exit_code": (best or {}).get("exit"),
                "level": (best or {}).get("level"),
                "failed_nodeids": list(failed),
                "passed_nodeids": list(passed),
                "paths": h.get("paths") or [],
                "symbols": h.get("symbols") or [],
            })
            idx += 1
    with open(args.out, "w", encoding="utf-8") as f:
        for s in scenarios:
            f.write(json.dumps(s, ensure_ascii=False) + "\n")
    print(f"[freeze] {len(scenarios)} scenarios from {len(projects)} project.json -> {args.out}")
    kinds = Counter(s["kind_logged"] for s in scenarios)
    print("  logged kind dist:", dict(kinds.most_common()))
    return 0


def _load_corpus(path):
    out = []
    with open(path, "r", encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if line:
                out.append(json.loads(line))
    return out


def cmd_check_classifier(args):
    try:
        import failure_classifier as FC
    except Exception as e:
        print(f"cannot import failure_classifier from {SCRIPT_DIR}: {e}", file=sys.stderr)
        return 2
    corpus = _load_corpus(args.corpus)
    recs = []
    for s in corpus:
        try:
            exit_code = int(s.get("exit_code"))
        except Exception:
            exit_code = 0
        failed = s.get("failed_nodeids") or []
        contract = [n for n in failed if "contract" in str(n).replace("\\", "/").lower()]
        ev = FC.FailureEvidence(
            exit_code=exit_code,
            failed_nodeids=list(failed),
            contract_test_failures=contract,
            task_files=s.get("paths") or [],
        )
        new = FC.classify(ev).kind
        old = s.get("kind_logged") or "unknown"
        # A scenario is FAITHFULLY reproducible from frozen structured fields only
        # when its correct kind is driven by exit-code / nodeids (not by error text
        # / traceback / previously-passing, which we do not freeze).
        faithful = (exit_code in (0, 2, 5, 124)) or (exit_code == 1 and not failed)
        recs.append((old, new, exit_code, faithful))

    old_dist = Counter(r[0] for r in recs)
    new_dist = Counter(r[1] for r in recs)
    n_faith = sum(1 for r in recs if r[3])
    unknown_reclass = Counter(r[1] for r in recs if r[0] == "unknown")
    changed_faith = Counter((o, n) for (o, n, _e, f) in recs if f and o != n)
    changed_indic = Counter((o, n) for (o, n, _e, f) in recs if (not f) and o != n)

    print("=" * 60)
    print("replay_bench check-classifier (deterministic, no API)")
    print("=" * 60)
    print(f"scenarios: {len(recs)}   faithful(exit-code-driven): {n_faith}"
          f"   indicative: {len(recs) - n_faith}")
    print("\n-- logged kind (before) --")
    for k, c in old_dist.most_common():
        print(f"  {k:<14}: {c}")
    print("\n-- reclassified kind (current classifier) --")
    for k, c in new_dist.most_common():
        print(f"  {k:<14}: {c}")
    print("\n-- unknown(before) -> now [FAITHFUL: all unknowns are exit 124/2/1] --")
    if sum(unknown_reclass.values()) == 0:
        print("  (no logged unknowns)")
    else:
        for k, c in unknown_reclass.most_common():
            tag = "  <-- fixed" if k != "unknown" else "  (still unknown)"
            print(f"  {k:<14}: {c}{tag}")
    print("\n-- changed classifications, FAITHFUL subset (trustworthy) --")
    if not changed_faith:
        print("  (none)")
    for (o, n), c in sorted(changed_faith.items(), key=lambda x: -x[1]):
        print(f"  {o:<12} -> {n:<12}: {c}")
    print("\n-- changed classifications, INDICATIVE only (NOT trustworthy) --")
    print("   these need raw error text/traceback (not frozen); interface/contract/")
    print("   integration/regression are under-detected here. Use replay-repair or a")
    print("   richer freeze (live run failure dump) for full fidelity.")
    if not changed_indic:
        print("  (none)")
    for (o, n), c in sorted(changed_indic.items(), key=lambda x: -x[1]):
        print(f"  {o:<12} -> {n:<12}: {c}")
    print("=" * 60)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump({
                "n": len(recs), "faithful": n_faith,
                "old_dist": dict(old_dist), "new_dist": dict(new_dist),
                "unknown_reclass": dict(unknown_reclass),
                "changed_faithful": {f"{o}->{n}": c for (o, n), c in changed_faith.items()},
                "changed_indicative": {f"{o}->{n}": c for (o, n), c in changed_indic.items()},
            }, f, ensure_ascii=False, indent=2)
        print(f"[json] wrote {args.json_out}")
    return 0


# ---- policy presets: reuse the framework's OWN machinery, only toggle context policy ----
_COMMON = dict(repair_mode="classifier", changeset_repair=True, quality_gates=True,
               interfaces=True, replan=True, task_sandbox=True, structured_contracts=True)
POLICIES = {
    "floor": dict(_COMMON, broker=False),    # == A/B arm A (broker off)
    "broker": dict(_COMMON, broker=True),    # == A/B arm B (broker on)
    "legacy": dict(repair_mode="legacy", changeset_repair=False, quality_gates=False,
                   interfaces=False, replan=False, task_sandbox=False,
                   structured_contracts=False, broker=False),
}


def _mock_responder(messages, model):
    return os.environ.get("N2A_MOCK_REPLY", "DONE")


def _build_client(use_mock, min_concurrency=1):
    from n2a_client import N2AClient, ClientConfig, MockClient
    if use_mock:
        return MockClient(_mock_responder)
    # scenario-level parallelism only helps if the client actually PERMITS that many
    # concurrent requests. hard cap = min(max_concurrency, account_count), so bump BOTH
    # to at least --workers, otherwise workers>4 gives no speedup.
    par = max(int(os.environ.get("N2A_PARALLEL", "4")), min_concurrency)
    acc = max(int(os.environ.get("N2A_ACCOUNTS", "4")), min_concurrency)
    # CRUCIAL: the adaptive gate defaults to start=2 and only +1 per 6 successes, so a
    # short run never ramps up and --workers appears to do nothing. Start it HOT at the
    # ceiling; AIMD will still halve on real capacity errors, so this self-corrects.
    start = int(os.environ.get("N2A_START", str(par)))
    cfg = ClientConfig(
        base_url=os.environ.get("N2A_BASE_URL", "http://127.0.0.1:8000/v1"),
        api_key=os.environ.get("N2A_KEY", ""),
        account_count=acc,
        max_concurrency=par,
        start_concurrency=start,
        dispatch_spacing_sec=float(os.environ.get("N2A_SPACING", "0")),
        timeout_sec=int(os.environ.get("N2A_TIMEOUT", "300")),
    )
    return N2AClient(cfg)


def _models():
    return (os.environ.get("N2A_LEAD_MODEL", "gemini-3.5-flash"),
            os.environ.get("N2A_REVIEWER_MODEL", "gpt-5.6-sol"),
            os.environ.get("N2A_CONVERTER_MODEL", "gpt-5.2"))


def _replay_tmproot():
    r"""Where to put throwaway replay scratch dirs.

    Goal = ZERO physical disk writes for data we delete anyway. pytest runs as a
    real subprocess, so the files must live on a real path -> use a RAM-backed FS:
      - explicit override via N2A_REPLAY_TMPDIR (point at a RAM disk, e.g. R:\ on Windows)
      - else Linux tmpfs at /dev/shm if present
      - else None (system temp; NOT RAM -> real disk writes)
    """
    d = os.environ.get("N2A_REPLAY_TMPDIR")
    if d:
        try:
            os.makedirs(d, exist_ok=True)
            return d
        except Exception as e:
            print(f"  [warn] N2A_REPLAY_TMPDIR={d!r} unusable ({e}); falling back", flush=True)
    r = os.environ.get("N2A_RAMROOT", "").strip()
    if r:
        try:
            os.makedirs(r, exist_ok=True)
            return r
        except Exception:
            pass
    if os.path.isdir("/dev/shm"):
        return "/dev/shm"
    return None


def _replay_one(scn, project_json, policy_name, client, samples, models, max_steps):
    """Replay ONE frozen failure under one policy, `samples` times. Returns (pass, ran)
    or None if the task cannot be reconstructed."""
    import tempfile, shutil
    from project import ProjectState, STATUS_REWORK
    from tools import Workspace
    from orchestrator import Orchestrator
    flags = POLICIES[policy_name]
    passes = 0
    ran = 0
    for _ in range(samples):
        tmp = tempfile.mkdtemp(prefix="replay_", dir=_replay_tmproot())
        try:
            for rel, content in (scn.get("files") or {}).items():
                fp = os.path.join(tmp, rel)
                os.makedirs(os.path.dirname(fp) or tmp, exist_ok=True)
                with open(fp, "w", encoding="utf-8") as f:
                    f.write(content)
            shutil.copyfile(project_json, os.path.join(tmp, "project.json"))
            state = ProjectState.load_or_create(os.path.join(tmp, "project.json"), goal="")
            task = state.get(scn.get("task"))
            if task is None:
                return None
            task.status = STATUS_REWORK
            task.attempts = 0
            task.superseded_by = ""
            task.feedback = scn.get("observation") or ""
            ws = Workspace(tmp)
            m = models
            orch = Orchestrator(
                client, ws, state,
                lead_model=m[0], reviewer_model=m[1], converter_model=m[2],
                max_steps_per_task=max_steps, max_attempts=99, max_llm_calls=10**9,
                max_parallel=1, transcript_full_messages=False,
                disk_logging=False, **flags)
            try:
                orch._work_task(task)
            except Exception:
                pass  # a throwing repair attempt counts as non-pass
            try:
                code, _out, _gate = orch._run_quality_gates(task)
            except Exception:
                code = 1
            ran += 1
            if code == 0:
                passes += 1
        finally:
            shutil.rmtree(tmp, ignore_errors=True)
    return (passes, ran)


def _run_scenario(scn, pj, policies, client, samples, models, max_steps):
    """Replay one scenario under every policy. Pure w.r.t. shared state (own tmp dir
    per _replay_one; client is thread-safe) so it is safe to run in a thread pool."""
    out = {"id": scn.get("id"), "kind": scn.get("kind", "?"), "policies": {}}
    for p in policies:
        out["policies"][p] = _replay_one(scn, pj, p, client, samples, models, max_steps)
    return out


def cmd_replay_repair(args):
    import glob as _glob
    if getattr(args, "tmpdir", None):
        os.environ["N2A_REPLAY_TMPDIR"] = args.tmpdir
    if os.path.isfile(args.corpus):
        dumps = [args.corpus]
    else:
        dumps = sorted(_glob.glob(os.path.join(args.corpus, "**", "failure_dump.jsonl"),
                                  recursive=True))
    if not dumps:
        print(f"no failure_dump.jsonl found under {args.corpus}", file=sys.stderr)
        print("(run the framework once \u2014 dump is default-on \u2014 to generate it)", file=sys.stderr)
        return 2
    policies = [p.strip() for p in args.policy.split(",") if p.strip()]
    for p in policies:
        if p not in POLICIES:
            print(f"unknown policy {p!r}; choose from {list(POLICIES)}", file=sys.stderr)
            return 2
    kinds = set(k.strip() for k in (args.kinds or "").split(",") if k.strip())
    workers = max(1, int(getattr(args, "workers", 1) or 1))
    client = _build_client(args.mock, min_concurrency=workers)
    models = _models()
    scenarios = []
    for dpath in dumps:
        pj = os.path.join(os.path.dirname(dpath), "project.json")
        if not os.path.exists(pj):
            print(f"[skip] {dpath}: sibling project.json not found", file=sys.stderr)
            continue
        with open(dpath, "r", encoding="utf-8-sig") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    scn = json.loads(line)
                except Exception:
                    continue
                if kinds and scn.get("kind") not in kinds:
                    continue
                scenarios.append((scn, pj))
    if args.limit:
        scenarios = scenarios[:args.limit]
    print("=" * 60)
    print("replay_bench replay-repair (single-step LLM replay)")
    print("=" * 60)
    print(f"scenarios: {len(scenarios)}   policies: {policies}   samples: {args.samples}"
          f"   workers: {workers}   client: {'MOCK' if args.mock else 'N2AClient'}")
    _root = _replay_tmproot()
    if _root:
        # 把本进程及 pytest 子进程的临时目录也钉到内存盘，避免 tmp_path/basetemp 漏到硬盘。
        try:
            import tempfile as _tf
            _tf.tempdir = _root
            os.environ["TMPDIR"] = _root
            os.environ["TMP"] = _root
            os.environ["TEMP"] = _root
        except Exception:
            pass
    _ram = bool(_root)
    print(f"   scratch: {_root or '<system temp>'}   {'(RAM, zero disk writes)' if _ram else '(ON DISK - set --tmpdir or N2A_RAMROOT to a RAM disk for zero writes)'}")
    if not scenarios:
        return 0
    source_summary = replay_source_summary(args.corpus)
    results = {p: {"pass": 0, "ran": 0, "skipped": 0} for p in policies}
    per_kind = {p: {} for p in policies}
    per_scenario = []
    total = len(scenarios)

    def _apply(out):
        k = out["kind"]
        row = {"id": out["id"], "kind": k}
        for p in policies:
            r = out["policies"][p]
            if r is None:
                results[p]["skipped"] += 1
                row[p + "_pass"] = ""
                row[p + "_ran"] = 0
                continue
            passes, ran = r
            results[p]["pass"] += passes
            results[p]["ran"] += ran
            d = per_kind[p].setdefault(k, [0, 0])
            d[0] += passes
            d[1] += ran
            row[p + "_pass"] = passes
            row[p + "_ran"] = ran
        per_scenario.append(row)

    if workers <= 1:
        for i, (scn, pj) in enumerate(scenarios, 1):
            out = _run_scenario(scn, pj, policies, client, args.samples, models, args.max_steps)
            _apply(out)
            print(f"  [{i}/{total}] {out['id']} kind={out['kind']} done", flush=True)
    else:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        done_n = 0
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_run_scenario, scn, pj, policies, client,
                              args.samples, models, args.max_steps)
                    for (scn, pj) in scenarios]
            for fut in as_completed(futs):
                out = fut.result()
                _apply(out)
                done_n += 1
                print(f"  [{done_n}/{total}] {out['id']} kind={out['kind']} done", flush=True)
    print("\n-- repair success rate by policy --")
    for p in policies:
        r = results[p]
        rate = (100.0 * r["pass"] / r["ran"]) if r["ran"] else 0.0
        print(f"  {p:<8}: {r['pass']}/{r['ran']} = {rate:.1f}%   (skipped {r['skipped']})")
    print("\n-- by failure kind --")
    for p in policies:
        print(f"  [{p}]")
        for k, (pa, ra) in sorted(per_kind[p].items()):
            rate = (100.0 * pa / ra) if ra else 0.0
            print(f"    {k:<12}: {pa}/{ra} = {rate:.1f}%")
    print("=" * 60)
    pairwise = replay_pairwise_stats(per_scenario, policies, args.samples)
    rendered_pairwise = render_pairwise_stats(pairwise)
    if rendered_pairwise:
        print(rendered_pairwise)
    gate = evaluate_pairwise_gate(
        pairwise,
        baseline=getattr(args, "baseline", ""),
        candidate=getattr(args, "candidate", ""),
        min_compared=getattr(args, "min_compared", 0),
        min_net_wins=getattr(args, "min_net_wins", None),
        max_p_exact=getattr(args, "max_p_exact", None),
        require_significant=bool(getattr(args, "require_significant", False)),
        fail_on_regression=bool(getattr(args, "fail_on_regression", False)),
    )
    rendered_gate = render_pairwise_gate(gate)
    if rendered_gate:
        print(rendered_gate)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump({"results": results,
                       "per_kind": {p: dict(per_kind[p]) for p in policies},
                       "source_summary": source_summary,
                       "per_scenario": per_scenario,
                       "pairwise": pairwise,
                       "gate": gate},
                      f, ensure_ascii=False, indent=2)
        print(f"[json] wrote {args.json_out}")

    # 逐场景配对输出（同一批场景下每个策略的 pass/ran），供 McNemar 配对检验。
    if getattr(args, "csv", None):
        import csv as _csv
        cols = ["id", "kind"]
        for p in policies:
            cols += [p + "_pass", p + "_ran"]
        with open(args.csv, "w", encoding="utf-8", newline="") as f:
            w = _csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            for row in per_scenario:
                w.writerow(row)
        print(f"[csv] wrote {args.csv}  ({len(per_scenario)} scenarios x {len(policies)} policies)")

    return 0 if gate.get("passed", True) else 1


def cmd_compare(args):
    """Analyze an existing replay-repair JSON/CSV without re-running LLM calls."""
    rows = []
    policies = []
    if str(args.src).lower().endswith(".csv"):
        import csv as _csv
        with open(args.src, "r", encoding="utf-8-sig", newline="") as f:
            rows = list(_csv.DictReader(f))
        policies = [p.strip() for p in (args.policy or "").split(",") if p.strip()] or _infer_policies_from_rows(rows)
    else:
        data = load_json(args.src)
        rows = list(data.get("per_scenario") or [])
        policies = [p.strip() for p in (args.policy or "").split(",") if p.strip()]
        if not policies:
            if isinstance(data.get("results"), dict):
                policies = list(data.get("results") or {})
            else:
                policies = _infer_policies_from_rows(rows)
    pairwise = replay_pairwise_stats(rows, policies, int(args.samples or 1))
    rendered = render_pairwise_stats(pairwise)
    print(rendered or "no pairwise comparisons available")
    gate = evaluate_pairwise_gate(
        pairwise,
        baseline=getattr(args, "baseline", ""),
        candidate=getattr(args, "candidate", ""),
        min_compared=getattr(args, "min_compared", 0),
        min_net_wins=getattr(args, "min_net_wins", None),
        max_p_exact=getattr(args, "max_p_exact", None),
        require_significant=bool(getattr(args, "require_significant", False)),
        fail_on_regression=bool(getattr(args, "fail_on_regression", False)),
    )
    rendered_gate = render_pairwise_gate(gate)
    if rendered_gate:
        print(rendered_gate)
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            out = dict(pairwise)
            out["gate"] = gate
            json.dump(out, f, ensure_ascii=False, indent=2)
        print(f"[json] wrote {args.json_out}")
    return 0 if gate.get("passed", True) else 1


def cmd_summarize(args):
    """API-free replay input summary.

    Combines the durable RUN_METRICS view with failure_dump.jsonl field coverage
    so context-policy experiments can tell whether they are comparing against a
    high-fidelity corpus or an older, thinner dump.
    """
    s = replay_source_summary(args.src, dump_limit=int(getattr(args, "limit", 0) or 0))
    print(_render_source_summary(s))
    if args.json_out:
        with open(args.json_out, "w", encoding="utf-8") as f:
            json.dump(s, f, ensure_ascii=False, indent=2)
        print(f"[json] wrote {args.json_out}")
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(description="replay benchmark (guide \u00a722)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p1 = sub.add_parser("freeze", help="freeze failure scenarios from project.json tree")
    p1.add_argument("src")
    p1.add_argument("-o", "--out", default="corpus.jsonl")
    p1.set_defaults(func=cmd_freeze)
    p2 = sub.add_parser("check-classifier", help="deterministic classifier replay (no API)")
    p2.add_argument("corpus")
    p2.add_argument("--json", dest="json_out", default=None)
    p2.set_defaults(func=cmd_check_classifier)
    p3 = sub.add_parser("replay-repair", help="single-step LLM repair replay under context policies")
    p3.add_argument("corpus", help="failure_dump.jsonl OR a dir containing them")
    p3.add_argument("--policy", default="floor,broker", help="comma list: floor,broker,legacy")
    p3.add_argument("--samples", type=int, default=2, help="LLM samples per scenario (variance)")
    p3.add_argument("--limit", type=int, default=0, help="cap number of scenarios (0=all)")
    p3.add_argument("--kinds", default="", help="only these failure kinds (comma list)")
    p3.add_argument("--max-steps", dest="max_steps", type=int, default=4)
    p3.add_argument("--workers", type=int, default=1,
                    help="scenario-level parallelism (auto-raises client concurrency to match)")
    p3.add_argument("--tmpdir", default=None,
                    help=("scratch dir for throwaway replay files; point at a RAM disk "
                         r"(Linux: auto /dev/shm; Windows: create a RAM disk e.g. R:\\ and pass it) for ZERO disk writes"))
    p3.add_argument("--mock", action="store_true", help="offline MockClient (plumbing test)")
    p3.add_argument("--json", dest="json_out", default=None)
    p3.add_argument("--csv", default=None,
                    help="逐场景配对结果 CSV（供 McNemar 配对检验）")
    p3.add_argument("--baseline", default="", help="baseline policy for CI gate, e.g. floor")
    p3.add_argument("--candidate", default="", help="candidate policy for CI gate, e.g. broker")
    p3.add_argument("--min-compared", dest="min_compared", type=int, default=0,
                    help="fail if compared paired scenarios are fewer than this")
    p3.add_argument("--min-net-wins", dest="min_net_wins", type=int, default=None,
                    help="fail if candidate net wins vs baseline are below this")
    p3.add_argument("--max-p-exact", dest="max_p_exact", type=float, default=None,
                    help="fail if McNemar exact p-value is above this")
    p3.add_argument("--require-significant", action="store_true",
                    help="fail unless McNemar exact p-value is < 0.05")
    p3.add_argument("--fail-on-regression", action="store_true",
                    help="fail if candidate has negative net wins vs baseline")
    p3.set_defaults(func=cmd_replay_repair)
    p4 = sub.add_parser("summarize", help="summarize RUN_METRICS + failure_dump replay inputs")
    p4.add_argument("src", help="project.json, failure_dump.jsonl, or directory")
    p4.add_argument("--json", dest="json_out", default=None)
    p4.add_argument("--limit", type=int, default=0, help="cap scenarios scanned per dump (0=all)")
    p4.set_defaults(func=cmd_summarize)
    p5 = sub.add_parser("compare", help="pairwise compare replay-repair JSON/CSV outputs")
    p5.add_argument("src", help="replay-repair --json output or --csv output")
    p5.add_argument("--policy", default="", help="optional comma list; defaults to detected policies")
    p5.add_argument("--samples", type=int, default=2, help="samples used in replay-repair")
    p5.add_argument("--json", dest="json_out", default=None)
    p5.add_argument("--baseline", default="", help="baseline policy for CI gate, e.g. floor")
    p5.add_argument("--candidate", default="", help="candidate policy for CI gate, e.g. broker")
    p5.add_argument("--min-compared", dest="min_compared", type=int, default=0,
                    help="fail if compared paired scenarios are fewer than this")
    p5.add_argument("--min-net-wins", dest="min_net_wins", type=int, default=None,
                    help="fail if candidate net wins vs baseline are below this")
    p5.add_argument("--max-p-exact", dest="max_p_exact", type=float, default=None,
                    help="fail if McNemar exact p-value is above this")
    p5.add_argument("--require-significant", action="store_true",
                    help="fail unless McNemar exact p-value is < 0.05")
    p5.add_argument("--fail-on-regression", action="store_true",
                    help="fail if candidate has negative net wins vs baseline")
    p5.set_defaults(func=cmd_compare)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
