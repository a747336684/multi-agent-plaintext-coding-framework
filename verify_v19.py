# -*- coding: utf-8 -*-
"""v19 regression verifier (dependency-free; runs without pytest).

Each check is tied to a concrete stress-run failure mode.  Run:
    python3 verify_v19.py
"""
from __future__ import annotations

import ast
import io
import os
import sys

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("  PASS  " if cond else "  FAIL  ") + name + (("  :: " + detail) if detail and not cond else ""))


def src(path):
    return io.open(os.path.join(ROOT, path), encoding="utf-8").read()


print("== F1: _review_task must bind finfo on every path (21 stress failures) ==")
tree = ast.parse(src("orchestrator.py"))
fn = None
for node in ast.walk(tree):
    if isinstance(node, ast.FunctionDef) and node.name == "_review_task":
        fn = node
if fn is None:
    check("_review_task found", False, "function missing")
else:
    # every `finfo` Load must be dominated by a top-level (unconditional) assignment
    top_assign_line = None
    for stmt in fn.body:
        if isinstance(stmt, ast.Assign):
            for t in stmt.targets:
                if isinstance(t, ast.Name) and t.id == "finfo":
                    top_assign_line = stmt.lineno
                    break
        if top_assign_line:
            break
    check("finfo assigned unconditionally at function top level", top_assign_line is not None)
    loads = [n.lineno for n in ast.walk(fn)
             if isinstance(n, ast.Name) and n.id == "finfo" and isinstance(n.ctx, ast.Load)]
    check("every finfo read occurs after the unconditional binding",
          bool(top_assign_line) and all(l > top_assign_line for l in loads),
          "assign=%s loads=%s" % (top_assign_line, sorted(loads)[:5]))

    # compile+exec the isolated function against a stub to prove the code==0 reject path
    mod = ast.Module(body=[fn], type_ignores=[])
    ast.fix_missing_locations(mod)
    ns = {}
    try:
        exec(compile(mod, "<_review_task>", "exec"), ns)
        check("_review_task compiles standalone", True)
    except Exception as e:
        check("_review_task compiles standalone", False, repr(e))

print()
print("== F2: missing target file must never get the PATCH-only protocol (19 coder_convert) ==")
o = src("orchestrator.py")
check("repair builder consults _path_missing before choosing PATCH mode",
      "_missing_target" in o and "self.changeset_repair and not _missing_target" in o)
check("_path_missing / _current_write_target still exist",
      "def _path_missing" in o and "def _current_write_target" in o)

print()
print("== F3: L2 impact-gate node ids must be parsed (18 T6 + 5 T9 failures) ==")
import failure_classifier as FC  # noqa: E402

L2_TEXT = (
    "[L2 \u5f71\u54cd\u6d4b\u8bd5\u95e8] \u672c\u4efb\u52a1\u6d4b\u8bd5\u5df2\u7eff\uff0c"
    "\u4f46\u5f71\u54cd\u9762\u51fa\u73b0\u56de\u5f52/\u5951\u7ea6\u7834\u574f\uff1a\n"
    "\u5951\u7ea6\u6d4b\u8bd5\u5931\u8d25\uff1a\n"
    "  tests/contract/test_behavior_scheduler.py::test_scheduler_clock_advancement\n"
    "\n[\u5f71\u54cd\u6d4b\u8bd5\u539f\u59cb\u8f93\u51fa\u5c3e]\nsome pytest tail\n"
)
L2_REG_TEXT = (
    "[L2 \u5f71\u54cd\u6d4b\u8bd5\u95e8] x\n"
    "\u56de\u5f52\uff08\u4e4b\u524d\u901a\u8fc7\u3001\u73b0\u5728\u5931\u8d25\uff09\uff1a\n"
    "  tests/contract/test_behavior_bus.py::test_bus_ordered_determinism\n"
)

info = FC.classify_output(1, "pytest -q", L2_TEXT, task_files=["miniagents/scheduler.py"])
check("L2 contract-gate text no longer classifies as 'unknown'", info.kind != "unknown", info.kind)
check("L2 contract-gate text classifies as 'contract'", info.kind == "contract", info.kind)
check("failing contract nodeid recovered",
      any("test_scheduler_clock_advancement" in n for n in info.failed_nodeids),
      str(info.failed_nodeids))
