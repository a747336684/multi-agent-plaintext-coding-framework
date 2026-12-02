# -*- coding: utf-8 -*-
"""v18 改动的回归冒烟（不依赖 pytest fixture，可裸跑）。

每一条断言都对应 stress_results_variant_1 里的一个实测失败模式。
"""
import ast
import io
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _read(name):
    with io.open(os.path.join(ROOT, name), encoding="utf-8") as f:
        return f.read()


def test_all_modules_compile():
    for fn in sorted(os.listdir(ROOT)):
        if fn.endswith(".py"):
            ast.parse(_read(fn))


def test_l06_gate_is_wired_before_l1():
    src = _read("quality_gates.py")
    assert "static_selfcheck" in src
    assert "N2A_SELF_CONSISTENCY_CHECK" in src
    assert src.index("L0.6") < src.index("# ---- L1")


def test_guardrails_ban_dummy_stubs_and_singleton_calls():
    src = _read("agents.py")
    assert "DummyXxx" in src or "Dummy" in src
    assert "not callable" in src


def test_reviewer_supports_scope_freeze_and_history():
    import agents as A
    import inspect
    sig = inspect.signature(A.reviewer_messages)
    assert "scope_freeze" in sig.parameters
    assert "prior_rejections" in sig.parameters


def test_format_retry_observation_has_skeleton():
    import agents as A

    class T:
        files = ["tests/test_bus.py"]

    obs = A.format_retry_observation(T())
    assert "FILE: tests/test_bus.py" in obs
    assert "```python" in obs


def test_classifier_recognizes_new_kinds():
    src = _read("failure_classifier.py")
    assert "self_consistency" in src
    assert '"format"' in src
    assert '"construction"' in src


def test_broker_cache_key_includes_attempt_bucket():
    src = _read("orchestrator.py")
    assert "attempt_bucket" in src


def test_converter_call_is_guarded_by_code_fence():
    src = _read("orchestrator.py")
    assert 'if not actions and ("```" in (reply or "")' in src


def test_replan_not_triggered_by_format_failures():
    src = _read("orchestrator.py")
    assert '_fk not in ("format", "syntax", "construction")' in src



def test_interfaces_detects_missing_required_arg():
    src = _read("interfaces.py")
    assert "missing_required_arg" in src
    assert "_missing_required" in src
