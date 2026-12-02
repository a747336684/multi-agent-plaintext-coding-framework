# -*- coding: utf-8 -*-
"""v18 L0.6 文件自洽性静态预检的冒烟测试。

直接对标 variant_1 压测中出现频次最高的三类运行期 TypeError：
  22× DummyMessage.__init__() missing 2 required positional arguments
  15× '_MessageFactory' object is not callable
   9× Message.__init__() missing 1 required positional argument
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import static_selfcheck as SSC  # noqa: E402


def _viol(src, name="tests/test_x.py"):
    return SSC.check_source(name, src)


def test_local_call_missing_positional_args():
    src = (
        "class DummyMessage:\n"
        "    def __init__(self, sender, recipient, payload, tick):\n"
        "        self.sender = sender\n"
        "\n"
        "def test_a():\n"
        "    m = DummyMessage('a', 'b')\n"
    )
    v = _viol(src)
    kinds = {x["kind"] for x in v}
    assert "local_call_arity" in kinds, v


def test_local_call_unexpected_kwarg():
    src = (
        "class Helper:\n"
        "    def __init__(self, a, b=1):\n"
        "        pass\n"
        "\n"
        "h = Helper(1, c=2)\n"
    )
    v = _viol(src)
    assert any(x["kind"] == "local_unexpected_kwarg" for x in v), v


def test_module_level_instance_not_callable():
    src = (
        "class _MessageFactory:\n"
        "    def make(self, sender, recipient, topic, payload, tick=None):\n"
        "        return (sender, recipient, topic, payload, tick)\n"
        "\n"
        "MessageFactory = _MessageFactory()\n"
        "\n"
        "def test_b():\n"
        "    m = MessageFactory('a', 'b', 't', {})\n"
    )
    v = _viol(src)
    assert any(x["kind"] == "not_callable_instance" for x in v), v


def test_frozen_type_stub_detected():
    src = (
        "class DummyMessage:\n"
        "    def __init__(self, sender, recipient, payload, tick):\n"
        "        pass\n"
    )
    v = SSC.check_source("tests/test_x.py", src, frozen_names={"Message"})
    assert any(x["kind"] == "frozen_type_stub" for x in v), v


def test_clean_file_has_no_violations():
    src = (
        "from miniagents.messages import MessageFactory\n"
        "\n"
        "def test_ok():\n"
        "    m = MessageFactory.make('a', 'b', 't', {'x': 1})\n"
        "    assert m is not None\n"
    )
    assert _viol(src) == []


def test_star_args_are_not_flagged():
    src = (
        "class Flexible:\n"
        "    def __init__(self, *args, **kwargs):\n"
        "        pass\n"
        "\n"
        "f = Flexible(anything=1)\n"
    )
    assert _viol(src) == []


def test_render_is_tagged_for_classifier():
    src = (
        "class DummyMessage:\n"
        "    def __init__(self, a, b):\n"
        "        pass\n"
        "\n"
        "d = DummyMessage()\n"
    )
    text = SSC.render_self_consistency_violations(_viol(src))
    assert text.startswith("[L0.6 \u6587\u4ef6\u81ea\u6d3d\u6027\u9759\u6001\u9884\u68c0]")
