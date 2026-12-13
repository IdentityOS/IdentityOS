# Mission 03 — executive report

## Objective

Connect indexed retrieval to the real cognitive pipeline, close HTTP
authorization gaps, route augmentation adaptively, make compact context
genuinely compact, harden the weak-model protocol, and produce paired-benchmark
and continuity evidence — without converting claims into runtime facts.

## What was implemented and verified

| Area | Change | Evidence |
|------|--------|----------|
| Retrieval | `ContextComposer._render_memory` uses a per-scope inverted index, bounded recent heaps, session-scoped recent views and direct scoped link lookups. No full `by_user`/`by_identity` materialization. | `tests/test_memory_scoped_retrieval.py` (7), 1k/10k/100k probe |
| Authorization | Principal authentication independent of caller ids; every HTTP endpoint scoped; omissions bound to the principal; capability grants filter catalog and execution; revocation survives restart; fail closed. | `tests/test_http_authorization.py` (9), `cb78cc2` |
| Adaptive augmentation | Deterministic `direct`/`grounded`/`agentic` router; direct keeps directives, facts and goals; ambiguity escalates; side effects never simulated. | `tests/test_augmentation_routing.py` (11), 26/26 labelled general scenarios |
| Compact context | Category token accounting with labelled fallback, reserved generation/tool-result space, multi-round worst case, native schemas replaced (not duplicated) by the text protocol, duplicate capability prompts removed. | `tests/test_token_budget.py` (5), `raw/token_breakdown_20261212.json` |
| Weak-model protocol | `DONE` is control, never an answer; one bounded recovery request; explicit runtime evidence on repeat; tool results labelled untrusted; short names, minimal schemas, progressive descriptions. | `tests/test_action_protocol.py` (16) |
| Verification | Executive completion now carries `verified` / `unverified`; `executed_but_unverified` reaches `completion_result` and principal work reporting. | `tests/test_verification.py` (8) |

