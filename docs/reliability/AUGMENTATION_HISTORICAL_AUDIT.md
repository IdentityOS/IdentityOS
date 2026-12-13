# Historical augmentation evidence (reanalysis)

These are historical development/demonstration runs, not independent confirmatory trials. Results were read from frozen task-level JSON at public main 91ae328 and the earlier 360M ratchet pin a052daf. The main Markdown report incorrectly attributed the 360M data to Qwen3 4B; both underlying model names and digests match SmolLM2 360M.

| Model/run | Bare | IDOS | Difference (pp) | Mean seconds bare / IDOS | Ratio | Evidence |
|---|---:|---:|---:|---:|---:|---|
| SmolLM2 360M earlier | 11/30 | 20/30 | +30 | 2.0249 / 37.6975 | 18.62x | raw paired by task; same reused bare |
| SmolLM2 360M later | 11/30 | 23/30 | +40 | 2.0249 / 38.0028 | 18.77x | raw paired by task; same reused bare |
| Gemma 3 270M | 3/5 | 4/5 | +20 | 4.1282 / 18.6784 | 4.52x | raw paired demo |
| Gemma 3 4B | 21/30 | 26/30 | +16.7 | 12.8897 / 290.9214 | 22.57x | Mode B summary |
| Phi-4 Mini | 21/30 | 25/30 | +13.3 | 10.8335 / 224.8122 | 20.75x | Mode B summary |
| Qwen3 4B | 22/30 | 18/30 | -13.3 | 405.0059 / 779.386 | 1.92x | Mode B summary |

The later 360M task pairs are 12 rescued, 0 lost, 11 both pass, 7 both fail. Earlier 360M: 10 rescued, 1 lost, 10 both pass, 9 both fail. 270M: 1 rescued, 0 lost, 3 both pass, 1 both fail. Exploratory two-sided exact McNemar p-values 0.00048828125, 0.01171875, and 1.0 respectively assume independent tasks; they are not confirmatory because tasks are small, familiar, correlated and the 360M baseline was reused during optimization. The Mode B treatment raw artifacts were not located in public main; do not infer paired discordance from aggregate counts.

Scoring limitations: numeric checks match any occurrence of the target number, date checks can pass on a year alone, file checks may accept substring rather than exact bytes, and abstention markers can pass boilerplate. Frozen v0.1.0 must remain unchanged. Some failed probes were timed as 0 seconds. The 360M comparator ran on separate dates. Historical ratios are descriptive, not matched-budget or controlled hardware comparisons. No universal claim.

Sources:
- [Bare 360M](https://github.com/IdentityOS/IdentityOS/blob/91ae328e69b3edf14491ac85c8e3b27ed5fd661f/benchmarks/baseline/results.json)
- [Later IDOS 360M](https://github.com/IdentityOS/IdentityOS/blob/91ae328e69b3edf14491ac85c8e3b27ed5fd661f/benchmarks/idos/results.json)
- [Earlier IDOS 360M](https://github.com/IdentityOS/IdentityOS/blob/a052daf1f7145e759bbb5f9ffa3a30a65e2f1536/benchmarks/idos/results.json)
- [270M](https://github.com/IdentityOS/IdentityOS/tree/91ae328e69b3edf14491ac85c8e3b27ed5fd661f/docs/demos/evidence/tiny-model-proof-20261102)
- [Mode B](https://github.com/IdentityOS/IdentityOS/blob/91ae328e69b3edf14491ac85c8e3b27ed5fd661f/research/mode-b/analysis/CROSS_MODEL_RESULTS.md)

Do not pool these runs as independent samples. New experiments must use preregistered held-out cases, paired model digest, and timing of complete tasks.
