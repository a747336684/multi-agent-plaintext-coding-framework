"""
离线验证：不联网，用 MockClient 跑通“规划->编码->pytest 闸门->审查”整条循环。
pytest 会真跑，因此能真实验证工具层 + 编排器 + 收敛闸门。
目标项目：一个小字符串工具包 strutils（slugify + is_palindrome）。
"""
import json
import shutil
import sys

from n2a_client import MockClient
from project import ProjectState
from tools import Workspace
from orchestrator import Orchestrator

WS = "/tmp/agentv2_demo"
shutil.rmtree(WS, ignore_errors=True)

# --- Mock 回复：根据 system 里的角色标记 + user 里的任务 id 选回复 ---

PLAN = {
    "contracts": "# 接口契约\n- strutils.slugify(s:str)->str\n- strutils.is_palindrome(s:str)->bool",
    "tasks": [
        {"id": "T1", "title": "实现 slugify", "detail": "小写+连字符",
         "files": ["strutils.py", "test_slugify.py"], "deps": [],
         "acceptance": "slugify('Hello World')=='hello-world'", "test_cmd": "python3 test_slugify.py"},
        {"id": "T2", "title": "实现 is_palindrome", "detail": "忽略大小写与空格",
         "files": ["strutils.py", "test_palindrome.py"], "deps": ["T1"],
         "acceptance": "is_palindrome('A man a plan a canal Panama')==True", "test_cmd": "python3 test_palindrome.py"},
    ],
}

STRUTILS_V1 = '''import re

def slugify(s):
    s = s.strip().lower()
    s = re.sub(r"[^a-z0-9]+", "-", s)
    return s.strip("-")
'''

STRUTILS_V2 = STRUTILS_V1 + '''
def is_palindrome(s):
    t = [c.lower() for c in s if c.isalnum()]
    return t == t[::-1]
'''

TEST_SLUG = '''from strutils import slugify
assert slugify("Hello World") == "hello-world"
assert slugify("  A_B ") == "a-b"
print("slug OK")
'''

TEST_PAL = '''from strutils import is_palindrome
assert is_palindrome("A man a plan a canal Panama")
assert not is_palindrome("hello")
print("pal OK")
'''


def responder(messages, model):
    sys_txt = messages[0]["content"]
    user_txt = messages[-1]["content"]
    if "PLANNER" in sys_txt:
        return "```json\n" + json.dumps(PLAN, ensure_ascii=False) + "\n```"
    if "LEAD CODER" in sys_txt or "[CODER]" in sys_txt or "[CODER-REPAIR]" in sys_txt:
        if "T1" in user_txt:
            acts = {"actions": [
                {"type": "write_file", "path": "strutils.py", "content": STRUTILS_V1},
                {"type": "write_file", "path": "test_slugify.py", "content": TEST_SLUG},
                {"type": "run", "cmd": "python3 test_slugify.py"},
                {"type": "done", "summary": "slugify 完成"},
            ]}
        else:  # T2
            acts = {"actions": [
                {"type": "read_file", "path": "strutils.py"},
                {"type": "write_file", "path": "strutils.py", "content": STRUTILS_V2},
                {"type": "write_file", "path": "test_palindrome.py", "content": TEST_PAL},
                {"type": "run", "cmd": "python3 test_palindrome.py"},
                {"type": "done", "summary": "is_palindrome 完成"},
            ]}
        return "```json\n" + json.dumps(acts, ensure_ascii=False) + "\n```"
    if "REVIEWER" in sys_txt:
        approved = "exit=0" in user_txt
        v = {"approved": approved, "feedback": "" if approved else "测试未过"}
        return "```json\n" + json.dumps(v, ensure_ascii=False) + "\n```"
    return "```json\n{\"actions\":[{\"type\":\"done\",\"summary\":\"noop\"}]}\n```"


def main():
    ws = Workspace(WS)
    state = ProjectState.load_or_create(f"{WS}/project.json", goal="实现 strutils 工具包")
    orch = Orchestrator(MockClient(responder), ws, state,
                        lead_model="opus-4.8", reviewer_model="opus-4.7",
                        max_parallel=3)  # 走并发调度路径，回归验证线程安全与就绪任务并行
    ok = orch.run()
    print("\n╔══ 最终产物 ══")
    print(ws.repo_map())
    print("╚══ all_done =", ok)
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
