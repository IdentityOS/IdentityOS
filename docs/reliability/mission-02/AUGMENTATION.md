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

## Measured diagnostic (llama3.2:1b, digest `baf6a787…`)

Two paired cases completed in `raw/augmentation-diagnostic-2/`. An earlier
single pair (`raw/augmentation-diagnostic-1/`) predates the compact byte-guard
fix, so its compact arms blocked; O7 records it and it is not used for the
comparison below. Strict exact-match scoring includes the
instruction constraint: "Reply with the integer only" is not satisfied by
prose that contains the integer.

| Case | bare | harness | standard | compact | augmented |
|------|------|---------|----------|---------|-----------|
| `arithmetic-0000` (512×91, integer only) | fail — `UNKNOWN` | fail — empty after 3 tool rounds | fail — emitted a tool-definition JSON | fail — computed **46592 correctly** but replied with a sentence | fail — computed 46288 (wrong) |
| `unknown-0000` (sister's book → UNKNOWN) | **pass** — `UNKNOWN` | fail — empty | fail — unnecessary calc call, then confidence notice | fail — emitted a tool-definition JSON | fail — replied `DONE` |

On these two cases the runtime made a 1B model **worse**, not better: the bare
model answered the unknown question correctly and quickly (199 tokens, 6 s),
while every runtime condition failed it. The runtime conditions also used far
more tokens (843–5 024 vs 64–199) and time (28–198 s vs 3–6 s). No augmentation
gain is claimed; the observed effect is negative on this sample.

This is a diagnostic, not a cohort. Two cases cannot support a model-level
conclusion, and `arithmetic-0000` shows both a semantic success hidden by strict
formatting and a genuine wrong answer, so the sample already contains mixed
failure modes.

## Status

Condition wiring and analysis are implemented and compile. The diagnostic above
is the only measured sample. The host was running a live runtime plus
llama-server on 4 cores (load average 8–14); each native report seed alone took
260–449 s. The runner is resumable:

```bash
python benchmarks/augmentation.py run \
  --model llama3.2:1b --out /tmp/opencode/aug-diagnostic --seed 20261211 \
  --per-family 2 --batch 2 --timeout 600
python benchmarks/augmentation.py analyze --out /tmp/opencode/aug-diagnostic
```

Two cases per family gives 12 diagnostic cases per model, the mission's starting
cohort; the same command with `--per-family 70` targets the full 420 paired
cases. No missing model is claimed as measured. Compact arms use an explicit
16 KiB first-request guard; without it they block on the default `tokens × 4`
guard, which this diagnostic reproduced before the fix.

## What remains unproven

* The P2 targets (≥10 pp absolute improvement per model, ≥50% lower input
  tokens, ≤2× bare latency) are **not** established for this branch. The first
  measured sample moves in the opposite direction.
* Token accounting depends on the provider returning `usage`; when it does not,
  the summary reports `null` instead of estimating tokens from bytes.
