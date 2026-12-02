# Multi-Agent Coding Framework Architecture

This document describes the current layered architecture of the framework. It is the high-level map for maintainers; operational commands and environment variables are documented in `OPERATIONS.md`, `CONFIG_FLAGS.md`, and `REPLAY_BENCH_GUIDE.md`.

## 1. Goal

The framework coordinates a Lead Coder and Reviewer over a durable local project workspace. It turns a large coding goal into a dependency-aware task graph, executes tasks in isolation, verifies changes through tests and quality gates, records auditable ChangeSets, and produces replay data for policy experiments.

Design priorities:

1. **Deterministic control plane**: state is durable in `project.json`; tests are the authority.
2. **Bounded context**: avoid full-repo prompt stuffing; use deterministic floor, candidate menu, broker, and EXPLORE pull protocol.
3. **Auditable writes**: ChangeSet manifest + per-write hashes + bounded unified diff artifacts.
4. **Safe parallelism**: task execution in per-task shadow workspaces; mainline merge is serialized and conflict-aware.
5. **Replayable governance**: `failure_dump.jsonl`, `RUN_METRICS.*`, and `replay_bench.py` provide reproducible policy evaluation and CI gates.

## 2. Runtime layers

### Planner and durable task board

- `project.py` defines `ProjectState`, `Task`, task statuses, dependency logic, history, contracts, and world rules.
- `orchestrator.py` starts with planning, persists `project.json`, and can resume after interruption.
- Planner produces:
  - task graph and file ownership,
  - `WORLD_SPEC` / world rules,
  - task-level contract references,
  - optional behavior contracts.

### Deterministic context floor

Repair prompts are not expanded by attempt count. Instead, the framework builds a deterministic floor:

- failure summary first,
- relevant `WORLD_SPEC` rules,
- task contracts,
- direct dependency public signatures,
- target file snapshots or signatures,
- targeted failure context from `failure_classifier.py` and `context_index.py`.

This prevents the old anti-pattern where repeated failure blindly increases prompt size.

### ContextIndex, Context Broker, and candidate menu

- `context_index.py` builds a lightweight index from files, symbols, tests, dependency closures, and failure evidence.
- `build_candidate_menu()` produces a closed menu of context candidates rather than free-form file browsing.
- `context_broker.py` chooses a bounded context pack from this menu.
- `orchestrator.py` logs `context_menu_built` and `context_menu_applied` for metrics and replay.

### EXPLORE / Pull protocol

- `agents.py` defines an EXPLORE prompt protocol.
- `tools.py` implements read-only bounded actions:
  - `read_file`
  - `grep`
  - `get_signature`
  - `find_callers`
  - `show_test`
  - `request_context`
  - `ready_to_write`
- EXPLORE forbids writes and runs exactly one JSON action per round.
- The goal is to pull necessary evidence before writing without exposing arbitrary workspace access.

### ChangeSet and single-file manifest construction

- `changeset.py` tracks one task-level ChangeSet.
- Each ChangeSet records:
  - `id`, `task_id`, `base_revision`, `status`,
  - `files` / `paths`,
  - `manifest`,
  - `writes`,
  - `tests_run`,
  - `artifacts`,
  - `diff_summary`,
  - rollback/commit metadata.
- `N2A_SINGLE_FILE=1` enforces manifest-driven single-file construction. The Coder may only write the current manifest target file unless explicitly permitted by the protocol.
- Each write records `before_hash`, `after_hash`, bounded unified diff, and manifest hashes.

### Structured contracts and behavior governance

- `contracts_model.py` normalizes and validates structured contracts.
- `orchestrator.py` writes `CONTRACTS.json`, `CONTRACTS.md`, and `CONTRACT_TEST_GOVERNANCE.md`.
- Behavior/invariant contracts must have test coverage.
- Runtime governance can create/link contract test tasks, such as `CT-...`, when missing behavior tests are detected.

### ImpactGraph and Quality Gates

- `impact_graph.py` builds file dependencies, reverse dependencies, symbol references, contract-test mappings, and impacted tests.
- `quality_gates.py` runs targeted quality gates:
  - task-level tests,
  - impacted tests,
  - contract tests,
  - previously failed/regression tests.
- The gate result is authoritative. Reviewer approval cannot override failing tests.

### Shadow Workspace isolation and parallelism

- `tools.py` implements:
  - `workspace_file_hashes()`
  - `create_shadow_workspace()`
  - `changed_files_since()`
  - `merge_shadow_workspace()`
- `orchestrator.py` runs task work and review in per-task `.n2a_shadow/<task_id>/` workspaces.
- Task work can run concurrently using thread-local workspace routing.
- Only final mainline merge is serialized by a merge lock.
- Merge conflicts set the task back to `rework` and record artifacts in the task ChangeSet.

### Metrics and replay governance

- `metrics.py` writes `RUN_METRICS.json` and `RUN_METRICS.md` from durable state.
- `orchestrator.py` writes high-fidelity `failure_dump.jsonl` entries for replay.
- `replay_bench.py` supports:
  - `freeze`
  - `check-classifier`
  - `summarize`
  - `replay-repair`
  - `compare`
- Replay now includes pairwise policy comparison, exact McNemar p-values, and CI-style compare gates.

## 3. Main control flow

1. Load or create workspace and `project.json`.
2. Plan task graph, world rules, and contracts.
3. Claim dependency-ready tasks.
4. For each task:
   1. Create ChangeSet.
   2. Optionally create shadow workspace.
   3. Build deterministic context floor and brokered context pack.
   4. Optionally run EXPLORE rounds.
   5. Enforce single-file manifest construction.
   6. Apply file writes/patches and record ChangeSet write artifacts.
   7. Run tests and quality gates.
   8. Run Reviewer only after tests pass.
   9. Merge shadow workspace or mark merge conflict.
   10. Commit/rollback ChangeSet and persist metrics.
5. Write final `RUN_METRICS.*`.

## 4. Important artifacts

| Artifact | Producer | Purpose |
|---|---|---|
| `project.json` | `ProjectState` | Durable task board and run state |
| `transcript.jsonl` | `Orchestrator` | LLM input/output audit log |
| `WORLD_SPEC.md` | `Orchestrator` | Human-readable global rules |
| `CONTRACTS.json` / `CONTRACTS.md` | `contracts_model.py` / `Orchestrator` | Structured contract artifacts |
| `CONTRACT_TEST_GOVERNANCE.md` | `contracts_model.py` / `Orchestrator` | Behavior contract test coverage |
| `failure_dump.jsonl` | `Orchestrator` | Replay corpus source |
| `RUN_METRICS.json` / `RUN_METRICS.md` | `metrics.py` | Run metrics and governance summary |
| `.n2a_shadow/<task_id>/` | `tools.py` / `Orchestrator` | Temporary per-task workspace |

## 5. Design invariants

1. The local test/gate result is the only authoritative completion signal.
2. Reviewer approval is ignored if tests fail.
3. Prompt growth must be intentional and bounded.
4. EXPLORE is read-only and finite.
5. Writes are manifest-governed when `N2A_SINGLE_FILE=1`.
6. ChangeSets must preserve enough provenance to audit what changed without storing full unlimited file contents.
7. Shadow merge must never overwrite a concurrently changed mainline file.
8. Replay experiments must compare policies over the same scenario rows.
9. CI gates must fail with non-zero exit code when configured thresholds are not met.
