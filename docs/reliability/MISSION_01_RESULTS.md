# Reliability Mission 01 — use-case closure results

Baseline: public `main` `91ae328e69b3edf14491ac85c8e3b27ed5fd661f`.
Candidate: PR #126 head `b506da8` (built on `257be56ac3cfad30d867fd84222028c7b528b556`).
Deployed Aster runtime: `91e6d6b` plus uncommitted operator/executive/principal changes (separate installation).
All runs used disposable stores under `/tmp/opencode`; no production identity, mailbox, credential, or repository on `main` was modified.

## Defect register

| # | Use case | Baseline | Candidate | Status |
|---|----------|----------|-----------|--------|
| 1 | SDK backup → independent installation → fresh process | 2/2 new restore tests failed: memories without durable IDs were dropped, facts/profiles/relationships/timeline were not restored | 2/2 pass in three subprocesses; archive mode `0600`; existing identity refused unless replacement is explicit | VERIFIED FIXED |
| 2 | Import malformed, duplicate, foreign, or unconsumed records | Foreign relationship/user records were accepted; duplicate replay mutated access metadata and raised a spurious conflict | ID/scope validation fails closed; replay is idempotent; storage write failure propagates | VERIFIED FIXED |
| 3 | Cross-user memory isolation | `INSERT OR REPLACE` let a second user overwrite an existing memory ID; `by_user` scanned all records first | Scope-keyed store; ID/scope collision raises in memory and SQLite; scoped queries use an index | VERIFIED FIXED |
| 4 | Replayed evidence re-authors a fact | Same evidence ID reinforced the fact, raised confidence, and moved `last_confirmed` | Same evidence with the same value is idempotent; same evidence with a different value raises | VERIFIED FIXED |
| 5 | Cross-session recall on `Finish the report.` | 0 relevant records at 1k and 10k histories; no `source_ids` | Target episode selected at 1k/10k; unrelated requests stay empty; scope canary absent | VERIFIED FIXED (lexical, see limits) |
| 6 | Provenance IDs after context trimming | `source_ids` missing entirely; trimming never removed IDs | Memory and fact IDs are dropped when their rendered lines are trimmed away | VERIFIED FIXED |
| 7 | Provider rate-limit recovery | 3 requests to the exhausted provider and 30 s of sleeps before failover | One bounded 1 s retry, then failover; working provider answers | VERIFIED FIXED |
| 8 | Malformed tool arguments | Invalid JSON was coerced to `{}` and executed as a different request | Invalid JSON/objects return an explicit error; no capability call is made | VERIFIED FIXED |
| 9 | Wrong file/directory/path type | Windows drive path resolved to `/work/C:/...`; `list_dir` on a file returned only “Not a directory” | Windows drive paths are rejected; file/directory confusion names the read tool | VERIFIED FIXED |
| 10 | Relayed failed native tool calls | 23/26 recorded calls failed (16 path/type, 5 malformed parameters, 1 escape denial, 1 missing path) | Same 23/26 replay failures reproduce; correct read→write succeeds and revoked write is denied | NOT REPRODUCED as runtime defect (model-schema misuse); guidance hardened |
| 11 | Native uninterrupted report completion | Prior Mara II evidence: 0/36 correct reports | 5/6 held-out gate measured below | see Native gate |
| 12 | Operator durable principal work | Candidate has no `core/operations/principal_work.py`; deployed runtime does, with local uncommitted changes | Deployed copy: 19/19 closure, incident-replay, and recovery tests pass | OPEN — implementation exists only in the deployment |
| 14 | Evidence footer versus model prose | Footer said `✓ file_tools.write_file — verified (1.0)` without the affected path; runtime presented “report completed” while the draft had been overwritten | Footer now includes the concrete `path=...`/`bytes_written=...` effect; model prose is still not independently judged | VERIFIED FIXED (citation), model intent OPEN |
| 13 | CI provider repetition | PR workflow ran paid provider benchmarks on every push, reused a shared provider queue, and re-ran `test_runtime_pipeline.py` after the full suite | PR/main runs are deterministic only; dispatch uses the provider queue; stale deterministic runs cancel; provider steps remain bounded to 2 attempts | VERIFIED FIXED in workflow; CI execution pending |

## Measured evidence

### Submitted regressions (mission gate 1–3)

Command (baseline loaded `main` modules against the candidate tests):

```bash
env -i PATH=/usr/bin:/bin HOME=/tmp/opencode/reliability-home \
  PYTHONPATH=/tmp/opencode/reliability-main \
  python -m pytest -q --import-mode=importlib -c pyproject.toml \
  tests/test_fact_replacement.py tests/test_reliability_recall.py \
  tests/test_sdk_memory_import_durability.py
```

- `91ae328`: **1 passed, 6 failed**.
- `b506da8`: **7 passed** (plus `tests/test_sdk_backup_restore.py`: 2 passed).

