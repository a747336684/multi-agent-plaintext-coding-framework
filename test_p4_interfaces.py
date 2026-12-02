"""P4 接口治理端到端验收（standalone，直接 `python3 test_p4_interfaces.py`）。

覆盖 §14.1–14.4：
  1) freeze_task_interface -> 生成 INTERFACES.md + tests/contract/ 结构契约测试
  2) 契约测试对“未漂移”的实现应 PASS
  3) 静默修改公开签名（参数名漂移）后，契约测试应 FAIL（点名捕获）
  4) 提交 interface_change_request -> 更新冻结签名 + 重生成契约测试 +
     自动重开下游调用方任务；此后契约测试重新 PASS

退出码 0 = 全部通过；非 0 = 有断言失败。
"""
import importlib.util
import os
import subprocess
import sys
import shutil
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import interfaces as IFACE  # noqa: E402
from tools import Workspace  # noqa: E402
from project import ProjectState, Task, STATUS_DONE, STATUS_REWORK  # noqa: E402

PRODUCER_REL = "strutils.py"

PRODUCER_V1 = '''\
def slugify(text, sep="-"):
    """把任意文本转 slug。"""
    return sep.join(str(text).lower().split())


class Registry:
    def __init__(self, name):
        self.name = name
        self._items = {}

    def add(self, key, value):
        self._items[key] = value
        return self
'''

# v2：静默漂移——slugify 的第二个参数从 sep 改名为 delimiter（破坏调用方）。
PRODUCER_V2 = '''\
def slugify(text, delimiter="-"):
    """把任意文本转 slug（参数已改名，模拟接口漂移）。"""
    return delimiter.join(str(text).lower().split())


class Registry:
    def __init__(self, name):
        self.name = name
        self._items = {}

    def add(self, key, value):
        self._items[key] = value
        return self
'''


# 契约测试依赖 pytest（生产环境的质量闸门就是跑 pytest）。若沙箱无 pytest，
# 则用下面的无 pytest 回退 runner：每次都开新子进程（刷新 import 缓存），
# 注入一个极小 pytest 垫片（仅 fail()），导入每个契约测试文件并逐个运行 test_*。
_HAS_PYTEST = importlib.util.find_spec("pytest") is not None

_FALLBACK_RUNNER = '''\
import glob
import importlib.util
import os
import sys

shim_dir, root = sys.argv[1], sys.argv[2]
sys.path.insert(0, shim_dir)  # 提供垫片 pytest
cdir = os.path.join(root, "tests", "contract")
failed = False
for path in sorted(glob.glob(os.path.join(cdir, "test_contract_*.py"))):
    spec = importlib.util.spec_from_file_location(
        "ct_" + os.path.splitext(os.path.basename(path))[0], path)
    mod = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(mod)
    except Exception as e:
        print("IMPORT-FAIL", os.path.basename(path), repr(e)); failed = True; continue
    for name in sorted(dir(mod)):
        if name.startswith("test_") and callable(getattr(mod, name)):
            try:
                getattr(mod, name)()
            except Exception as e:
                print("FAIL", name, repr(e)); failed = True
sys.exit(1 if failed else 0)
'''

_PYTEST_SHIM = '''\
def fail(msg=""):
    raise AssertionError(msg)


def _noop(*a, **k):
    return None


class _Mark:
    def __getattr__(self, name):
        return _noop


mark = _Mark()
'''


def _make_fallback_dir():
    d = tempfile.mkdtemp(prefix="p4_pyshim_")
    with open(os.path.join(d, "pytest.py"), "w", encoding="utf-8") as f:
        f.write(_PYTEST_SHIM)
    with open(os.path.join(d, "_runner.py"), "w", encoding="utf-8") as f:
        f.write(_FALLBACK_RUNNER)
    return d


def _run_contract_tests(ws, fallback_dir=None):
    if _HAS_PYTEST:
        return ws.run(f'"{sys.executable}" -m pytest -q {IFACE.CONTRACT_TEST_DIR}')
    # 无 pytest 回退：新进程跑自写 runner
    proc = subprocess.run(
        [sys.executable, os.path.join(fallback_dir, "_runner.py"), fallback_dir, ws.root],
        capture_output=True, text=True)
    return proc.returncode, (proc.stdout + proc.stderr)


