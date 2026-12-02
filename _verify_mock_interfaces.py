"""一次性验证：在 interfaces=True 下跑 mock 编排，确保冻结/契约生成路径不崩。"""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from tools import Workspace
from project import ProjectState
from orchestrator import Orchestrator
import run_mock

WS = tempfile.mkdtemp(prefix="mock_if_")
ws = Workspace(WS)
state = ProjectState.load_or_create(f"{WS}/project.json", goal="实现 strutils 工具包")
orch = Orchestrator(run_mock.MockClient(run_mock.responder), ws, state,
                    lead_model="opus-4.8", reviewer_model="opus-4.7",
                    max_parallel=3, interfaces=True, quality_gates=True)
ok = orch.run()
print("all_done =", ok)
fi = state.frozen_interfaces or {}
print("frozen_files =", list(fi.keys()))
frozen_events = [h for h in state.history if h.get("event") == "interface_frozen"]
print("interface_frozen events =", len(frozen_events))
print("INTERFACES.md exists =", os.path.exists(os.path.join(WS, "INTERFACES.md")))
cdir = os.path.join(WS, "tests", "contract")
print("contract tests =", os.listdir(cdir) if os.path.isdir(cdir) else "(none)")
sys.exit(0 if ok else 1)
