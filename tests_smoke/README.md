# Smoke & Regression Tests (`tests_smoke/`)

本目录包含框架各核心机制（ChangeSet 元数据、Shadow Workspace 隔离、上下文索引菜单、行为契约治理、影响图、回放对比与压力测试控制）的离线冒烟测试脚本。

## 运行方式

建议以独立脚本方式逐个执行（参考根目录 `FINAL_STATE.md` / `OPERATIONS.md`），也可先运行零依赖回归检查器：

```bash
python verify_v19.py
python tests_smoke/test_golden_path_e2e.py
python tests_smoke/test_latest_stress_controls.py
```
