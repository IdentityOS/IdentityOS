# Mission 03 — compact-context accounting

## Why the Mission 02 comparison was wrong

Mission 02 compared a **byte** guard (3 762 serialized characters) with a
**provider prompt-token** receipt (3 494) and concluded compact was larger than
legacy (2 786 tokens / 2 534 characters). Bytes are not tokens; the two
quantities answer different questions. It also counted native tool schemas even
when the text action protocol replaces them at the adapter.

## What is measured now

`core/token_budget.measure_context` returns:

- `breakdown_tokens`: directives, identity, facts, user profile, memories, tool
  inventory, skills, goals, relationships, history, synthesis, tool results,
  repeats (informational, already inside categories), user input, tools **or**
  action protocol, provider framing.
- `total_input_tokens`, `reserve_generation_tokens`,
  `reserve_tool_result_tokens`, `total_interaction_tokens`.
- `worst_case_tokens` across the configured tool rounds.
- `accounting`: `provider_tokenizer` when a real tokenizer is importable,
  otherwise `conservative_fallback_estimate` (ASCII/4 + one per non-ASCII
  character). Bytes are never treated as tokens.

The runtime measures the request the adapter will actually send: when the text
protocol is active, native schemas are excluded from the measurement.

## Results (estimated tokens, no tokenizer available)

| Case | Standard | Compact | Compact reduction |
|------|----------|---------|-------------------|
| Short history | 3 628 | 1 444 | 60 % |
| Long history (40 messages) | 4 431 | 2 247 | 49 % |
| Large identity (300 facts) | 9 574 | 6 420 | 33 % |
| Large catalog (64 tools) | 9 138 | 6 199 | 32 % |
| Large catalog + action protocol | 5 413 | 2 474 | 54 % |
| Multi-step | 4 614 | 2 323 | 50 % |

Total interaction tokens (input + 512 generation + 2 048 tool-result reserve):
standard short 6 188 vs compact 4 004; standard action-protocol catalog 7 973 vs
compact 5 034.

Worst case over four rounds is reported per case; e.g. compact short history
16 016 vs standard 24 752.

## Redundancy removed

- Compact mode previously emitted both `## Installed Capabilities` and the full
  `## Skills` prompt manifest. The inventory already names every provider, so
  the duplicate manifest is dropped in compact mode. Standard mode keeps it for
  backward compatibility.
- When the text action protocol is active, native JSON schemas are not sent.
- Repeats are detected and reported separately; in these cases they are zero.

## Why compact is not always smaller

Canonical identity facts, goals and directives are intentionally retained. A
300-fact identity therefore has a floor that no profile can drop. The observed
33 % advantage there is honest: correctness beats a smaller number.

## Tests

`tests/test_token_budget.py`: labelled fallback, category breakdown and
reserved space, protocol-replaces-schemas, repeat reporting without double
counting, compact drops duplicate prompts but keeps the inventory.

## Limitation

Without `tiktoken` or a local Hugging Face tokenizer, no provider receipt exists
for these models. The label is explicit. A future environment with a tokenizer
can rerun `docs/reliability/token_breakdown.py` and compare.