Full suite: **1953 passed, 43 skipped, 0 failed** (`--ignore=tests/test_phone.py`;
the skip count matches Mission 02's baseline).

## Measured results

### Retrieval and composition (synthetic, in-process)

| Records | Index build | Compose p50 / p95 (standard) | Compose p50 / p95 (compact) | Peak RSS |
|---------|-------------|------------------------------|-----------------------------|----------|
| 1 000 | 0.017 s | 0.362 / 0.670 ms | 0.355 / 0.634 ms | 24 MB |
| 10 000 | 0.247 s | 0.468 / 0.853 ms | 0.382 / 0.684 ms | 42 MB |
| 100 000 | 3.166 s | 0.504 / 0.707 ms | 0.358 / 0.515 ms | 258 MB |

All five retrieval checks pass at every size: common terms, ambiguity,
synonyms, correction chain (old and new record), and cross-user adversarial
records (own target present, foreign phrase absent). One million records was
not attempted: the host had under 1 GB available (see `BLOCKERS.md`).

### Compact versus standard (estimated tokens)

| Case | Standard | Compact | Reduction |
|------|----------|---------|-----------|
| Short history | 3 628 | 1 444 | 60 % |
| Long history (40 messages) | 4 431 | 2 247 | 49 % |
| Large identity (300 facts) | 9 574 | 6 420 | 33 % |
| Large catalog (64 tools) | 9 138 | 6 199 | 32 % |
| Large catalog + action protocol | 5 413 | 2 474 | 54 % |
| Multi-step | 4 614 | 2 323 | 50 % |

No tokenizer was importable, so every count is a conservative estimate
(ASCII/4 + non-ASCII), labelled `conservative_fallback_estimate`. Bytes are
never treated as tokens. Mission 02 observed compact being 25 % **larger** on a
short history; that is no longer true after removing duplicated capability
prompts and reusing the scoped memory path.

### Adaptive routing (synthetic, labelled)

26 general scenarios, 100 % agreement with the minimum augmentation label:
direct 6, grounded 9, agentic 11, 0 under-escalations, 0 over-escalations.
Estimated input tokens: direct 642, grounded 777, agentic 1 066.

Caveat: the scenarios were authored alongside the router and labels express a
minimum, not a model outcome. This measures routing, not task success.

## Classification

- **Verified complete:** P0.1, P0.2, P1.4, P1.5, and the deterministic parts of
  P0.3/P1.6.
- **Partially complete:** P0.3 (audit performed; evidence-portability limits
  remain), P1.6 (protocol repaired and unit-verified; six-seed real-model rerun
  and the Llama DONE observation could not be reproduced live).
- **Not executed:** P2.7–P2.9 paired cohort and P3.10 real-model Ouroboros.
  The host had 0.6–1.0 GB available and a full 8 GB swap while a live runtime
  and user session were active. Loading even the 1.3 GB 1B model would have
  risked OOM-killing a production process, which the mission forbids.

## Answers to the 11 required questions

1. **What improved?** Retrieval now stays indexed and scoped inside the real
   composition path; HTTP endpoints enforce a principal scope; compact context
   is materially smaller and honestly counted; weak models get a bounded
   recovery instead of `DONE`; Executive completion reports unverified
   execution.

2. **What worsened?** Nothing in the suite (0 failed). Standard composition no
   longer injects unrelated recent history, so a Mission 02 test expectation
   was corrected. Adaptive mode adds one deterministic routing step per turn
   and retains tools once a session has offered them (protocol continuity).

3. **Which defects were found?** `executed_but_unverified` was never propagated
   into task reporting; the standard memory path fully materialized history;
   foreign records could crowd bounded retrieval candidates; the action
   protocol invited `DONE` as an answer; compact duplicated capability prompts;
   compact and standard were compared without category accounting. Details in
   `DEFECT_REGISTER.md`.

4. **Are repairs verified?** Yes for every code defect: a regression test fails
   before the change and passes after, and the full suite is green. The six-seed
   real-model rerun is not verified because it did not run.

5. **Authorization coverage?** Every listed endpoint rejects a foreign identity
   and path/query spoofing, binds omitted users to the principal, scopes
   sessions, filters identity listings, enforces capability grants before both
   catalog offering and execution, and fails closed after revocation and
   restart. Local single-user mode remains explicit and compatible.

6. **Retrieval at scale?** 100k records compose in ≈0.5 ms p50 / 0.7 ms p95 with
   all correctness checks passing at 258 MB RSS. That is the full composition
   path, not the earlier isolated index probe.

7. **Is compact genuinely compact?** Yes against the measured cases: 32–60 %
   fewer estimated input tokens than standard. The advantage is smaller for
   fact-heavy identities because canonical facts are intentionally retained.

8. **Adaptive augmentation?** The router separates direct, grounded and agentic
   work deterministically, never drops safety directives or commitments in
   direct mode, and never lets a side-effecting request be answered without
   tools. Routing accuracy is 26/26 on the authored general set; independent
   held-out routing accuracy is unknown.

9. **Weak-model protocol?** Parsing remains strict; invalid or foreign actions
   never execute; `DONE` no longer replaces the answer; one bounded correction
   asks for the requested value; a second marker returns explicit runtime
   evidence. Why Llama 3.2 1B chose `DONE` is explained by the old protocol text
   (see `WEAK_MODEL_PROTOCOL.md`), but the live behaviour was not re-measured.

10. **Paired benchmark and continuity?** Not run. The runner supports five
    conditions (bare, harness, standard, compact, adaptive), atomic per-pair
    persistence, resume, manifest/digest pinning and incomplete-cohort
    accounting; those mechanics are tested with fixtures. No per-model
    improvement is claimed. The Ouroboros counterfactual remains paused.

11. **What remains blocked?** Real-model six-seed reports, the paired 12-case
    cohort, 1M-record retrieval, and the real-model counterfactual — all
    resource-blocked. See `BLOCKERS.md` for the exact evidence.
