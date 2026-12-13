# Mission 03 — blockers

## B1: real-model benchmarks blocked by memory pressure

Observed on 2026-12-12, host timezone local:

```
$ free -m
               total        used        free      shared  buff/cache   available
Mem:            7877        7295         127          33         790         582
Swap:           8191        8178          13

$ uptime
 19:42:10 up 1 day, 18:31,  1 user,  load average: 8.81, 11.56, 10.61

$ ps -eo pid,rss,comm --sort=-rss | head -3
795244 3768172 python
```

A live runtime holds ≈3.7 GB; swap is exhausted. Ollama had no model loaded.
The smallest pinned tag (`llama3.2:1b`) is ≈1.3 GB on disk and needs comparable
RAM. Loading it with 0.58 GB available risks the OOM killer and would make any
latency measurement meaningless through swap thrash.

**Blocked:** six-seed native report rerun, 12-case paired cohort, per-model
resource metrics, 420-case expansion, real-model Ouroboros.

**Not blocked / completed:** all deterministic tests, composition and routing
probes, token accounting, runner persistence tests.

## B2: tokenizer unavailable

Neither `tiktoken` nor a local Hugging Face tokenizer is installed. All token
numbers are labelled `conservative_fallback_estimate`. No provider receipt is
claimed.

## B3: 1M-record retrieval untested

The 100k probe used 258 MB; 1M would need roughly 2.5 GB plus the model/runtime.
The probe has an RSS guard so a future run skips rather than exhausting the
host.

## B4: native tool support varies by model

Mission 02 established that `gemma3:4b` refuses native tools (HTTP 400), so the
standard arm is not evaluable for it. This remains a model limitation, not a
runtime regression.

## B5: Ouroboros continuity

The counterfactual needs a stable real model and adaptive mode under load. Both
are blocked by B1. The protocol is paused; no live message, email, merge or
credential change was made.
