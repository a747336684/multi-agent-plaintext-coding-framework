# Replay Bench Guide

`replay_bench.py` is the framework's experiment and governance tool. It lets you evaluate context/repair policies on frozen failure scenarios without re-running an entire end-to-end coding project.

## 1. Inputs

Replay uses two durable artifacts produced by normal runs:

| Artifact | Purpose |
|---|---|
| `failure_dump.jsonl` | High-fidelity failure scenarios. |
| `project.json` | Contracts, task metadata, history, and ChangeSet references. |
| `RUN_METRICS.json` | Metrics summary used by `summarize`. |

A directory containing these files can be passed directly to replay commands.

## 2. Summarize replay corpus fidelity

```bash
python3 replay_bench.py summarize project_ws --json replay_summary.json
```

This command is API-free and reports:

- number of projects,
- number of failure dumps,
- scenario count,
- failure kind distribution,
- field coverage,
- gate levels,
- run metrics including ChangeSet artifacts and shadow merge counts.

Use this before any policy comparison. If field coverage is low, replay results may not represent the real run accurately.

## 3. Check classifier replay

```bash
python3 replay_bench.py check-classifier corpus.jsonl --json classifier_check.json
```

This is deterministic and API-free. It reclassifies frozen failure records with the current `failure_classifier.py` and reports old/new distributions.

## 4. Run repair replay

```bash
python3 replay_bench.py replay-repair project_ws \
  --policy floor,broker,legacy \
  --samples 3 \
  --workers 4 \
  --json replay.json \
  --csv replay.csv
```

Policies:

| Policy | Meaning |
|---|---|
| `legacy` | Older repair mode with minimal context. |
| `floor` | Deterministic context floor without broker. |
| `broker` | Context Broker / candidate menu enabled. |

Useful options:

| Option | Meaning |
|---|---|
| `--samples N` | Number of model samples per scenario/policy. |
| `--limit N` | Cap scenario count for quick tests. |
| `--kinds a,b` | Restrict to failure kinds. |
| `--workers N` | Scenario-level parallelism. |
| `--tmpdir PATH` | Scratch directory; use RAM disk for low disk writes. |
| `--mock` | Offline plumbing test without real model calls. |
| `--json PATH` | Structured replay result. |
| `--csv PATH` | Per-scenario pairwise rows. |

## 5. Pairwise comparison

`replay-repair` JSON includes:

```json
{
  "results": {},
  "per_kind": {},
  "source_summary": {},
  "per_scenario": [],
  "pairwise": {},
  "gate": {}
}
```

For each pair of policies, `pairwise` includes:

- `both_pass`
- `both_fail`
- `only_<policy>`
- `winner`
- `net_wins_for_a`
- `by_kind`
- exact McNemar p-value
- Yates-corrected chi-square approximation

## 6. Compare existing replay output

You can re-analyze a previous replay without model calls:

```bash
python3 replay_bench.py compare replay.json --samples 3 --json pairwise.json
```

CSV also works:

```bash
python3 replay_bench.py compare replay.csv --samples 3 --json pairwise.json
```

The compare JSON keeps pairwise fields at the top level for backward compatibility:

```json
{
  "threshold": 2,
  "samples": 3,
  "pairs": [],
  "gate": {}
}
```

## 7. CI compare gate

Use compare gates to turn replay output into pass/fail governance.

Example:

```bash
python3 replay_bench.py compare replay.json \
  --baseline floor \
  --candidate broker \
  --min-compared 20 \
  --min-net-wins 1 \
  --fail-on-regression \
  --json replay_gate.json
```

Gate options:

| Option | Meaning |
|---|---|
| `--baseline POLICY` | Baseline policy. |
| `--candidate POLICY` | Candidate policy. |
| `--min-compared N` | Fail if fewer paired rows are available. |
| `--min-net-wins N` | Fail if candidate net wins vs baseline are below N. |
| `--max-p-exact P` | Fail if exact McNemar p-value is greater than P. |
| `--require-significant` | Equivalent significance requirement: exact p-value < 0.05. |
| `--fail-on-regression` | Fail if candidate has negative net wins. |

Exit code:

- `0`: gate passed.
- `1`: gate failed.

## 8. Recommended experiment workflow

1. Run a normal project with failure dumps enabled.
2. Summarize corpus:

   ```bash
   python3 replay_bench.py summarize project_ws --json summary.json
   ```

3. Run replay:

   ```bash
   python3 replay_bench.py replay-repair project_ws \
     --policy floor,broker \
     --samples 3 \
     --json replay.json \
     --csv replay.csv
   ```

4. Compare and gate:

   ```bash
   python3 replay_bench.py compare replay.json \
     --baseline floor \
     --candidate broker \
     --min-compared 20 \
     --fail-on-regression \
     --json gate.json
   ```

5. Archive:

   ```text
   summary.json
   replay.json
   replay.csv
   gate.json
   RUN_METRICS.json
   failure_dump.jsonl
   ```

## 9. Interpreting results

- High total success rate but weak pairwise wins may mean both policies solve the same easy scenarios.
- A candidate with many `only_candidate` wins and low p-value is likely a real improvement.
- A candidate with negative net wins should usually fail CI, even if its aggregate pass rate looks similar.
- Low `compared` count means the experiment is underpowered.
- Always inspect `by_kind` to see whether a policy helps specific failure families but hurts others.