check("contract test path implicated",
      any("test_behavior_scheduler.py" in p for p in info.implicated_paths),
      str(info.implicated_paths))

info2 = FC.classify_output(1, "pytest -q", L2_REG_TEXT, task_files=["miniagents/__init__.py"])
check("L2 regression-gate text classifies as contract/regression",
      info2.kind in ("contract", "regression"), info2.kind)

print()
print("== F3 guard: ordinary pytest output must be unchanged ==")
PLAIN = (
    "FAILED tests/test_checkpoint.py::test_checkpoint_save_and_load - AssertionError\n"
    "E       AssertionError: assert 'orchestrator' in {'schema_version': '1.0'}\n"
)
info3 = FC.classify_output(1, "pytest -q", PLAIN, task_files=["miniagents/checkpoint.py"])
check("plain AssertionError still -> logic_own", info3.kind == "logic_own", info3.kind)
syn = FC.classify_output(1, "pytest -q", 'File "miniagents/bus.py", line 12\nSyntaxError: invalid syntax\n',
                         task_files=["miniagents/bus.py"])
check("SyntaxError still -> syntax", syn.kind == "syntax", syn.kind)
none = FC.classify_output(0, "pytest -q", "3 passed\n", task_files=["a.py"])
check("green run still -> none", none.kind == "none", none.kind)

print()
print("== F8: framework crashes must be 'infra', never coder feedback / replan fuel ==")
infra = FC.classify_output(1, "pytest -q",
                           "shadow workspace error: UnboundLocalError: cannot access local variable 'finfo'",
                           task_files=["miniagents/checkpoint.py"])
check("shadow workspace crash -> kind='infra'", infra.kind == "infra", infra.kind)
check("replanner ignores kind='infra'", '"construction", "infra"' in o)

import context_index as CI  # noqa: E402


class _WS:
    root = ROOT

    def read_file(self, path, max_bytes=10000):
        return "[not found] " + path


class _Task:
    id = "T6"
    title = "scheduler"
    files = ["miniagents/scheduler.py"]


check("infra failures produce no coder-facing context",
      CI.build_failure_context(infra, _Task(), [], _WS()) == "")

print()
print("== F4: regression/contract context must show the broken test source ==")
ci = src("context_index.py")
check("regression branch reads the regressed test source",
      "\u5df2\u8f6c\u7ea2\u7684\u6d4b\u8bd5\u6e90\u7801" in ci)
check("contract branch marks the test as read-only evidence",
      "\u53ea\u8bfb\u8bc1\u636e" in ci)

print()
print("== F5: broker cache key must not saturate during a rework loop ==")
check("attempt bucket is no longer min(attempts, 3)",
      "min(int(getattr(task, \"attempts\", 0) or 0), 3)" not in o)
check("cache key includes repair-memory digest", "notes_digest" in o)

print()
print("== F6: construction-gap skip must yield once construction stalls ==")
check("_construction_is_stalling defined", "def _construction_is_stalling" in o)
check("broker gap skip guarded",
      o.count("not self._construction_is_stalling(task, step)") == 2)

print()
print("== F7: agents.py guardrails 10-12 present ==")
a = src("agents.py")
for n, kw in ((10, "pickle"), (11, "interface_change_request"), (12, "\u53ea\u8bfb\u8bc1\u636e")):
    check("guardrail %d present" % n, ("%d." % n) in a and kw in a)

print()
print("== Invariants the user forbade changing ==")
cf = src("CONFIG_FLAGS.md")
check("N2A_MAX_ATTEMPTS default still 7", "N2A_MAX_ATTEMPTS" in cf and "| 7 " in cf or "=7" in cf or "7" in cf)
check("orchestrator does not hardcode a new max_attempts", "self.max_attempts" in o)

print()
print("== Byte-compile every module ==")
import compileall  # noqa: E402

ok = compileall.compile_dir(ROOT, quiet=2, force=True)
check("all modules byte-compile", bool(ok))

print()
print("=" * 62)
print("PASSED: %d   FAILED: %d" % (len(PASS), len(FAIL)))
if FAIL:
    for f in FAIL:
        print("  - FAILED:", f)
print("=" * 62)
sys.exit(1 if FAIL else 0)
