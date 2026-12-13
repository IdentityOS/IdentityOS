# Mission 03 evidence package

Reliability work for branch `fix/reliability-usecase-gates-20261210` (PR #126):
indexed retrieval inside the real cognitive path, HTTP principal authorization,
adaptive augmentation, honest compact-context accounting, weak-model protocol
repair, and the benchmark/counterfactual work that could and could not run.

| Document | Contents |
|----------|----------|
| `EXECUTIVE_REPORT.md` | Objectives, measured results, classification, 11 answers |
| `DEFECT_REGISTER.md` | Audit findings, repairs, regression tests, open limitations |
| `AUTHORIZATION_COVERAGE.md` | Every HTTP endpoint, scope, principal, test |
| `ARCHITECTURE_DECISIONS.md` | Scoped index, adaptive levels, token accounting, verification |
| `RETRIEVAL.md` | Composition path and 1k/10k/100k measurements |
| `ADAPTIVE.md` | Router design, accuracy, escalation cost, caveat |
| `TOKENS.md` | Category breakdown and compact/standard comparison |
| `WEAK_MODEL_PROTOCOL.md` | DONE/UNKNOWN root cause, bounded recovery, tests |
| `SECURITY_AUDIT.md` | Mission 02 claim audit (P0.3) |
| `BENCHMARKS.md` | Paired cohort + counterfactual status and runner validation |
| `REPRODUCTION.md` | Exact commands |
| `BLOCKERS.md` | What could not run and why |
| `raw/` | Machine-written probe output |

Every number below came from an executed command on this host. Per-model
benchmark numbers are **not** claimed because no model could be loaded safely.
