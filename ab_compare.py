"""
一键 A/B 对照：在同一题目、同一模型/并行配置下，对比两种上下文策略：
  A = legacy （P0 之前的 repair：修复步只带目标文件，不注入地板）
  B = floor  （P0 确定性地板：WORLD_SPEC + 契约 + 依赖签名）
默认对照 = P1（classifier，变更集关）vs P2（classifier，变更集开）：
  A = P1 （失败定向上下文，N2A_CHANGESET=0）
  B = P2 （在 P1 之上再开变更集/快照回滚，N2A_CHANGESET=1）
唯一变量 = N2A_CHANGESET；其余一切（模型/并行/题目/账号/repair 模式）保持一致。
如需对照其它层（如 P0 floor vs P1），用 --arm-a/--arm-b 指定 repair 模式（进阶）。

底层复用 stress_runner.py：每个 arm 跑 N 轮独立 project_ws，然后解析每轮
project.json 与 manifest 汇总指标，打印对照表并落盘报告。

用法（Windows CMD / *nix 通用）：
  set N2A_KEY=...            # API 密钥（--dry-run 不需要）
  set N2A_ACCOUNTS=8
  set N2A_LEAD_MODEL=opus-4.8
  set N2A_REVIEWER_MODEL=gpt-5.6-sol
  python ab_compare.py --rounds 3 --parallel --workers 3

  # 先离线验证脚本连线（不烧 API）：
  python ab_compare.py --rounds 2 --dry-run

产物（默认 ab_runs/ 下）：
  ab_runs/A_legacy/ ...      # stress_runner 的完整产物（terminal.log / project.json / transcript.jsonl）
  ab_runs/B_floor/  ...
  ab_runs/ab_report.json     # 机器可读汇总
  ab_runs/ab_report.md       # 人可读对照表
  ab_compare_<stamp>.zip     # 两个 arm 产物 + 报告

注：本脚本不写死任何模型，模型/账号均从环境变量透传给两个 arm；
只注入 N2A_REPAIR_MODE 以隔离“地板 vs 无地板”这一个变量。
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Optional

# 本进程输出固定 UTF-8，避免 Windows 控制台打印中文报错。
for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# 与 stress_runner 保持同一套失败事件定义；导入失败则用内置副本。
try:
    from stress_runner import FAILURE_EVENTS  # type: ignore
except Exception:
    FAILURE_EVENTS = {
        "rejected", "review_skipped_test_failed", "coder_no_actions",
        "coder_refusal", "coder_convert", "coder_syntax_error",
        "task_exception", "task_api_error", "chat_error_stop",
    }

DONE = "done"
BLOCKED = "blocked"
# repair_mode 可选值：legacy(无地板) / floor(P0 确定性地板) / classifier(P1 失败定向)
VALID_MODES = {"legacy", "floor", "classifier"}
# 默认对照：floor(P0) vs classifier(P1)，用于度量 P1 分类器的边际价值。
# 默认对照 = P3(classifier+变更集+质量闸门，接口治理关) vs P4(在 P3 之上再开接口治理)；
# 唯一变量 = N2A_INTERFACES。历史对照（P1vsP2、P2vsP3）可用 --changeset-* / --gates-* 手动指定。
DEFAULT_ARM_A = "classifier"
DEFAULT_ARM_B = "classifier"
DEFAULT_CS_A = 1   # both arms: changeset on
DEFAULT_CS_B = 1
DEFAULT_QG_A = 1   # both arms: quality gates on
DEFAULT_QG_B = 1
DEFAULT_IF_A = 1   # both arms: interface governance on (P5 & P6)
DEFAULT_IF_B = 1
DEFAULT_RP_A = 1   # both arms: dynamic replanning on (P5 & P6)
DEFAULT_RP_B = 1
DEFAULT_BROKER_A = 0   # A = P5 (context broker OFF)
DEFAULT_BROKER_B = 1   # B = P6 (context broker ON)  <- the only variable


def _ramroot_join(subdir):
    """When N2A_RAMROOT is set (a RAM disk, e.g. R:\\ or /dev/shm), default output roots
    live on it so every run writes to RAM (zero disk writes). Else keep the old relative dir."""
    import os as _os
    r = _os.environ.get("N2A_RAMROOT", "").strip()
    return _os.path.join(r, subdir) if r else subdir


def _now_stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _build_stress_cmd(args: argparse.Namespace, arm_name: str, mode: str,
                      changeset: bool = False, qgates: bool = False,
                      interfaces: bool = False, replan: bool = False,
                      broker: bool = False) -> list:
    arm_out = str((Path(args.out_dir) / arm_name).resolve())
    cmd = [
        args.python, str(Path(args.stress_py).resolve()),
        "--rounds", str(args.rounds),
        "--out-dir", arm_out,
        "--zip", f"{arm_name}_results.zip",
        "--run-py", str(Path(args.run_py).resolve()),
        "--python", args.python,
        "--max-failures", str(args.max_failures),
        "--clean",
        "--env", f"N2A_REPAIR_MODE={mode}",
        "--env", f"N2A_CHANGESET={'1' if changeset else '0'}",
        "--env", f"N2A_QUALITY_GATES={'1' if qgates else '0'}",
        "--env", f"N2A_INTERFACES={'1' if interfaces else '0'}",
        "--env", f"N2A_REPLAN={'1' if replan else '0'}",
        "--env", f"N2A_BROKER={'1' if broker else '0'}",
        "--env", "N2A_TASK_SANDBOX=1",
        "--env", "N2A_STRUCTURED_CONTRACTS=1",
    ]
    if args.parallel:
        cmd.append("--parallel")
        if args.workers > 0:
            cmd += ["--workers", str(args.workers)]
    if args.goal_file:
        cmd += ["--goal-file", str(Path(args.goal_file).resolve())]
    if args.dry_run:
        cmd.append("--dry-run")
    if args.include_debug:
        cmd.append("--include-debug")
    if args.echo:
        cmd.append("--echo")
    # 透传额外环境变量（两个 arm 完全一致），不包含 repair mode。
    for item in args.env or []:
        cmd += ["--env", item]
    return cmd


def _run_arm(args: argparse.Namespace, arm_name: str, mode: str,
             changeset: bool = False, qgates: bool = False,
             interfaces: bool = False, replan: bool = False,
             broker: bool = False) -> int:
    cmd = _build_stress_cmd(args, arm_name, mode, changeset, qgates, interfaces, replan, broker)
    print(f"\n===== [ARM {arm_name}] N2A_REPAIR_MODE={mode} N2A_CHANGESET={'1' if changeset else '0'} N2A_QUALITY_GATES={'1' if qgates else '0'} N2A_INTERFACES={'1' if interfaces else '0'} N2A_REPLAN={'1' if replan else '0'} N2A_BROKER={'1' if broker else '0'} =====", flush=True)
    print("  " + " ".join(cmd), flush=True)
    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    proc = subprocess.Popen(
        cmd, cwd=str(Path(args.run_py).resolve().parent),
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, encoding="utf-8", errors="replace", bufsize=1,
    )
    assert proc.stdout is not None
    for line in proc.stdout:
        print(f"[{arm_name}] " + line, end="", flush=True)
    proc.wait()
    return proc.returncode or 0


def _safe_load_json(path: Path) -> Optional[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None


def _collect_arm_metrics(args: argparse.Namespace, arm_name: str) -> dict:
    """从 arm 输出目录解析每轮 project.json 与 manifest，汇总指标。"""
    arm_dir = (Path(args.out_dir) / arm_name).resolve()
    manifest = _safe_load_json(arm_dir / "manifest.json") or {}
    manifest_results = {r.get("round"): r for r in manifest.get("results", [])
                        if isinstance(r, dict)}

    rounds = 0
    completed_rounds = 0        # 该轮所有任务都 done
    total_tasks = 0
    done_tasks = 0
    first_pass_done = 0         # done 且 attempts <= 1
    blocked_tasks = 0
    attempts_sum_done = 0
    event_counts: dict[str, int] = {e: 0 for e in sorted(FAILURE_EVENTS)}
    failure_kinds: dict[str, int] = {}
    # P4：接口治理可观测量。interface_change_request=受控接口变更申请次数；
    # interface_frozen=接口冻结次数；contract_caught=被结构契约测试(L2)点名捕获的回归次数。
    iface_events: dict[str, int] = {
        "interface_frozen": 0, "interface_change_request": 0,
        "interface_freeze_error": 0, "reviewer_interface_change_required": 0,
        "contract_updated": 0, "replan_request": 0,
        "replan_applied": 0,
    }
    contract_caught = 0
    llm_calls_list: list[int] = []
    elapsed_list: list[float] = []
    per_round: list[dict] = []

    for round_dir in sorted(arm_dir.glob("round_*")):
        pj = round_dir / "project_ws" / "project.json"
        data = _safe_load_json(pj)
        if data is None:
            continue
        rounds += 1
        tasks = [t for t in data.get("tasks", []) if isinstance(t, dict)]
        n_tasks = len(tasks)
        total_tasks += n_tasks
        n_done = sum(1 for t in tasks if t.get("status") == DONE)
        done_tasks += n_done
        n_blocked = sum(1 for t in tasks if t.get("status") == BLOCKED)
        blocked_tasks += n_blocked
        for t in tasks:
            if t.get("status") == DONE:
                att = int(t.get("attempts", 0) or 0)
                attempts_sum_done += att
                if att <= 1:
                    first_pass_done += 1
        all_done = n_tasks > 0 and n_done == n_tasks
        if all_done:
            completed_rounds += 1
        for h in data.get("history", []):
            if not isinstance(h, dict):
                continue
            ev = h.get("event")
            if ev in event_counts:
                event_counts[ev] += 1
            elif ev == "failure_classified":
                # P1：确定性失败归因的类型分布（邀 A/B 观测 interface/integration/regression 等占比）
                k = str(h.get("kind", "unknown"))
                failure_kinds[k] = failure_kinds.get(k, 0) + 1
            if ev in iface_events:
                iface_events[ev] += 1
            # P4：L2 闸门里被结构契约测试点名捕获的回归（本可能被 mock 掩盖）。
            if ev == "gate_failed" and h.get("level") == "L2" and (h.get("contract") or []):
                contract_caught += 1

        # 从 round 目录号�� manifest 里的 llm_calls / 耗时
        try:
            rno = int(round_dir.name.split("_")[-1])
        except ValueError:
            rno = None
        mr = manifest_results.get(rno, {}) if rno is not None else {}
        if mr.get("llm_calls_seen") is not None:
            llm_calls_list.append(int(mr.get("llm_calls_seen") or 0))
        if mr.get("elapsed_sec") is not None:
            elapsed_list.append(float(mr.get("elapsed_sec") or 0.0))

        per_round.append({
            "round": rno,
            "tasks": n_tasks,
            "done": n_done,
            "blocked": n_blocked,
            "all_done": all_done,
            "status": mr.get("status", ""),
        })

    def _rate(num: int, den: int) -> float:
        return round(num / den, 4) if den else 0.0

    def _mean(xs: list) -> float:
        return round(sum(xs) / len(xs), 2) if xs else 0.0

    return {
        "arm": arm_name,
        "rounds": rounds,
        "completed_rounds": completed_rounds,
        "completion_rate": _rate(completed_rounds, rounds),
        "total_tasks": total_tasks,
        "done_tasks": done_tasks,
        "task_success_rate": _rate(done_tasks, total_tasks),
        "first_pass_done": first_pass_done,
        "first_pass_rate": _rate(first_pass_done, done_tasks),
        "mean_attempts_per_done": _mean([attempts_sum_done] ) if False else (
            round(attempts_sum_done / done_tasks, 2) if done_tasks else 0.0),
        "blocked_tasks": blocked_tasks,
        "blocked_rate": _rate(blocked_tasks, total_tasks),
        "rework_events_total": sum(event_counts.values()),
        "event_counts": event_counts,
        "failure_kinds": failure_kinds,
        "failure_classified_total": sum(failure_kinds.values()),
        "interface_events": iface_events,
        "interface_change_requests": iface_events["interface_change_request"],
        "interfaces_frozen": iface_events["interface_frozen"],
        "contract_caught_regressions": contract_caught,
        "replanned_tasks": iface_events["replan_applied"],
        "mean_llm_calls": _mean(llm_calls_list),
        "mean_elapsed_sec": _mean(elapsed_list),
        "per_round": per_round,
    }


def _fmt(v) -> str:
    if isinstance(v, float):
        return f"{v:.4f}" if v < 1 and v > 0 else f"{v:g}"
    return str(v)


def _delta(a, b) -> str:
    try:
        d = float(b) - float(a)
    except (TypeError, ValueError):
        return ""
    sign = "+" if d > 0 else ""
    return f"{sign}{d:g}"


def _build_report(a: dict, b: dict, name_a: str = "A", name_b: str = "B") -> str:
    # A 作基线，B 为新版；Δ = B - A。arm 名由调用方传入。
    rows = [
        ("轮数 rounds", "rounds"),
        ("全部完成轮数 completed_rounds", "completed_rounds"),
        ("整项完成率 completion_rate", "completion_rate"),
        ("任务总数 total_tasks", "total_tasks"),
        ("完成任务 done_tasks", "done_tasks"),
        ("任务成功率 task_success_rate", "task_success_rate"),
        ("首次通过率 first_pass_rate", "first_pass_rate"),
        ("均尝试/完成任务 mean_attempts_per_done", "mean_attempts_per_done"),
        ("阻塞任务 blocked_tasks", "blocked_tasks"),
        ("阻塞率 blocked_rate", "blocked_rate"),
        ("返工/失败事件总数 rework_events_total", "rework_events_total"),
        ("均 LLM 调用 mean_llm_calls", "mean_llm_calls"),
        ("均耗时秒 mean_elapsed_sec", "mean_elapsed_sec"),
    ]
    lines = []
    lines.append(f"# A/B 对照报告（{name_a} vs {name_b}）")
    lines.append("")
    lines.append(f"生成时间：{datetime.now().isoformat(timespec='seconds')}")
    lines.append("")
    lines.append(f"Δ = {name_b} - {name_a}（成功类指标越大越好；阻塞/返工/尝试类越小越好）。")
    lines.append("")
    lines.append(f"| 指标 | {name_a} | {name_b} | Δ(B-A) |")
    lines.append("|---|---|---|---|")
    for label, key in rows:
        av, bv = a.get(key), b.get(key)
        lines.append(f"| {label} | {_fmt(av)} | {_fmt(bv)} | {_delta(av, bv)} |")
    lines.append("")
    lines.append("## 失败/返工事件分类（越小越好）")
    lines.append("")
    lines.append(f"| 事件 | {name_a} | {name_b} | Δ(B-A) |")
    lines.append("|---|---|---|---|")
    all_events = sorted(set(a.get("event_counts", {})) | set(b.get("event_counts", {})))
    for e in all_events:
        av = a.get("event_counts", {}).get(e, 0)
        bv = b.get("event_counts", {}).get(e, 0)
        lines.append(f"| {e} | {av} | {bv} | {_delta(av, bv)} |")
    lines.append("")
    lines.append("## 失败归因类型分布（P1 分类器；interface/integration/regression 下降为佳）")
    lines.append("")
    ka = a.get("failure_kinds", {}) or {}
    kb = b.get("failure_kinds", {}) or {}
    if not ka and not kb:
        lines.append("（本次无 failure_classified 事件：要么未触发测试失败，要么运行的是未升级的版本。）")
    else:
        lines.append(f"| 失败类型 | {name_a} | {name_b} | Δ(B-A) |")
        lines.append("|---|---|---|---|")
        all_kinds = sorted(set(ka) | set(kb))
        for k in all_kinds:
            av, bv = ka.get(k, 0), kb.get(k, 0)
            lines.append(f"| {k} | {av} | {bv} | {_delta(av, bv)} |")
        lines.append(f"| 合计 total | {sum(ka.values())} | {sum(kb.values())} | "
                     f"{_delta(sum(ka.values()), sum(kb.values()))} |")
    lines.append("")
    lines.append("## 接口治理（P4；接口冻结/结构契约测试/受控变更）")
    lines.append("")
    iface_rows = [
        ("接口冻结次数 interfaces_frozen", "interfaces_frozen"),
        ("受控接口变更申请 interface_change_requests", "interface_change_requests"),
        ("契约测试捕获回归 contract_caught_regressions", "contract_caught_regressions"),
    ]
    lines.append(f"| 指标 | {name_a} | {name_b} | Δ(B-A) |")
    lines.append("|---|---|---|---|")
    for label, key in iface_rows:
        av, bv = a.get(key, 0), b.get(key, 0)
        lines.append(f"| {label} | {_fmt(av)} | {_fmt(bv)} | {_delta(av, bv)} |")
    lines.append("")
    lines.append("> 预期：P4 开启后 interface 类失败应下降，contract_caught_regressions 上升（本被 mock 掩盖的漂移被提前点名），"
                 "受控变更取代静默破坏。")
    lines.append("")
    lines.append("## 动态重规划（P5；卡死任务的局部拆分/supersede/自动重开）")
    lines.append("")
    replan_rows = [
        ("重规划应用次数 replanned_tasks", "replanned_tasks"),
        ("重规划请求次数 replan_request", None),
    ]
    lines.append(f"| 指标 | {name_a} | {name_b} | Δ(B-A) |")
    lines.append("|---|---|---|---|")
    for label, key in replan_rows:
        if key is None:
            av = a.get("interface_events", {}).get("replan_request", 0)
            bv = b.get("interface_events", {}).get("replan_request", 0)
        else:
            av, bv = a.get(key, 0), b.get(key, 0)
        lines.append(f"| {label} | {_fmt(av)} | {_fmt(bv)} | {_delta(av, bv)} |")
    lines.append("")
    lines.append("> 预期：P5 开启后 replanned_tasks 上升（边界错误的任务被局部拆分/替换而非直接 blocked），"
                 "长尾 unknown/logic_own 反复失败的任务应减少，完成度提升。")
    lines.append("")
    lines.append("## ⚠ 指标阈值警告（§22）")
    lines.append("")
    lines.append("- 若本次用 --max-failures 封顶（每轮一碰上限就中止），则 completion_rate/completed_rounds 失去意义（几乎恒为 0）："
                 "应以 task_success_rate、first_pass_rate、各失败类型占比、contract_caught_regressions 为主指标。")
    lines.append("- 若要让 completion_rate 重新有意义，需调高 --max-failures 或取消封顶，否则两组都会卡在同一上限而无法区分。")
    lines.append("")
    lines.append("## 阅读提示")
    lines.append("")
    lines.append("- microworld 题有跨模块不变量与契约，地板的价值应体现在 "
                 "interface/integration/contract/regression 类失败下降、首次通过率与完成率上升。")
    lines.append("- 若两组差异不明显，可能是：轮数太少（建议≥３）、题目太简单（repair 很少被触发），"
                 "或模型本身很强以至不需要地板。")
    lines.append("- 更细粒度的逐任务失败看各 arm 目录下的 failure_events.csv（stress_runner 产出）。")
    lines.append("")
    return "\n".join(lines)


def _zip_results(zip_path: Path, out_dir: Path, include_paths: list) -> None:
    """只打包本次运行的产物（两个 arm 目录 + 两个报告文件）。
    绝不 rglob 整个 out_dir，避免把历史遗留的其它 arm 目录 / 旧汇总 zip 带进来；
    同时跳过任何嵌套 .zip（如各 arm 自己的 *_results.zip），避免重复打包。"""
    out_dir = out_dir.resolve()
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for base in include_paths:
            base = Path(base).resolve()
            if not base.exists():
                continue
            if base.is_file():
                zf.write(base, base.relative_to(out_dir))
                continue
            for p in base.rglob("*"):
                if not p.is_file() or p.suffix == ".zip":
                    continue
                zf.write(p, p.relative_to(out_dir))


def parse_args(argv: Optional[list] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="One-click A/B: default P1 (classifier) vs P2 (classifier+changeset)")
    p.add_argument("--arm-a", default=DEFAULT_ARM_A,
                   help=f"[进阶] 基线 arm 的 repair 模式（{'/'.join(sorted(VALID_MODES))}；默认 {DEFAULT_ARM_A}）")
    p.add_argument("--arm-b", default=DEFAULT_ARM_B,
                   help=f"[进阶] 新版 arm 的 repair 模式（{'/'.join(sorted(VALID_MODES))}；默认 {DEFAULT_ARM_B}）")
    p.add_argument("--changeset-a", type=int, choices=(0, 1), default=DEFAULT_CS_A,
                   help=f"基线 arm 是否开 P2 变更集（N2A_CHANGESET）；默认 {DEFAULT_CS_A}=P1")
    p.add_argument("--changeset-b", type=int, choices=(0, 1), default=DEFAULT_CS_B,
                   help=f"新版 arm 是否开 P2 变更集（N2A_CHANGESET）；默认 {DEFAULT_CS_B}=P2")
    p.add_argument("--gates-a", type=int, choices=(0, 1), default=DEFAULT_QG_A,
                   help=f"baseline arm P3 quality gates (N2A_QUALITY_GATES); default {DEFAULT_QG_A}=off (P2)")
    p.add_argument("--gates-b", type=int, choices=(0, 1), default=DEFAULT_QG_B,
                   help=f"new arm P3 quality gates (N2A_QUALITY_GATES); default {DEFAULT_QG_B}=on (P3)")
    p.add_argument("--interfaces-a", type=int, choices=(0, 1), default=DEFAULT_IF_A,
                   help=f"baseline arm P4 interface governance (N2A_INTERFACES); default {DEFAULT_IF_A}=off (P3)")
    p.add_argument("--interfaces-b", type=int, choices=(0, 1), default=DEFAULT_IF_B,
                   help=f"new arm P4 interface governance (N2A_INTERFACES); default {DEFAULT_IF_B}=on (P4)")
    p.add_argument("--replan-a", type=int, choices=(0, 1), default=DEFAULT_RP_A,
                   help=f"baseline arm P5 dynamic replanning (N2A_REPLAN); default {DEFAULT_RP_A}=off (P4)")
    p.add_argument("--replan-b", type=int, choices=(0, 1), default=DEFAULT_RP_B,
                   help=f"new arm P5 dynamic replanning (N2A_REPLAN); default {DEFAULT_RP_B}=on (P5)")
    p.add_argument("--broker-a", type=int, choices=(0, 1), default=DEFAULT_BROKER_A,
                   help=f"baseline arm P6 context broker (N2A_BROKER); default {DEFAULT_BROKER_A}=off (P5)")
    p.add_argument("--broker-b", type=int, choices=(0, 1), default=DEFAULT_BROKER_B,
                   help=f"new arm P6 context broker (N2A_BROKER); default {DEFAULT_BROKER_B}=on (P6)")
    p.add_argument("--rounds", type=int, default=3, help="每个 arm 跑多少轮")
    p.add_argument("--parallel", action="store_true", help="每个 arm 内并发跑多轮")
    p.add_argument("--sequential-arms", action="store_true",
                   help="串行跑两个 arm（默认两个 arm 同时并行，充分利用账号余量）")
    p.add_argument("--workers", type=int, default=0, help="并发 worker 数（0=等于 rounds）")
    p.add_argument("--max-failures", type=int, default=0,
                   help="单轮最多失败次数即终止；<=0 不限制（对照建议不限制，让每轮跑完）")
    p.add_argument("--out-dir", default=_ramroot_join("ab_runs"), help="输出根目录（设 N2A_RAMROOT 则自动落内存盘）")
    p.add_argument("--run-py", default="run.py", help="run.py 路径")
    p.add_argument("--stress-py", default="stress_runner.py", help="stress_runner.py 路径")
    p.add_argument("--python", default=sys.executable, help="Python 解释器")
    p.add_argument("--goal-file", default="", help="可选：两个 arm 共用的 目标文件（N2A_GOAL_FILE）")
    p.add_argument("--env", action="append", default=[],
                   help="额外环境变量 KEY=VALUE（两个 arm 一致），可重复；勿传 N2A_REPAIR_MODE / N2A_CHANGESET（由本脚本按 arm 设置）")
    p.add_argument("--zip", default=f"ab_compare_{_now_stamp()}.zip", help="汇总 zip 名")
    p.add_argument("--include-debug", action="store_true", help="zip 含 .debug 全量回复")
    p.add_argument("--echo", action="store_true", help="透传 stress_runner 的 --echo")
    p.add_argument("--dry-run", action="store_true", help="离线自测，不调 API")
    return p.parse_args(argv)


def main(argv: Optional[list] = None) -> int:
    args = parse_args(argv)
    if args.rounds <= 0:
        raise SystemExit("--rounds must be > 0")
    # 防呆：不允许用 --env 覆盖 repair mode，否则两组就不是对照了。
    for item in args.env or []:
        key = item.split("=", 1)[0].strip()
        if key in ("N2A_REPAIR_MODE", "N2A_CHANGESET", "N2A_QUALITY_GATES", "N2A_INTERFACES", "N2A_REPLAN", "N2A_BROKER"):
            raise SystemExit(f"不要用 --env 传 {key}；它由本脚本按 arm 自动设置。")

    mode_a = str(args.arm_a or "").lower()
    mode_b = str(args.arm_b or "").lower()
    cs_a, cs_b = bool(args.changeset_a), bool(args.changeset_b)
    qg_a, qg_b = bool(args.gates_a), bool(args.gates_b)
    if_a, if_b = bool(args.interfaces_a), bool(args.interfaces_b)
    rp_a, rp_b = bool(args.replan_a), bool(args.replan_b)
    br_a, br_b = bool(args.broker_a), bool(args.broker_b)
    for m in (mode_a, mode_b):
        if m not in VALID_MODES:
            raise SystemExit(f"无效 repair 模式 {m!r}；可选：{sorted(VALID_MODES)}")
    # arm 身份 = (repair 模式, 是否开变更集/闸门/接口/重规划)。全相同才是无效对照。
    if (mode_a, cs_a, qg_a, if_a, rp_a, br_a) == (mode_b, cs_b, qg_b, if_b, rp_b, br_b):
        raise SystemExit(
            f"两组配置完全相同 (repair={mode_a}, changeset={cs_a}, gates={qg_a}, interfaces={if_a}, replan={rp_a})，无法对照；"
            "请改动 --arm-a/--arm-b 或 --changeset-*/--gates-*/--interfaces-*/--replan-*。")
    diff_dims = [d for d, differ in
                 (("repair 模式", mode_a != mode_b), ("N2A_CHANGESET", cs_a != cs_b),
                  ("N2A_QUALITY_GATES", qg_a != qg_b), ("N2A_INTERFACES", if_a != if_b),
                  ("N2A_REPLAN", rp_a != rp_b), ("N2A_BROKER", br_a != br_b))
                 if differ]
    if len(diff_dims) > 1:
        print(f"[ab] 注意：两个 arm 同时改动了 {len(diff_dims)} 个变量（{', '.join(diff_dims)}），"
              "属整栈对照，净收益无法归因到单一改动。", flush=True)

    def _arm_name(prefix: str, mode: str, cs: bool, qg: bool = False,
                  iface: bool = False, rp: bool = False, br: bool = False) -> str:
        return (f"{prefix}_{mode}" + ("_cs" if cs else "") + ("_qg" if qg else "")
                + ("_if" if iface else "") + ("_rp" if rp else "") + ("_broker" if br else ""))

    name_a = _arm_name("A", mode_a, cs_a, qg_a, if_a, rp_a, br_a)
    name_b = _arm_name("B", mode_b, cs_b, qg_b, if_b, rp_b, br_b)
    arms = [(name_a, mode_a, cs_a, qg_a, if_a, rp_a, br_a), (name_b, mode_b, cs_b, qg_b, if_b, rp_b, br_b)]

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    print(f"[ab] rounds={args.rounds} parallel={args.parallel} workers={args.workers} "
          f"out_dir={out_dir.resolve()} dry_run={args.dry_run}")
    var_desc = "、".join(diff_dims) if diff_dims else "（无差异）"
    print(f"[ab] 对照：{name_a}(repair={mode_a}, changeset={cs_a}) vs "
          f"{name_b}(repair={mode_b}, changeset={cs_b})")
    print(f"[ab] 模型/账号从环境变量透传（本脚本不写死模型）；对照变量 = {var_desc}。")

    rcs: dict = {}
    if args.sequential_arms:
        print("[ab] 串行模式：依次跑两个 arm。")
        for arm_name, mode, cs, qg, iface, rp, br in arms:
            rcs[arm_name] = _run_arm(args, arm_name, mode, cs, qg, iface, rp, br)
    else:
        # 默认：两个 arm 同时并行（各自独立子进程/输出目录），缩短壁钟耗时。
        # 前提：账号/容量足够（两个 arm 叠加并发 = 2 × --workers）。
        print("[ab] 并行模式：两个 arm 同时跑（总并发 ≈ 2 × arm 内并发）。")
        threads: list = []

        def _worker(an: str, md: str, cs: bool, qg: bool, iface: bool, rp: bool, br: bool) -> None:
            rcs[an] = _run_arm(args, an, md, cs, qg, iface, rp, br)

        for arm_name, mode, cs, qg, iface, rp, br in arms:
            t = threading.Thread(target=_worker, args=(arm_name, mode, cs, qg, iface, rp, br),
                                 name=f"arm-{arm_name}", daemon=True)
            t.start()
            threads.append(t)
        for t in threads:
            t.join()

    metrics = {arm_name: _collect_arm_metrics(args, arm_name) for arm_name, *_ in arms}
    a, b = metrics[name_a], metrics[name_b]

    report_md = _build_report(a, b, name_a=name_a, name_b=name_b)
    # newline="\n" forces LF endings; on Windows the default text mode
    # rewrites \n -> \r\n, and CRLF breaks Markdown table rendering in common viewers.
    (out_dir / "ab_report.md").write_text(report_md, encoding="utf-8", newline="\n")
    (out_dir / "ab_report.json").write_text(
        json.dumps({
            "created_at": datetime.now().isoformat(timespec="seconds"),
            "return_codes": rcs,
            "arms": metrics,
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    print("\n" + report_md)

    zip_path = Path(args.zip)
    if not zip_path.is_absolute():
        zip_path = out_dir / zip_path
    # 只把本次运行的两个 arm 目录 + 两个报告纳入 zip；不扫描整个 out_dir，
    # 因此历史遗留的其它 arm 目录 / 旧的 ab_compare_*.zip 不会被带入。
    include_paths = [
        out_dir / name_a,
        out_dir / name_b,
        out_dir / "ab_report.md",
        out_dir / "ab_report.json",
    ]
    _zip_results(zip_path, out_dir, include_paths)
    print(f"\n[ab] 汇总已打包：{zip_path.resolve()}")
    print(f"[ab] 报告：{(out_dir / 'ab_report.md').resolve()}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