def main():
    root = tempfile.mkdtemp(prefix="p4_iface_")
    fallback_dir = None if _HAS_PYTEST else _make_fallback_dir()
    if not _HAS_PYTEST:
        print("[warn] 未检测到 pytest，使用无 pytest 回退 runner 验证（生产环境仍走 pytest）。")
    failures = []
    try:
        ws = Workspace(root)
        ws.write_file(PRODUCER_REL, PRODUCER_V1)

        state = ProjectState(goal="p4 acceptance", path=os.path.join(root, "project.json"))
        producer = Task(id="T1", title="strutils", files=[PRODUCER_REL])
        consumer = Task(id="T2", title="consumer", files=["app.py"], deps=["T1"],
                        status=STATUS_DONE)
        state.tasks = [producer, consumer]
        # 下游调用方（引用 slugify）——用于验证 ICR 会自动重开它。
        ws.write_file("app.py", "import strutils\n\n\ndef run():\n    return strutils.slugify('Hello World')\n")

        # 1) 冻结 + 生成契约资产
        fr = IFACE.freeze_task_interface(producer, state, ws)
        md_path = os.path.join(root, IFACE.INTERFACES_FILE)
        if not os.path.exists(md_path):
            failures.append("INTERFACES.md 未生成")
        if not fr.get("contract_tests"):
            failures.append("未生成任何结构契约测试")
        else:
            for rel in fr["contract_tests"]:
                if not os.path.exists(os.path.join(root, rel)):
                    failures.append(f"契约测试文件缺失：{rel}")
        if "slugify" not in (producer.public_symbols or []):
            failures.append(f"public_symbols 未包含 slugify：{producer.public_symbols}")

        # 2) 未漂移实现 -> 契约测试应通过
        code, out = _run_contract_tests(ws, fallback_dir)
        if code != 0:
            failures.append(f"步骤2：未漂移时契约测试本应通过，却失败：\n{out[-1200:]}")

        # 3) 静默漂移签名 -> 契约测试应失败
        ws.write_file(PRODUCER_REL, PRODUCER_V2)
        breaks = IFACE.detect_interface_break(ws, state)
        if not any(b.get("symbol") == "slugify" and b.get("reason") == "signature" for b in breaks):
            failures.append(f"detect_interface_break 未识别 slugify 签名漂移：{breaks}")
        code, out = _run_contract_tests(ws, fallback_dir)
        if code == 0:
            failures.append("步骤3：签名漂移后契约测试本应失败，却通过了（漏网）。")

        # 4) 提交 interface_change_request -> 受控变更
        reply = (
            "我需要修改公开签名以支持自定义分隔符。\n"
            '{"type": "interface_change_request", "symbol": "slugify", '
            '"new_signature": "(text, delimiter=\'-\')", '
            '"reason": "参数改名 sep->delimiter", "affected_callers": ["app.py"]}\n'
        )
        icr = IFACE.parse_interface_change_request(reply)
        if not icr:
            failures.append("parse_interface_change_request 未能解析出 ICR")
        else:
            outcome = IFACE.handle_interface_change_request(icr, producer, state, ws)
            if not outcome.get("ok"):
                failures.append(f"handle_interface_change_request 返回 ok=False：{outcome}")
            if consumer.status != STATUS_REWORK:
                failures.append(f"下游调用方 T2 未被自动重开，status={consumer.status}")
            if "T1" not in (consumer.reopened_by or []):
                failures.append(f"T2.reopened_by 未记录 T1：{consumer.reopened_by}")
            # 冻结签名应已更新为新参数名
            frz = state.frozen_interfaces.get(PRODUCER_REL, {}).get("symbols", {}).get("slugify", {})
            if (frz.get("params") or [])[:2] != ["text", "delimiter"]:
                failures.append(f"冻结签名未更新为新参数名：{frz}")
            # 契约测试已按新接口重生成 -> 现在应通过
            code, out = _run_contract_tests(ws, fallback_dir)
            if code != 0:
                failures.append(f"步骤4：受控变更后契约测试本应通过，却失败：\n{out[-1200:]}")
    finally:
        shutil.rmtree(root, ignore_errors=True)
        if fallback_dir:
            shutil.rmtree(fallback_dir, ignore_errors=True)

    if failures:
        print("P4 ACCEPTANCE: FAIL")
        for f in failures:
            print("  - " + f)
        return 1
    print("P4 ACCEPTANCE: OK（冻结/契约生成/漂移捕获/受控变更/自动重开 全部通过）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
