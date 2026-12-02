"""
批量压力测试 runner：多轮运行 run.py，每轮使用独立 project_ws，并汇总产物为 zip。

典型用法（Windows CMD）：
  python stress_runner.py --variant 1 --rounds 5 --parallel --workers 2 --max-failures 3

三个优化版本可同时使用同一个输出根目录；--variant 会自动隔离为：
  stress_runs/variant_1/
  stress_runs/variant_2/
  stress_runs/variant_3/

常用环境变量仍由 run.py 读取，例如：
  set N2A_LEAD_MODEL=gpt-5.4-mini
  set N2A_REVIEWER_MODEL=gpt-5.6-sol
  set N2A_PARALLEL=4
  python stress_runner.py --rounds 3 --parallel --workers 2

每轮输出目录：
  stress_runs/round_001/project_ws/
  stress_runs/round_001/terminal.log

最终 zip 默认包含：
  - 每轮 terminal.log
  - 每轮 project_ws/project.json
  - 每轮 project_ws/transcript.jsonl
  - manifest.json / summary.csv / failure_events.csv / stress_summary.md
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import zipfile
from dataclasses import dataclass, asdict
from datetime import datetime
from pathlib import Path
from typing import Optional

FAIL_LINE_RE = re.compile(
    r"❌\s*退回|REWORK:|执行异常|API/上游调用失败|\[stop\]|chat_error_stop|task_api_error|Traceback|UnicodeEncodeError",
    re.IGNORECASE,
)
DONE_LINE_RE = re.compile(r"\[done\].*任务板:")
CALL_LINE_RE = re.compile(r"\[call#(\d+)\]")
FAILURE_EVENTS = {
    "rejected",
    "review_skipped_test_failed",
    "coder_no_actions",
    "coder_refusal",
    "coder_convert",
    "coder_syntax_error",
    "task_exception",
    "task_api_error",
    "test_timeout",
    "chat_error_stop",
    "changeset_rejected",
    "changeset_syntax_error",
}

DIAGNOSTIC_EVENTS = {
    "interface_change_paused",
    "auto_upstream_interface_paused",
    "broker_skipped_construction_gap",
    "explore_skipped_construction_gap",
    "broker_cache_hit",
}


@dataclass
class RoundResult:
    round: int
    status: str
    returncode: Optional[int]
    fail_count: int
    llm_calls_seen: int
    elapsed_sec: float
    round_dir: str
    ws_dir: str
    terminal_log: str
    project_json: str = ""
    transcript_jsonl: str = ""
    abort_reason: str = ""
    task_summary: str = ""
    transcript_turns: int = 0


def _now_stamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _variant_namespace(value: str) -> str:
    value = str(value or "").strip()
    return f"variant_{value}" if value else ""


def _finalize_variant_paths(args: argparse.Namespace) -> argparse.Namespace:
    """Put each numbered stress process in a disjoint output namespace.

    The caller supplies one common --out-dir and a variant id (1/2/3).  This
    function appends variant_N exactly once, so round directories, summaries,
    manifests and relative zip outputs can never overlap across variants.
    """
    namespace = _variant_namespace(getattr(args, "variant", ""))
    base = Path(args.out_dir)
    if namespace and base.name.lower() != namespace.lower():
        base = base / namespace
    args.out_dir = str(base)
    if not getattr(args, "zip", ""):
        label = f"_{namespace}" if namespace else ""
        args.zip = f"stress_results{label}_{_now_stamp()}.zip"
    return args


def _safe_rmtree(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)


def _parse_project_summary(project_path: Path) -> str:
    if not project_path.exists():
        return "missing project.json"
    try:
        data = json.loads(project_path.read_text(encoding="utf-8"))
        counts: dict[str, int] = {}
        for task in data.get("tasks", []):
            st = task.get("status", "unknown")
            counts[st] = counts.get(st, 0) + 1
        return ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "no tasks"
    except Exception as e:
        return f"project parse error: {type(e).__name__}: {e}"


def _count_transcript_turns(path: Path) -> int:
    if not path.exists():
        return 0
    n = 0
    try:
        with path.open("r", encoding="utf-8", errors="replace") as f:
            for line in f:
                if line.strip():
                    n += 1
    except OSError:
        return 0
    return n


def _collect_events(results: list[RoundResult], event_names: set) -> list[dict]:
    rows: list[dict] = []
    for r in sorted(results, key=lambda x: x.round):
        if not r.project_json:
            continue
        project_path = Path(r.project_json)
        if not project_path.exists():
            continue
        try:
            data = json.loads(project_path.read_text(encoding="utf-8"))
        except Exception as e:
            rows.append({
                "round": r.round,
                "event": "project_parse_error",
                "task": "",
                "attempts": "",
                "step": "",
                "status": "",
                "time": "",
                "detail": f"{type(e).__name__}: {e}",
            })
            continue
        tasks = {t.get("id"): t for t in data.get("tasks", []) if isinstance(t, dict)}
        for h in data.get("history", []):
            if not isinstance(h, dict) or h.get("event") not in event_names:
                continue
            task = tasks.get(h.get("task"), {})
            detail = h.get("error") or task.get("feedback") or h.get("status") or ""
            detail = re.sub(r"\s+", " ", str(detail))[:1000]
            rows.append({
                "round": r.round,
                "event": h.get("event", ""),
                "task": h.get("task", ""),
                "attempts": h.get("attempts", task.get("attempts", "")),
                "step": h.get("step", ""),
                "status": h.get("status", task.get("status", "")),
                "time": h.get("t", ""),
                "detail": detail,
            })
    return rows


def _collect_failure_events(results: list[RoundResult]) -> list[dict]:
    """Actual failure attempts: rejected, test failures, conversion/no-action, etc."""
    return _collect_events(results, FAILURE_EVENTS)


def _collect_diagnostic_events(results: list[RoundResult]) -> list[dict]:
    """Control-plane diagnostics: caches, throttling, and upstream handoffs."""
    return _collect_events(results, DIAGNOSTIC_EVENTS)


def _md_escape(value) -> str:
    text = str(value if value is not None else "")
    text = text.replace("\n", " ").replace("\r", " ")
    return text.replace("|", "\\|")


def _parse_task_summary(summary: str) -> dict:
    out = {}
    for part in (summary or "").split(","):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        try:
            out[k.strip()] = int(str(v).strip())
        except ValueError:
            pass
    return out


def _load_round_project(project_json: str) -> dict:
    if not project_json:
        return {}
    p = Path(project_json)
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _round_status_counts(data: dict) -> dict:
    counts = {}
    for t in data.get("tasks", []) or []:
        if not isinstance(t, dict):
            continue
        st = str(t.get("status") or "unknown")
        counts[st] = counts.get(st, 0) + 1
    return counts


def _round_top_failures(failure_rows: list[dict], round_no: int, limit: int = 5) -> str:
    rows = [r for r in failure_rows if str(r.get("round")) == str(round_no)]
    if not rows:
        return ""
    parts = []
    for r in rows[-limit:]:
        ev = r.get("event", "")
        task = r.get("task", "")
        detail = re.sub(r"\s+", " ", str(r.get("detail", "")))[:140]
        parts.append(f"{ev}:{task}" + (f" — {detail}" if detail else ""))
    return "<br>".join(_md_escape(x) for x in parts)


def render_stress_summary_md(args: argparse.Namespace, results: list[RoundResult], failure_rows: list[dict], diagnostic_rows: list[dict] = None) -> str:
    """Render a human-readable Markdown summary included in stress result zips."""
    results = sorted(results, key=lambda r: r.round)
    total = len(results)
    process_ok = sum(1 for r in results if r.status in {"process_ok", "dry_run_done"} and (r.returncode in (0, None)))
    failed = total - process_ok
    total_calls = sum(int(r.llm_calls_seen or 0) for r in results)
    total_fail_lines = sum(int(r.fail_count or 0) for r in results)
    elapsed = sum(float(r.elapsed_sec or 0.0) for r in results)
    completed_rounds = 0
    done_tasks = total_tasks = blocked_tasks = rework_tasks = todo_tasks = 0
    for r in results:
        data = _load_round_project(r.project_json)
        counts = _round_status_counts(data) or _parse_task_summary(r.task_summary)
        active_total = sum(counts.values())
        total_tasks += active_total
        done_tasks += counts.get("done", 0)
        blocked_tasks += counts.get("blocked", 0)
        rework_tasks += counts.get("rework", 0)
        todo_tasks += counts.get("todo", 0)
        if active_total and counts.get("done", 0) == active_total:
            completed_rounds += 1
    event_counts = {}
    task_counts = {}
    diagnostic_counts = {}
    diagnostic_task_counts = {}
    for row in diagnostic_rows or []:
        ev = row.get("event") or ""
        if ev:
            diagnostic_counts[ev] = diagnostic_counts.get(ev, 0) + 1
        task = row.get("task") or ""
        if task:
            diagnostic_task_counts[task] = diagnostic_task_counts.get(task, 0) + 1
    for row in failure_rows or []:
        ev = row.get("event") or ""
        if ev:
            event_counts[ev] = event_counts.get(ev, 0) + 1
        task = row.get("task") or ""
        if task:
            task_counts[task] = task_counts.get(task, 0) + 1
    lines = []
    lines.append("# Stress Run Summary")
    lines.append("")
    lines.append(f"Generated at: {datetime.now().isoformat(timespec='seconds')}")
    lines.append("")
    lines.append("## Run configuration")
    lines.append("")
    lines.append("| Key | Value |")
    lines.append("|---|---|")
    for key in ["variant", "rounds", "parallel", "workers", "max_failures", "out_dir", "run_py", "python", "goal_file", "dry_run"]:
        lines.append(f"| {key} | `{_md_escape(getattr(args, key, ''))}` |")
    if getattr(args, "env", None):
        lines.append(f"| env | `{_md_escape(', '.join(args.env or []))}` |")
    lines.append("")
    lines.append("## Overall result")
    lines.append("")
    lines.append("| Metric | Value |")
    lines.append("|---|---:|")
    lines.append(f"| rounds | {total} |")
    lines.append(f"| process_ok / dry_run_done | {process_ok} |")
    lines.append(f"| process_failed / aborted / runner_error | {failed} |")
    lines.append(f"| fully completed rounds | {completed_rounds} |")
    lines.append(f"| total tasks observed | {total_tasks} |")
    lines.append(f"| done tasks | {done_tasks} |")
    lines.append(f"| blocked tasks | {blocked_tasks} |")
    lines.append(f"| rework tasks | {rework_tasks} |")
    lines.append(f"| todo tasks | {todo_tasks} |")
    lines.append(f"| total LLM calls seen | {total_calls} |")
    lines.append(f"| total failure lines seen | {total_fail_lines} |")
    lines.append(f"| total elapsed seconds | {elapsed:.1f} |")
    lines.append("")
    lines.append("## Per-round summary")
    lines.append("")
    lines.append("| Round | Status | RC | Tasks | Calls | Fail lines | Transcript turns | Elapsed | Key recent failures |")
    lines.append("|---:|---|---:|---|---:|---:|---:|---:|---|")
    for r in results:
        lines.append("| " + " | ".join([
            str(r.round), _md_escape(r.status), _md_escape(r.returncode), _md_escape(r.task_summary),
            str(r.llm_calls_seen), str(r.fail_count), str(r.transcript_turns), f"{r.elapsed_sec:.1f}",
            _round_top_failures(failure_rows, r.round),
        ]) + " |")
    lines.append("")
    lines.append("## Failure event counts")
    lines.append("")
    if event_counts:
        lines.append("| Event | Count |")
        lines.append("|---|---:|")
        for ev, n in sorted(event_counts.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"| {_md_escape(ev)} | {n} |")
    else:
        lines.append("No failure events collected.")
    lines.append("")
    lines.append("## Most affected tasks")
    lines.append("")
    if task_counts:
        lines.append("| Task | Failure events |")
        lines.append("|---|---:|")
        for task, n in sorted(task_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:20]:
            lines.append(f"| {_md_escape(task)} | {n} |")
    else:
        lines.append("No task-level failure events collected.")
    lines.append("")
    lines.append("## Diagnostic control events")
    lines.append("")
    if diagnostic_counts:
        lines.append("| Event | Count |")
        lines.append("|---|---:|")
        for ev, n in sorted(diagnostic_counts.items(), key=lambda kv: (-kv[1], kv[0])):
            lines.append(f"| {_md_escape(ev)} | {n} |")
        lines.append("")
        lines.append("| Task | Diagnostic events |")
        lines.append("|---|---:|")
        for task, n in sorted(diagnostic_task_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:20]:
            lines.append(f"| {_md_escape(task)} | {n} |")
    else:
        lines.append("No diagnostic control events collected.")
    lines.append("")
    lines.append("## Included raw artifacts")
    lines.append("")
    lines.append("- `manifest.json`: machine-readable run manifest")
    lines.append("- `summary.csv`: per-round CSV summary")
    lines.append("- `failure_events.csv`: extracted true failure events")
    lines.append("- `diagnostic_events.csv`: control-plane throttling/cache/upstream-handoff events")
    lines.append("- `round_XXX/terminal.log`: raw terminal output per round")
    lines.append("- `round_XXX/project_ws/project.json`: durable task board per round")
    lines.append("- `round_XXX/project_ws/transcript.jsonl`: model transcript per round, when enabled")
    lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def _write_abort(round_dir: Path, text: str) -> None:
    try:
        (round_dir / "abort_reason.txt").write_text(text, encoding="utf-8")
    except OSError:
        pass


def _terminate_process(proc: subprocess.Popen, grace_sec: float = 8.0) -> None:
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=grace_sec)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def run_one_round(args: argparse.Namespace, round_no: int) -> RoundResult:
    t0 = time.time()
    round_dir = (Path(args.out_dir) / f"round_{round_no:03d}").resolve()
    ws_dir = (round_dir / "project_ws").resolve()
    terminal_log = round_dir / "terminal.log"

    if args.clean:
        _safe_rmtree(round_dir)
    ws_dir.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    # Windows 子进程 stdout/stderr 默认可能使用 GBK。run.py 打印中文/emoji 时，
    # GBK 无法编码 ✅/❌，会导致子进程 UnicodeEncodeError。这里必须强制覆盖，
    # 不能 setdefault；如果用户环境里已有 PYTHONIOENCODING=gbk，也要改成 utf-8。
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["N2A_WS"] = str(ws_dir)
    if args.variant:
        env["N2A_STRESS_VARIANT"] = str(args.variant)
        env["N2A_STRESS_NAMESPACE"] = _variant_namespace(args.variant)
        env["N2A_STRESS_ROUND"] = str(round_no)
    if args.goal_file:
        env["N2A_GOAL_FILE"] = str(Path(args.goal_file).resolve())
    if args.goal:
        env["N2A_GOAL"] = args.goal
    for item in args.env or []:
        if "=" not in item:
            raise ValueError(f"--env must be KEY=VALUE, got: {item}")
        k, v = item.split("=", 1)
        env[k] = v

    fail_count = 0
    llm_calls_seen = 0
    abort_reason = ""

    if args.dry_run:
        # 离线自测：不调用 API，仅生成类似 run.py 的最小产物。
        with terminal_log.open("w", encoding="utf-8", errors="replace") as log:
            log.write(f"[dry-run] round={round_no}\n")
            log.write("[call#1] planner:attempt0 model=mock 用时0.0s 回复2字\n")
            log.write("[done] 任务板: done=1; LLM 调用=1\n")
        (ws_dir / "project.json").write_text(
            json.dumps({"tasks": [{"id": "T1", "status": "done"}], "history": []}, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        (ws_dir / "transcript.jsonl").write_text(
            json.dumps({"turn": 1, "tag": "mock", "model": "mock", "reply": "ok"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        return RoundResult(
            round=round_no, status="dry_run_done", returncode=0, fail_count=0, llm_calls_seen=1,
            elapsed_sec=time.time() - t0, round_dir=str(round_dir), ws_dir=str(ws_dir),
            terminal_log=str(terminal_log), project_json=str(ws_dir / "project.json"),
            transcript_jsonl=str(ws_dir / "transcript.jsonl"), task_summary="done=1", transcript_turns=1,
        )

    cmd = [args.python, str(Path(args.run_py).resolve())]
    proc = subprocess.Popen(
        cmd,
        cwd=str(Path(args.work_dir).resolve()) if args.work_dir else str(Path(args.run_py).resolve().parent),
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding=args.encoding,
        errors="replace",
        bufsize=1,
    )

    try:
        with terminal_log.open("w", encoding="utf-8", errors="replace") as log:
            assert proc.stdout is not None
            for line in proc.stdout:
                log.write(line)
                log.flush()
                if args.echo:
                    prefix = (f"[V{args.variant}:R{round_no:03d}] " if args.variant
                              else f"[R{round_no:03d}] ")
                    print(prefix + line, end="", flush=True)
                m = CALL_LINE_RE.search(line)
                if m:
                    try:
                        llm_calls_seen = max(llm_calls_seen, int(m.group(1)))
                    except ValueError:
                        pass
                if FAIL_LINE_RE.search(line):
                    fail_count += 1
                    if args.max_failures > 0 and fail_count >= args.max_failures:
                        abort_reason = (
                            f"round {round_no} aborted: fail_count {fail_count} >= max_failures {args.max_failures}\n"
                            f"last line: {line.strip()}\n"
                        )
                        log.write("\n[stress_runner] " + abort_reason)
                        _write_abort(round_dir, abort_reason)
                        _terminate_process(proc)
                        break
        if proc.poll() is None:
            proc.wait()
    finally:
        _terminate_process(proc, grace_sec=1.0)

    project_path = ws_dir / "project.json"
    transcript_path = ws_dir / "transcript.jsonl"
    elapsed = time.time() - t0
    returncode = proc.returncode
    if abort_reason:
        status = "aborted_max_failures"
    elif returncode == 0:
        status = "process_ok"
    else:
        status = "process_failed"

    return RoundResult(
        round=round_no,
        status=status,
        returncode=returncode,
        fail_count=fail_count,
        llm_calls_seen=llm_calls_seen,
        elapsed_sec=elapsed,
        round_dir=str(round_dir),
        ws_dir=str(ws_dir),
        terminal_log=str(terminal_log),
        project_json=str(project_path) if project_path.exists() else "",
        transcript_jsonl=str(transcript_path) if transcript_path.exists() else "",
        abort_reason=abort_reason,
        task_summary=_parse_project_summary(project_path),
        transcript_turns=_count_transcript_turns(transcript_path),
    )


def worker(args: argparse.Namespace, jobs: "queue.Queue[int]", results: list[RoundResult], lock: threading.Lock) -> None:
    while True:
        try:
            round_no = jobs.get_nowait()
        except queue.Empty:
            return
        try:
            res = run_one_round(args, round_no)
        except Exception as e:
            round_dir = (Path(args.out_dir) / f"round_{round_no:03d}").resolve()
            round_dir.mkdir(parents=True, exist_ok=True)
            reason = f"stress_runner internal error: {type(e).__name__}: {e}"
            _write_abort(round_dir, reason)
            res = RoundResult(
                round=round_no, status="runner_error", returncode=None, fail_count=0,
                llm_calls_seen=0, elapsed_sec=0.0, round_dir=str(round_dir),
                ws_dir=str(round_dir / "project_ws"), terminal_log=str(round_dir / "terminal.log"),
                abort_reason=reason,
            )
        with lock:
            results.append(res)
        jobs.task_done()


def write_manifest_and_zip(args: argparse.Namespace, results: list[RoundResult]) -> Path:
    out_dir = Path(args.out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    results = sorted(results, key=lambda r: r.round)

    manifest_path = out_dir / "manifest.json"
    manifest = {
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "variant": str(getattr(args, "variant", "") or ""),
        "isolation_namespace": _variant_namespace(getattr(args, "variant", "")),
        "args": {k: v for k, v in vars(args).items() if k not in {"goal"}},
        "results": [asdict(r) for r in results],
    }
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")

    summary_path = out_dir / "summary.csv"
    with summary_path.open("w", encoding="utf-8", newline="") as f:
        fieldnames = list(asdict(results[0]).keys()) if results else list(RoundResult.__dataclass_fields__.keys())
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for r in results:
            w.writerow(asdict(r))

    failure_events_path = out_dir / "failure_events.csv"
    failure_rows = _collect_failure_events(results)
    diagnostic_events_path = out_dir / "diagnostic_events.csv"
    diagnostic_rows = _collect_diagnostic_events(results)
    fieldnames = ["round", "event", "task", "attempts", "step", "status", "time", "detail"]
    with failure_events_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for row in failure_rows:
            w.writerow(row)
    with diagnostic_events_path.open("w", encoding="utf-8", newline="") as f:
        w = csv.DictWriter(f, fieldnames=fieldnames)
        w.writeheader()
        for row in diagnostic_rows:
            w.writerow(row)

    summary_md_path = out_dir / "stress_summary.md"
    summary_md_path.write_text(render_stress_summary_md(args, results, failure_rows, diagnostic_rows), encoding="utf-8")

    zip_path = Path(args.zip)
    if not zip_path.is_absolute():
        zip_path = out_dir / zip_path
    zip_path.parent.mkdir(parents=True, exist_ok=True)
    if zip_path.exists():
        zip_path.unlink()

    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.write(manifest_path, manifest_path.relative_to(out_dir))
        zf.write(summary_path, summary_path.relative_to(out_dir))
        zf.write(failure_events_path, failure_events_path.relative_to(out_dir))
        zf.write(diagnostic_events_path, diagnostic_events_path.relative_to(out_dir))
        zf.write(summary_md_path, summary_md_path.relative_to(out_dir))
        for r in results:
            round_dir = Path(r.round_dir)
            for rel in ["terminal.log", "abort_reason.txt"]:
                p = round_dir / rel
                if p.exists():
                    zf.write(p, p.relative_to(out_dir))
            ws = Path(r.ws_dir)
            for rel in ["project.json", "transcript.jsonl"]:
                p = ws / rel
                if p.exists():
                    zf.write(p, p.relative_to(out_dir))
            if args.include_debug:
                dbg = ws / ".debug"
                if dbg.exists():
                    for p in dbg.rglob("*"):
                        if p.is_file():
                            zf.write(p, p.relative_to(out_dir))
        # 卡死/被 Ctrl+C 中断、还没登记进 results 的「进行中」轮次：把已落盘产物也压进来，绝不丢。
        covered = {Path(r.round_dir).resolve() for r in results}
        for rd in sorted(out_dir.glob("round_*")):
            if not rd.is_dir() or rd.resolve() in covered:
                continue
            for rel in ["terminal.log", "abort_reason.txt"]:
                p = rd / rel
                if p.exists():
                    zf.write(p, p.relative_to(out_dir))
            for rel in ["project.json", "transcript.jsonl"]:
                p = rd / "project_ws" / rel
                if p.exists():
                    zf.write(p, p.relative_to(out_dir))
    return zip_path


def _ramroot_join(subdir):
    """When N2A_RAMROOT is set (a RAM disk, e.g. R:\\ or /dev/shm), default output roots
    live on it so every run writes to RAM (zero disk writes). Else keep the old relative dir."""
    import os as _os
    r = _os.environ.get("N2A_RAMROOT", "").strip()
    return _os.path.join(r, subdir) if r else subdir


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Batch/stress runner for multi-agent coding framework")
    p.add_argument("--variant", choices=["1", "2", "3"],
                   default=os.environ.get("N2A_STRESS_VARIANT", "").strip(),
                   help="并行优化版本编号 1/2/3；自动使用 out-dir/variant_N 隔离全部运行数据")
    p.add_argument("--rounds", type=int, default=3, help="运行轮数")
    p.add_argument("--parallel", action="store_true", help="并发跑多个轮次")
    p.add_argument("--workers", type=int, default=0, help="并发 worker 数；0 表示并发时等于 rounds，非并发时为 1")
    p.add_argument("--max-failures", type=int, default=3, help="单轮最多失败/退回次数；达到即终止该轮。<=0 表示不限制")
    p.add_argument("--out-dir", default=_ramroot_join("stress_runs"), help="所有轮次输出根目录（设 N2A_RAMROOT 则自动落内存盘）")
    p.add_argument("--zip", default="", help="结果 zip 文件名或路径；默认自动包含 variant_N 和时间戳")
    p.add_argument("--run-py", default="run.py", help="要执行的 run.py 路径")
    p.add_argument("--python", default=sys.executable, help="Python 解释器")
    p.add_argument("--work-dir", default="", help="子进程 cwd；默认 run.py 所在目录")
    p.add_argument("--goal-file", default="", help="可选：传给 run.py 的 N2A_GOAL_FILE")
    p.add_argument("--goal", default="", help="可选：传给 run.py 的 N2A_GOAL")
    p.add_argument("--env", action="append", default=[], help="额外环境变量 KEY=VALUE，可重复")
    p.add_argument("--encoding", default="utf-8", help="读取子进程输出的编码��Windows 中文乱码可试 cp936")
    p.add_argument("--clean", action="store_true", help="运行前删除对应 round_xxx 目录")
    p.add_argument("--include-debug", action="store_true", help="zip 中包含 project_ws/.debug 全量模型回复")
    p.add_argument("--echo", action="store_true", help="实时打印每轮输出，带轮次前缀")
    p.add_argument("--dry-run", action="store_true", help="离线自测，不调用 run.py/API")
    return p.parse_args(argv)


def main(argv: Optional[list[str]] = None) -> int:
    args = _finalize_variant_paths(parse_args(argv))
    if args.rounds <= 0:
        raise SystemExit("--rounds must be > 0")
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    workers = 1
    if args.parallel:
        workers = args.workers if args.workers > 0 else args.rounds
    workers = max(1, min(workers, args.rounds))

    label = f" variant={args.variant}" if args.variant else ""
    print(f"[stress]{label} rounds={args.rounds} workers={workers} out_dir={out_dir.resolve()}")
    print(f"[stress] max_failures={args.max_failures} parallel={args.parallel}")

    jobs: "queue.Queue[int]" = queue.Queue()
    for i in range(1, args.rounds + 1):
        jobs.put(i)
    results: list[RoundResult] = []
    lock = threading.Lock()
    threads = [threading.Thread(target=worker, args=(args, jobs, results, lock), daemon=True) for _ in range(workers)]
    for t in threads:
        t.start()
    # 健壮化：无论正常跑完还是 Ctrl+C 中断，都必须把已产出（含卡死/进行中）的轮次打包，绝不丢。
    try:
        for t in threads:
            t.join()
    except KeyboardInterrupt:
        print("\n[stress] 收到 Ctrl+C：停止等待，正在把已落盘（含卡死/进行中）的轮次打包……", flush=True)

    zip_path = write_manifest_and_zip(args, results)
    print("\n[stress] summary:")
    for r in sorted(results, key=lambda x: x.round):
        print(
            f"  round {r.round:03d}: {r.status}, rc={r.returncode}, failures={r.fail_count}, "
            f"calls={r.llm_calls_seen}, tasks={r.task_summary}, elapsed={r.elapsed_sec:.1f}s"
        )
    print(f"[stress] zip: {zip_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
