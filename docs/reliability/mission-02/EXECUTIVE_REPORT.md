# Mission 02 executive report

Branch: `fix/reliability-usecase-gates-20261210` (PR #126). Evidence commit
recorded in `raw/` and in the PR description. Every claim below is backed by an
executed command; classifications use only runtime-observed results.

## What improved

1. **Weak-model execution.** An opt-in compact text action protocol now accepts
   the shapes small models actually emit, while keeping the same contract
   validation and the same authoritative capability registry. `gemma3:4b`
   completed the held-out report task **6/6** with no destructive effect, where
   the Mission 01 baseline (`llama3.2:1b`, native tools) completed **0/12** and
   one seed destroyed the draft. Test: `tests/test_action_protocol.py`
   (10 tests).
2. **Retrieval cost.** `MemoryStore` now maintains an inverted lexical index and
   bounds candidate generation from the rarest query terms. At 100k records the
   query p50 fell from 1609 ms to 0.12 ms with recall@5 1.00, precision@5 1.00
   and zero foreign-scope records. Restart recall after SQLite persistence works.
   Tests: `tests/test_memory_index.py`, `tests/test_reliability_recall.py`.
3. **Truthful completion.** `core/verification.py` distinguishes "a call
   happened" from "the requested effect exists" and returns
   `executed_but_unverified` when no independent condition is supplied. Tests:
   `tests/test_verification.py`.
4. **Principal isolation.** The HTTP API no longer trusts a caller-supplied
   `user_id`: a persisted credential→user/identity binding refuses spoofing with
   a generic 403, and revocation survives restart without resurrecting grants.
   Tests: `tests/test_principal_binding.py`.
5. **Evidence ownership.** Portable export audits `source_ids`; it refuses an
   archive with references outside the exported scope unless quarantine is
   explicit, and never follows a foreign reference. Tests:
   `tests/test_evidence_portability.py`.
6. **Continuity counterfactual.** Two runs from a copied store, differing only
   in one authorized history row, produce request contexts that are byte-
   identical after normalising that row (and generated lifecycle event UUIDs),
   and the output follows each row. Test:
   `tests/test_ouroboros_counterfactual.py`.
7. **Principal durable work is on the branch.** The deployed implementation and
   its 19-case acceptance matrix are integrated; the full suite grew from 1906
   to **1932 passed, 43 skipped, 0 failed**.

## What worsened or remains weak

* Compact context at the default 600-token setting cannot fit its own directives
  plus tool schemas: every run blocked on a byte guard. With an explicit 8 KiB
  guard it reached 4/6, but the two misses were adapter timeouts, not wrong
  actions, and compact used **more** tokens than legacy on this short-history
  task (3 494 vs 2 786 prompt tokens; 3 762 vs 2 534 context chars).
* Absolute latency is poor on the measurement host (286–305 s per report seed);
  a live runtime and llama-server held ~3 cores with load average 11–14. Paired
  comparisons remain valid, absolute numbers do not transfer.
* Common-only queries can miss a relevant record because non-discriminating
  tokens never force corpus expansion.
* Token budgeting is still serialized-byte accounting, not model tokenizer
  accounting.
* On the two measured augmentation cases (`llama3.2:1b`), every IdentityOS
  condition made the model **worse** than bare: the bare model answered an
  unknown question correctly in 199 tokens and 6 s, while the runtime arms used
  843–5 024 tokens and failed. This is a two-case diagnostic, not a cohort, but
  it is a measured regression, not an untested hypothesis.

## Objectives: honest classification

| Objective | Status | Evidence |
|-----------|--------|----------|
| P0 native report harness, identical model/tasks across modes | **VERIFIED COMPLETE** | one model and six identical seeds across standard (blocked by provider), compact default guard (blocked), legacy action protocol 6/6, compact action protocol 4/6 (2 timeouts) |
| P0 general weak-model execution interface | PARTIALLY COMPLETE | action protocol, typed validation, deterministic parameter resolution, envelope recovery, bounded correction; no grammar-constrained decoding |
| P0 acceptance gate ≥5/6 correct held-out reports | **VERIFIED COMPLETE** | 6/6 PASS, draft unchanged in all six, `NATIVE_GATE.md` |
| P1 context compiler with indexed retrieval and budgeting | PARTIALLY COMPLETE | index, synonyms, bounded candidates, progressive linked evidence; byte budgeting not model-specific |
| P1 Ouroboros counterfactual | **VERIFIED COMPLETE** (mechanism) | `tests/test_ouroboros_counterfactual.py` |
| P1 retrieval scale 1k/10k/100k/1M | PARTIALLY COMPLETE | 1k–100k measured; 1M not feasible on 7 GB host under load |
| P1 independent verification primitives | **VERIFIED COMPLETE** | `tests/test_verification.py` |
| P1 principal durable work integration | **VERIFIED COMPLETE** | cherry-picked implementation plus 19-case acceptance matrix in the full suite |
| P1 authenticated principal→user/identity binding | **VERIFIED COMPLETE** | spoofing, revocation-after-restart, grant non-resurrection tests |
| P1 evidence-graph ownership and export | **VERIFIED COMPLETE** | resolved/refused/quarantined/tamper/restart cases |
| P2 five-condition paired augmentation runner | PARTIALLY COMPLETE | runner and analysis implemented; two paired cases measured, both negative for IdentityOS |
| P2 preregistered resumable paired runner | PARTIALLY COMPLETE | seeds, random paired order, isolation, atomic resumable pairs implemented |
| P2 performance targets (≥10 pp, ≥50% tokens, ≤2× latency) | **NOT ESTABLISHED** | no completed cohort; no model claim substituted |
| P2 overhead reduction measurement | NOT MEASURED | host contention prevented a clean latency study |
| Durable use-case regression program | PARTIALLY COMPLETE | restart recall, corrupted imports, auth changes, conflicting memories covered by new and existing suites; resource exhaustion and provider outage program not expanded this mission |

## Answers to the required questions

1. **What improved?** Weak-model report completion (0/12 → 6/6 on the measured
   model/task), retrieval hot-path cost (~4 orders of magnitude at 100k), and
   four correctness boundaries: verified completion, principal binding, evidence
   ownership, restart recall.
2. **What worsened?** Nothing regressed in the suite (0 failed). Compact at the
   default guard is still unusable for tool tasks; compact increased token cost
   on the measured task; latency under host load is poor and two compact seeds
   were lost to adapter timeouts.
3. **Defects found?** Twelve reproduced defects (D1–D12) and five open
   limitations (O1–O5) in `DEFECT_REGISTER.md`.
4. **Repairs verified?** All twelve have a regression test that failed before the
   repair and passes now; the full suite is 1932 passed / 0 failed.
5. **Capability gain per model?** Measured for `gemma3:4b` only: 0/6 standard
   native (provider refuses tools) and 6/6 with the action protocol.
   `llama3.2:1b`, `phi4-mini` and `qwen3:4b` were probed for protocol parsing but
   not gated across all six seeds; no gain is claimed for them. In the two-case
   augmentation diagnostic, `llama3.2:1b` did better bare than in any IdentityOS
   condition.
6. **Context, latency, memory deltas?** Retrieval p50 1609 → 0.12 ms and p95
   2901 → 1.11 ms at 100k records; RSS 154 MB at 100k. Legacy action protocol:
   median 2 786 prompt tokens, 2 534 context characters. Compact action
   protocol: 3 494–3 497 prompt tokens, 3 762 context characters — larger, not
   smaller. Latency 260–449 s/seed under load 8–14; not a clean comparison.
7. **Weak-model reliability?** The protocol survives the observed malformed
   envelopes (tool object, relaxed object, bare single string, extra prose),
   rejects ambiguous or foreign actions, and never merged competing argument
   sources. Held-out reports: 6/6 legacy, 4/6 compact (both compact misses were
   adapter timeouts; 4/4 on completed generations).
8. **Scientific unknowns?** Whether 6/6 generalises to other task families and
   models; the real token cost under each model's tokenizer; whether compact
   would show a token advantage with a long working history (it did not with a
   short one); whether 1M-record retrieval meets the same latencies on adequate
   hardware.
9. **Final SHA / PR status?** See `raw/PUSH.txt` and the PR description; CI green
   on the pushed commit; branch open, mergeable, not merged.
10. **What runs without OpenCode tokens?** Every test command in `COMMANDS.md`,
    the retrieval probe, the native gate harness and the augmentation runner.
    All are deterministic scripts with pinned model tags.
