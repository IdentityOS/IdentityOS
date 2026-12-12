# Augmentation benchmark: conditions and runner

`benchmarks/augmentation.py` now runs five paired conditions on the same case,
same model tag and digest, same sampling settings and the same isolated
workspace root:

| Condition | Interface | Identity context | Retrieval | Action protocol |
|-----------|-----------|------------------|-----------|-----------------|
| `bare` | chat completions only | no | no | no |
| `harness` | native tools, executed through the authoritative capability registry | no | no | no |
| `idos` | IdentityOS runtime | legacy | indexed lexical | no |
| `idos_compact` | IdentityOS runtime | compact | indexed lexical | no |
| `idos_augmented` | IdentityOS runtime | compact | indexed lexical | yes |

`harness` is deliberately not a second runtime: it offers the same tool catalog
the runtime offers and executes model tool calls through the same
`CapabilityRegistry` validation path. It has no memory, goals, policy or context
composition. That isolates "tool interface" from "identity augmentation".

## Runner properties

* Model tag and digest are checked before every case and again at analysis.
* Each pair is written atomically; re-running the same output directory resumes
  and never rewrites an existing pair.
* Arm order is shuffled per case from a fixed seed, so the paired order is
  random but reproducible.
* Failures are recorded as arm results, not dropped.
* `analyze` rejects duplicate, foreign, incomplete or digest-mismatched pairs.
* Comparisons reported per run: bare→harness, bare→standard, bare→compact,
  bare→augmented, standard→compact, compact→augmented. Each includes wins,
  losses, delta in percentage points, a paired case bootstrap CI, an exact
  McNemar p-value (exploratory), latency, provider calls and token usage when
  the provider reports it.

## Status

Condition wiring and analysis are implemented and compile. A measured diagnostic
cohort has **not** yet completed for any model in this session: the host was
running a live runtime plus llama-server on 4 cores (load average 11–13) and
each native report seed alone took ~300 s. The runner is resumable:

```bash
python benchmarks/augmentation.py run \
  --model llama3.2:1b --out /tmp/opencode/aug-diagnostic --seed 20261211 \
  --per-family 2 --batch 2 --timeout 120
python benchmarks/augmentation.py analyze --out /tmp/opencode/aug-diagnostic
```

Two cases per family gives 12 diagnostic cases per model, the mission's starting
cohort; the same command with `--per-family 70` targets the full 420 paired
cases. No missing model is claimed as measured.

## What remains unproven

* The P2 targets (≥10 pp absolute improvement per model, ≥50% lower input
  tokens, ≤2× bare latency) are **not** established for this branch.
* Token accounting depends on the provider returning `usage`; when it does not,
  the summary reports `null` instead of estimating tokens from bytes.