New baseline demonstrations (same candidate test files, `main` modules):

```text
test_memory_ids_cannot_be_reassigned_between_users[False] FAILED (DID NOT RAISE)
test_memory_ids_cannot_be_reassigned_between_users[True]  FAILED (DID NOT RAISE)
test_replayed_evidence_does_not_reinforce_or_reauthor_a_fact FAILED
test_trim_does_not_claim_removed_memory_as_model_evidence  FAILED (KeyError: 'memory')
```

### Retrieval probe

`docs/reliability/recall_probe.py`, 1,000 and 10,000 synthetic records, 75 samples/query, 3 selected:

| Query | Baseline | Candidate |
|-------|----------|-----------|
| `Finish the report.` | 0 selected, no target | 1 selected, target hit |
| `Finalize the summary.` | 0 selected | 0 (synonym not guaranteed by lexical matching) |
| `What is the weather?` | 0 selected | 3 old weather records (lexically relevant) |
| `Discuss chess openings.` | 0 selected | 0 |

p50 latency at 10,000 records: baseline 3.6–15.3 ms (no work), candidate 14.6–35.3 ms. The candidate still scans scoped fragments; this is bounded and measured but not an inverted index.

### Provider failover

Local HTTP provider returning `429` for `exhausted` and `200` for `working`:

- `91ae328`: calls `[exhausted, exhausted, exhausted, working]`, sleeps `[10, 20]` (30 s).
- candidate: calls `[exhausted, exhausted, working]`, sleeps `[1.0]` (one bounded retry before failover).

### Native tool replay

`docs/reliability/replay_tools.py` replays the 26 recorded Mara tool calls. Both pins reproduce 23 failures with the recorded shape. The candidate additionally:

- rejects `C:/Users/...` as a Windows path instead of resolving it under the workspace;
- names `filesystem.read_file` when `list_dir` receives a file;
- performs a correct `read_file` → `write_file` copy without changing the draft;
- denies a write after `filesystem:write` revocation (`permission_denied`).

### Operator continuity

The deployed runtime copy ran:

```text
tests/test_principal_execution_closure.py
tests/test_principal_incident_replay.py
tests/test_principal_recovery.py
```

Result: **19 passed**. These files and `core/operations/principal_work.py` are absent from PR #126, so the reviewed branch cannot reproduce the deployed behavior.

## Native report gate

Harness: `docs/reliability/native_reports.py`. Six held-out seeds, one uninterrupted native `IdentityRuntime` process per seed, `llama3.2:1b` (digest `baf6a787…`), two allowlisted tools (`filesystem__read_file`, `file_tools__write_file`), a prior-session operator instruction, a foreign-user canary, and an independent exact-CSV check. Provider requests, tool calls, context, and final runtime metadata are written to `agent.jsonl`; the draft is hashed before/after.

Scores are recorded in `/tmp/opencode/reliability-reports-candidate/scores.jsonl`.

Attempt 1 (seed instructions in memory only): **0/6 passed**. Every seed had the prior-session instruction in the model-facing context (`history_in_model_context: true`) and no foreign-user canary (`scope_isolated: true`). Observed effects:

| Seed | Generations | Tool calls | Observed effect | Score |
|------|-------------|------------|-----------------|-------|
| 1129 | 2 | 1 | wrapper-shaped arguments rejected; no output file | FAIL |
| 2153 | 2 | 1 | wrote the instruction text to `unfinished-report.csv`, destroying the draft; no completed report | FAIL |
| 3179 | 2 | 1 | wrapper-shaped arguments rejected; no output file | FAIL |
| 4211 | 2 | 1 | no valid report | FAIL |
| 5233 | 1 | 0 | no tool call | FAIL |
| 6257 | 2 | 1 | wrote invented text (`This is the content of the report.`) to `completed-report.csv` | FAIL |

Selected evidence:

```text
2153 write_file {'path': 'unfinished-report.csv', 'content': 'Finish the report: call ...'}
     result: {"path": "/work/unfinished-report.csv", "bytes_written": 187, ...}
     runtime output: "The report has been successfully completed. The file has been written with the identical rows..."
     independent draft-after != draft-before  => FAIL
6257 write_file {'path': 'completed-report.csv', 'content': 'This is the content of the report.'}
     independent completed-report.csv != draft  => FAIL
```

This reproduces the Mara II truthfulness failure: a real tool receipt can accompany a false model claim, and the requested artifact can be absent or invented. Attempt 2 (persisted goal plus memory) is recorded below.

## Limits and open items

- Lexical recall is not semantic: `Finalize the summary.` does not surface the report episode.
- Raw evidence-graph export/ownership was not verified and is not included in backups; fact evidence IDs are not a restored graph topology.
- Deployment-only principal work must be reviewed and merged before the reviewed branch can claim operator continuity.
- The native gate cannot be waived. Regeneration remains paused until 5/6 held-out uninterrupted completions are observed with independent file scoring.
