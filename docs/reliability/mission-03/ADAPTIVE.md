# Mission 03 — adaptive augmentation

## Levels

| Level | Context | Tools | Typical use |
|-------|---------|-------|-------------|
| `direct` | Mandatory directives + canonical identity facts + goals; current-session working memory only | No | Stable knowledge, explanation, creative prose |
| `grounded` | Direct context + scoped memory retrieval + user profile + available evidence | No | Personal recall, corrections, prior decisions, current facts |
| `agentic` | Grounded context + offered tool catalog + multi-step execution | Yes | File/network/command side effects, exact computation, explicit tool contracts |

Direct mode is **not** "no context". Safety directives, identity facts and open
commitments are always retained, so a direct route cannot silently drop a
preference, commitment, correction rule or safety instruction.

## Router signals

Deterministic, no model call, no benchmark identifiers:

1. Explicit contract (`use the tool`, `invoke the capability`) → agentic when
   tools exist, otherwise grounded.
2. Side-effect verb + artifact noun (file, path, URL, command, message, PDF…) or
   a filename extension → agentic; without tools → grounded.
3. Exactness cue (`calculate`, `percentage`, `sum`…) + a computation-shaped tool
   name → agentic.
4. Current/external cue + a matching tool name → agentic.
5. Personal/history reference, session continuation, open commitments or
   current-evidence need → grounded.
6. Personal-state subject (`favorite`, `preference`, `project`, `reference`…)
   when memory/facts exist → grounded.
7. Otherwise → direct.

Ambiguity always escalates. A session that has already offered tools keeps them
offered (`session_tool_continuity`) so providers do not reject tool-role
messages in the follow-up turn.

## Measured routing accuracy

`docs/reliability/adaptive_routing.py`, 26 general scenarios, labels expressing
the minimum augmentation:

| Expected | Chosen direct | Chosen grounded | Chosen agentic |
|----------|---------------|-----------------|----------------|
| direct (6) | 6 | 0 | 0 |
| grounded (9) | 0 | 9 | 0 |
| agentic (11) | 0 | 0 | 11 |

Accuracy 26/26; under-escalations 0; over-escalations 0.

## Misrouting consequences (estimated input tokens)

| Level | Input tokens | Difference from direct |
|-------|--------------|------------------------|
| direct | 642 | — |
| grounded | 777 | +135 |
| agentic | 1 066 | +424 |

An under-escalation trades correctness for tokens; an over-escalation pays
tokens but keeps correctness. The router therefore prefers escalation. The
probe measured zero misroutes on its set, so the actual cost of a wrong route is
bounded by these differences, not measured on a live model.

## Caveat

The scenario set was authored with the router; labels are minimums. This is
routing evidence, not an independent held-out accuracy estimate and not a
task-success result. A separate 12-case paired cohort would be needed to test
consequences, and it is resource-blocked (`BENCHMARKS.md`).

## Tests

`tests/test_augmentation_routing.py` (11): direct/grounded/agentic decisions,
side-effect without tools, creative prose not treated as a file write, explicit
contract, session continuity, and runtime wiring that proves direct keeps the
safety directives while excluding private history, grounded retrieves the
reference number without tools, and agentic offers the file tool.
