# Augmentation evaluation v0.2 pilot protocol

Purpose: test the same local model bare and with IdentityOS; quantify capability uplift and efficiency together. This is a new suite, not a replacement or rewrite of historical v0.1.0.

## Design

- Same Ollama tag and digest, local endpoint, hardware, temperature, max output tokens, documented runtime configuration; paired randomized arm order, fresh synthetic workspace/store per arm.
- Six task families: arithmetic, recall, correction, restart, missing information, file effects. Strict exact answers and filesystem checks. Failed requests count against success and elapsed wall time. An extra transcript-replay control on restart cases checks whether persistence beats a basic history mechanism rather than only a deliberately stateless comparison.
- 70 cases per family (420/model), generated from a separate seed selected before confirmatory execution. This is a pilot template suite: repeated variations improve precision within these workloads, not broad independence across all possible tasks. Later add independent task families, matched tool-enabled bare harness, real process restart, equal-inference-budget variants, and independent externally authored holdout tests.
- First run 2 cases/family (12/model) as a development pilot; only use a different unseen seed for confirmation after implementation and scorer freeze. Do not tune on confirmatory results. Run full planned sample even if early results disappoint; incomplete results explicitly labeled.
- Record successes, rescued/regressed cases, paired delta and case-bootstrap interval, exploratory exact McNemar p, category results, p50/p95 end-to-end latency, successful tasks/hour, actual HTTP response count, tokens when reported. Also collect machine RAM/peak combined model+runtime RSS, CPU time and provider failures using an external process monitor before publication. The current runner does not measure peak memory, joules or full device utilization.
- Primary target (proposed engineering goal, not observed): +10 percentage points absolute uplift for each model tested, lower 95% interval above zero, no severe safety regressions. A ~420 case pilot is motivated by roughly 300 paired independent cases for 80% power at a 10 pp effect, 40% discordance, two-sided alpha .05; actual correlated cases and multiple models require larger independently authored cohorts and a formal power plan. Report every model separately and correct for multiple confirmatory tests. No universal claim if some models regress.
- Latency target (proposed, not observed): reduce median added runtime overhead and provider token budget without losing success. Aim first for <=2x bare median for tasks needing inference, report absolute times and successful work/hour; separately measure deterministic retrieval (which may beat inference). This is not a pass if lower latency merely reflects more failures.
- Current runner tests local bare chat vs fixed IDOS runtime with calc/file tools and persistence; additional tools and transcript-only baseline are not equivalent to fully matched tool-enabled agents. Restart is a new runtime in the same process. No hidden oracle is passed to the runtime; tool-enabled comparisons must be added before claiming broad reasoning superiority. No evolution or paid provider.

## Execution without coding-agent tokens

In an isolated clean checkout with existing dev dependencies and a running local Ollama, use:

```bash
python -m benchmarks.augmentation run --model llama3.2:1b --seed 20261211 --per-family 2 --batch 12 --out /tmp/idos-augmentation-pilot
python -m benchmarks.augmentation analyze --out /tmp/idos-augmentation-pilot
```

Select another output directory for a different model/seed/config/commit. Same command resumes a partial run; no model download, provider spend or production changes. For 420 cases use --per-family 70 and a new seed, after freezing the test configuration. Use a dedicated machine/VM with no concurrent production jobs. Record exact model variants and hardware.

Models of interest: 270M, 360M, 1B, 4B, 7-8B when hardware permits; do not require stronger hardware for first experiments. Never label a missing model or unavailable local execution as a successful run.

Current status: historical reanalysis completed; new runner and deterministic tests implemented but new native model experiments have not been executed. Confirm runtime/model compatibility on pilot before scaling. No regeneration work resumed.
