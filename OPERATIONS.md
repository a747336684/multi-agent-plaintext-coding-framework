# Operations Guide

This guide describes how to run, resume, debug, and release the multi-agent coding framework.

## 1. Normal run

```bash
cd /path/to/multi_agent_framework
export N2A_KEY=your_api_key
export N2A_ACCOUNTS=4
export N2A_PARALLEL=4
python3 run.py
```

`run.py` creates or resumes the workspace configured by `N2A_WS`.

Default workspace:

```text
./project_ws
```

Durable state:

```text
project_ws/project.json
project_ws/transcript.jsonl
project_ws/RUN_METRICS.json
project_ws/RUN_METRICS.md
```

## 2. Resume after interruption

Re-run the same command:

```bash
python3 run.py
```

The task board is loaded from `project.json`. By default, previously blocked tasks are reopened and attempt counts are reset:

```bash
export N2A_RETRY_BLOCKED=1
```

To keep blocked tasks blocked:

```bash
export N2A_RETRY_BLOCKED=0
```

## 3. Recommended default full-control mode

These are already the intended defaults, but making them explicit is useful for CI or batch runs:

```bash
export N2A_REPAIR_MODE=classifier
export N2A_CHANGESET=1
export N2A_QUALITY_GATES=1
export N2A_INTERFACES=1
export N2A_REPLAN=1
export N2A_TASK_SANDBOX=1
export N2A_STRUCTURED_CONTRACTS=1
export N2A_BROKER=1
export N2A_EXPLORE=1
export N2A_EXPLORE_ROUNDS=3
export N2A_SINGLE_FILE=1
export N2A_SHADOW_WORKSPACE=1
python3 run.py
```

## 4. Debug profile

Use this when investigating prompt/context, shadow merge, or a specific task failure:

```bash
export N2A_TRANSCRIPT_FULL_MESSAGES=1
export N2A_KEEP_SHADOW=1
export N2A_PROMPT_FULL=0
python3 run.py
```

Debug artifacts:

| Artifact | Use |
|---|---|
| `transcript.jsonl` | Full prompt/reply audit trail when enabled. |
| `.debug/` | Debug dumps from the orchestrator. |
| `.n2a_shadow/<task_id>/` | Kept only when `N2A_KEEP_SHADOW=1`. |
| `failure_dump.jsonl` | Replayable failed scenario records. |
| `RUN_METRICS.*` | Final run metrics. |

## 5. RAM-disk / low disk write mode

For a RAM-backed workspace:

```bash
export N2A_RAMROOT=/dev/shm/n2a
python3 run.py
```

`run.py` will place the default workspace under:

```text
$N2A_RAMROOT/project_ws
```

Replay can also use RAM-backed scratch:

```bash
export N2A_REPLAY_TMPDIR=/dev/shm/n2a_replay
python3 replay_bench.py replay-repair project_ws --mock
```

## 6. Shadow workspace operations

Shadow mode is enabled by default:

```bash
export N2A_SHADOW_WORKSPACE=1
```

Behavior:

1. The main workspace is hashed.
2. A per-task shadow copy is created under `.n2a_shadow/<task_id>/`.
3. Coder and Reviewer run inside that shadow workspace.
4. After tests and review pass, files are merged back into the main workspace.
5. Mainline merge is serialized and hash-checked.
6. If main changed since fork, the task becomes `rework` and a merge conflict is recorded.

Keep shadows for debugging:

```bash
export N2A_KEEP_SHADOW=1
```

Disable shadow mode only for debugging or compatibility:

```bash
export N2A_SHADOW_WORKSPACE=0
```

## 7. ChangeSet operations

ChangeSets are enabled by default:

```bash
export N2A_CHANGESET=1
```

A task ChangeSet records:

- manifest files and statuses,
- writes with `before_hash` / `after_hash`,
- bounded unified diff artifacts,
- tests run,
- merge artifacts,
- commit/rollback status.

Single-file construction is enabled by default:

```bash
export N2A_SINGLE_FILE=1
```

If a task appears blocked by manifest policy, inspect `project.json` under its ChangeSet id and check manifest row statuses.

## 8. Quality gates

Quality gates are enabled by default:

```bash
export N2A_QUALITY_GATES=1
```

They may run:

- task tests,
- impacted tests,
- contract tests,
- regression / previously failed tests.

Reviewer approval is not accepted if quality gates fail.

## 9. Replay workflow after a run

Summarize replay input fidelity:

```bash
python3 replay_bench.py summarize project_ws --json replay_summary.json
```

Run offline mock replay plumbing:

```bash
python3 replay_bench.py replay-repair project_ws \
  --policy floor,broker \
  --samples 1 \
  --mock \
  --json replay_mock.json \
  --csv replay_mock.csv
```

Compare existing replay output without calling models:

```bash
python3 replay_bench.py compare replay_mock.json \
  --baseline floor \
  --candidate broker \
  --min-compared 1 \
  --fail-on-regression \
  --json replay_gate.json
```

## 10. CI examples

### Smoke compile and local tests

```bash
python3 -m py_compile *.py
python3 test_p4_interfaces.py
python3 test_p5_replan.py
python3 test_p5_convergence.py
python3 test_repair_memory.py
```

### Replay compare gate

```bash
python3 replay_bench.py compare replay.json \
  --baseline floor \
  --candidate broker \
  --min-compared 20 \
  --min-net-wins 0 \
  --fail-on-regression \
  --json replay_gate.json
```

Exit code:

- `0`: gate passed.
- `1`: gate failed.
- `2`: command/input error in commands that use that convention.

## 11. Release checklist

Before packaging a release:

```bash
python3 -m py_compile *.py
python3 tests_smoke/test_latest_stress_controls.py
python3 tests_smoke/test_adaptive_stress_controls.py
python3 tests_smoke/test_stress_summary_md.py
python3 tests_smoke/test_stress_regression_fixes.py
python3 tests_smoke/test_golden_path_e2e.py
python3 tests_smoke/test_replay_pairwise.py
python3 tests_smoke/test_changeset_metadata.py
python3 tests_smoke/test_shadow_workspace_isolation.py
python3 tests_smoke/test_behavior_contract_runtime_governance.py
python3 tests_smoke/test_replay_summary.py
python3 tests_smoke/test_run_metrics.py
python3 tests_smoke/test_contract_test_governance.py
python3 tests_smoke/test_impact_graph_contracts.py
python3 tests_smoke/test_contracts_model.py
python3 tests_smoke/test_single_file_manifest.py
python3 tests_smoke/test_explore_protocol.py
python3 test_p4_interfaces.py
python3 test_p5_replan.py
python3 test_p5_convergence.py
python3 test_repair_memory.py
```

Then package:

```bash
zip -qr multi_agent_framework_release.zip .
```

## 12. Troubleshooting

| Symptom | First check |
|---|---|
| Task remains `blocked` | Re-run with `N2A_RETRY_BLOCKED=1` or inspect task feedback. |
| Coder keeps modifying multiple files | Confirm `N2A_SINGLE_FILE=1` and inspect ChangeSet manifest. |
| Shadow merge conflict | Inspect `project.json` ChangeSet `merge_conflicts` and `artifacts`. |
| Replay corpus is thin | Run `replay_bench.py summarize project_ws` and check field coverage. |
| CI compare fails due to sample size | Increase replay corpus or lower `--min-compared`. |
| Excess prompt size | Keep `N2A_PROMPT_FULL=0`; use broker and EXPLORE defaults. |
| Need full debugging context | Set `N2A_TRANSCRIPT_FULL_MESSAGES=1` and `N2A_KEEP_SHADOW=1`. |
