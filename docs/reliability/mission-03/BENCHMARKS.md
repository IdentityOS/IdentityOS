# Mission 03 — paired benchmark and counterfactual status

## Runner state (verified)

`benchmarks/augmentation.py` now supports five conditions matching A–E:

| Condition | Arm | Context | Tools |
|-----------|-----|---------|-------|
| A | `bare` | none | none |
| B | `harness` | none | registry-backed tool interface |
| C | `idos` | standard (legacy) | native tools |
| D | `idos_compact` | compact | native tools |
| E | `idos_adaptive` | compact | routed: direct / grounded / agentic |

Mechanics verified by tests (no provider contact):

- manifest contains model, digest, commit, seed, per-family count, timeout,
  cases, arms and profiles;
- an existing output directory is resumable; completed pairs are skipped;
- each pair is written to a temporary file and moved with `os.replace`;
- an existing manifest must match exactly or the run is refused;
- the model digest is re-checked before every pair;
- `analyze` rejects duplicate/foreign case ids and mismatched digests;
- legacy five-arm run directories still validate (the required arm set comes
  from the manifest, not the current constant);
- incomplete cohorts report `planned`, `completed`, `complete: false` without
  discarding completed pairs;
- `paired_summary` reports wins, losses, both-pass/all-fail, delta, bootstrap CI,
  McNemar exact p (exploratory), per-arm latency/tokens/tasks-per-hour/errors.

Tests: `tests/test_augmentation_resume.py` (5), `tests/test_augmentation.py`
(3), `tests/test_augmentation_harness.py` (2).

## Why no cohort was run

The machine is a shared 7.9 GB host. At measurement time:

```
Mem:  7877 total, 7295 used, 127 free, 790 buff/cache, 582 available
Swap: 8191 total, 8178 used
load average: 8.81, 11.56, 10.61
```

A live runtime process held ≈3.7 GB RSS; no Ollama model was loaded. Loading a
1.3 GB 1B model with 0.58 GB available and exhausted swap would risk the
OOM-killer terminating the live runtime. The mission explicitly forbids killing
production processes, and a benchmark measured under swap thrash would be
invalid anyway.

Consequences:

- No per-model verified-success, token, latency, RSS, CPU or tasks/hour claim.
- P2.9 targets are **not evaluated**, not failed.
- No model was excluded for lack of capability; all four pinned tags remain
  available, but unavailable under the resource constraint.
- The 420-cases-per-model expansion was not started.

## Ouroboros counterfactual (P3.10)

Not run. Prerequisites: stable real-model access and a working adaptive mode
under load. The protocol remains paused. No persona, goal, tool or hidden
parameter was modified to steer a choice, because no run occurred.

## What would be needed

1. ≥4 GB free RAM and load < 4.
2. A frozen candidate commit and scorer (both exist in the runner).
3. Start with the 12-case cohort, then expand per model.
4. Keep `--out` unique per model/condition set; resume with the same manifest.
5. Record unavailable models honestly in the manifest rather than substituting.
