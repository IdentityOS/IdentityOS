# Mission 03 — audit of Mission 02 claims (P0.3)

The rule applied here: a sentence in a report is not evidence. Each claim was
traced to a caller, a persisted field, or a test.

| Claim | Audit result | Action |
|-------|--------------|--------|
| Action protocol ambiguity and duplicates are handled | **Held.** Parser accepts one line, one JSON object, one exact tool-object shape; duplicate keys and competing sources are rejected; relaxed scalar objects are strict and nested shapes refused. | Existing tests retained. |
| Text cannot bypass capability authorization | **Held.** Only a parsed action naming an offered tool is executed; the gateway validates arguments and permissions; plain prose is returned as prose. | Added `test_plain_text_cannot_execute_a_capability`. |
| Memory and tool output are untrusted | **Partially held.** Behaviour was correct (no execution path), but the prompt did not mark the data boundary. | Compact directives and the protocol turn now label it explicitly. |
| `executed_but_unverified` propagates into task reporting | **False.** The primitive existed but had no runtime caller; `completion_result` never contained it. | Wired `completion_verification` into `complete_task` and the terminal run path; tests assert the field. |
| Quarantine does not leak identifiers or payloads | **Held.** Evidence export preserves unresolved references verbatim, never follows them, refuses unresolved references unless `allow_quarantine=True`, and exposes only the quarantined status. Email quarantine creates no outbound message. | Existing `test_evidence_portability.py` and `test_operations_engine.py` coverage retained. |
| Reference audit ≠ full graph portability | **Held as a limitation.** The export is a reference audit; linked payloads outside the selected paths are not reconstructed. | Documented as O12, not claimed as portability. |
| Principal-work integration regressions | **Held.** 77 executive/principal tests pass after the verification change, including durable work, acceptance matrix and incident replay. | Full suite green. |

## Principal-work specifics

- The principal-work summary reads `task.completion_result`; adding
  `verification` therefore reaches reporting without a second code path.
- Acceptance conditions still gate completion: unmet criteria fail the task
  before any `verification` object is written.
- A completed task with evidence and no acceptance criterion now reports
  `status: unverified` plus `executed_but_unverified`, rather than looking
  finished merely because steps ran.

## Residual risk

- Verification conditions are only as strong as the declared acceptance
  criteria. A task with no criteria is explicitly unverified, but callers may
  still choose to treat an unverified completion as usable.
- Tool output is labelled untrusted and truncated, but a model can still be
  persuaded by content; the runtime does not parse instructions out of data.
