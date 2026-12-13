# Mission 03 — retrieval inside the real composition path

## What the pipeline now does

`ContextComposer._render_memory()` no longer calls `by_user`, `by_identity` or
`all()`.

1. **Working memory.** `recent_session(...)` reads the current session's
   bounded interaction heap (4 records). If the session has no interaction, one
   scoped recent record is used for elliptical follow-ups.
2. **Current conversation.** Additional session records come from the same
   bounded heap.
3. **Historical retrieval.** `search_keywords(...)` expands the query, reads
   only the caller's per-scope postings from the rarest term first, caps
   candidates, and rejects foreign records before ranking. In session mode,
   historical eligibility scores the same expanded terms.
4. **Linked evidence.** Each rendered record is fetched with
   `peek_scoped(id, identity, user)`; related ids are fetched the same way.
   Missing or out-of-scope links are silently skipped (their existence is not
   disclosed).
5. **Source ids.** Fragment ids are recorded per category (`recent`, `memory`,
   `facts`) for provenance.

No step sorts an unbounded posting list or materializes unrelated history.
`PersistentMemoryStore` overrides the three new methods with SQL `LIMIT` and
uses the new indexes.

## Correctness checks in the probe

`docs/reliability/composition_scale.py` builds 1k/10k/100k synthetic records
with common terms, an ambiguous word (`bank`), a synonym target, a correction
chain, distractors and cross-user adversarial records, then asserts:

| Check | Result at 1k / 10k / 100k |
|-------|----------------------------|
| Common-term target present | pass / pass / pass |
| Ambiguous finance target present | pass / pass / pass |
| Synonym target present | pass / pass / pass |
| Correction: old and new both present | pass / pass / pass |
| Own secret present | pass / pass / pass |
| Foreign phrase absent | pass / pass / pass |

The compact and standard profiles both pass all five checks.

## Timings (this host, synthetic, in-process)

| Records | Index build | Standard compose p50 | Standard p95 | Compact compose p50 | Compact p95 | Peak RSS |
|---------|-------------|----------------------|--------------|---------------------|-------------|----------|
| 1 000 | 0.017 s | 0.362 ms | 0.670 ms | 0.355 ms | 0.634 ms | 24 MB |
| 10 000 | 0.247 s | 0.468 ms | 0.853 ms | 0.382 ms | 0.684 ms | 42 MB |
| 100 000 | 3.166 s | 0.504 ms | 0.707 ms | 0.358 ms | 0.515 ms | 258 MB |

Each timing is the full `compose()` call and the memory render alone, five
repeats per query across five queries. Numbers are wall-clock under a host load
of ≈9; they describe the deterministic path, not a model request.

## Regression tests

- `test_composition_does_not_materialize_the_scope` replaces `by_user`,
  `by_identity` and `all` with failure functions, then composes successfully.
- `test_foreign_records_cannot_crowd_authorized_candidates` inserts 2 600
  foreign records matching the query.
- `test_recent_and_session_views_are_scoped_and_bounded`.
- `test_linked_lookup_never_crosses_the_authorized_scope`.
- `test_session_and_link_survive_persistent_restart`.
- `test_update_remove_and_reimport_keep_the_scoped_index_consistent`.
- `test_session_history_retrieval_expands_synonyms`.

## Not measured

One million records. The host had 0.6–1.0 GB available and a full swap; the
probe guard (`--max-rss-mb`) exists so a future run can skip rather than
exhaust memory. Absolute latency under host contention is indicative only.
