# Mission 03 — architecture decisions

## ADR-1: scope-first retrieval index inside `MemoryStore`

**Decision.** Maintain inverted postings and bounded recent heaps per
`(identity_id, user_id)` and per `session_id`, updated on every add/update/
remove, rebuilt on index invalidation and persistent start. Candidate
generation reads only the caller's visible buckets.

**Why.** Global postings let foreign records consume the bounded candidate cap.
Materializing `by_user`/`by_identity` made context composition O(scope). A
scope-first index makes both cost and disclosure proportional to visible data.

**Bounds.** `_CANDIDATE_CAP = 2000`; tokens present in more than 20 % of the
visible scope are fallback-only; postings are consumed with `islice`, never
sorted as a whole. Recent heaps keep 128 records per scope and 64 per session.

**Trade-off.** More index memory (≈2.6× the records' term postings in the 100k
probe) and an explicit rebuild when the process restarts. `PersistentMemoryStore`
adds SQL indexes for `(identity_id, user_id, created_at)` and
`(session_id, created_at)`.

## ADR-2: direct / grounded / agentic augmentation

**Decision.** A deterministic router selects one level per turn. `direct`
retains mandatory directives, canonical facts and goals but skips retrieval and
the tool catalog. `grounded` adds memory/facts/evidence. `agentic` adds tools.

**Why.** Paying retrieval and tool-schema cost on every turn is wasteful, while
answering a side-effecting request from prose is unsafe. The router uses
explicit contracts, side-effect verbs with artifact nouns, exactness and
current-evidence cues, personal/history references, open commitments and
continuation.

**Safety.** Ambiguity escalates; a side effect without tools becomes grounded,
never a simulated success; once a session has tool messages, tools remain
offered so providers do not reject the follow-up turn.

**Trade-off.** Lexical routing can miss paraphrases. The measured cost of
over-escalation is small (grounded +135 estimated tokens; agentic +424 vs
direct in the probe), so conservative escalation is preferred.

## ADR-3: token accounting is separate from byte guarding

**Decision.** Keep the UTF-8 envelope guard for the pre-adapter budget, and add
`core.token_budget.measure_context` for provider-facing accounting. Use a real
tokenizer when importable; otherwise report a labelled conservative estimate.
Record category breakdown, repeats, reserved generation/tool-result space,
total interaction tokens and multi-round worst case.

**Why.** Mission 02 compared a byte guard with provider prompt tokens and
concluded compact was larger. That compared different quantities. The adapter
also replaces native schemas with the text protocol; both must not be counted.

**Trade-off.** Without a tokenizer, counts are estimates; the label makes that
explicit rather than pretending to a receipt.

## ADR-4: completion is evidence plus an independent condition

**Decision.** `completion_verification` reports `verified` only when an
independent acceptance condition passes. A successful receipt without a
condition yields `unverified` with `executed_but_unverified`, and that object is
stored in `completion_result` so principal work reporting inherits it.

**Why.** A capability receipt proves a call happened, not that it produced the
requested effect. The primitive existed but was unused; wiring it closes the
gap between Mission 02's claim and runtime behaviour.

## ADR-5: completion markers are control, not content

**Decision.** `DONE` triggers at most one bounded request for the real answer.
If it repeats, the adapter returns observed runtime evidence or a truthful
"no evidence" response. It never returns the marker as the answer. Tool output
is labelled untrusted data.

**Why.** The old protocol put "reply DONE" in the system context of every turn,
including turns whose task demanded a specific value (`UNKNOWN`, an integer).
The model obeyed the protocol. The repair states the precedence explicitly and
recovers deterministically instead of guessing.
