# Compact context: preserve evidence, spend fewer tokens

This candidate is a general-purpose opt-in context profile for constrained hardware. It does not specialize on Mara or alter the frozen historical benchmark. Legacy behavior is unchanged by default.

## Implemented first step

- Replace repetitive universal instructions with a compact policy representation, retaining the major grounding, identity, source, ambiguity, tool and failure-handling rules. Model adherence is not established by text equivalence.
- Render every active canonical fact once, retaining field, domain, full value, confidence and reinforcement count. Do not deduplicate memories by text; identical wording can represent distinct source events.
- Preserve selected memory records verbatim, with the existing user scope, goals, permissions and tool schemas. For session-aware queries, prioritize current working memory; if empty, retain one prior interaction for elliptical follow-ups. Other old interactions compete on historical relevance rather than unconditional recency. Follow up to four explicitly linked visible source records one hop from selected records. Do not deduplicate by text or disclose missing/private link targets. The link limit is explicit, and link presence alone does not imply truth or correction semantics. No lossy summaries, hidden expected outputs, provider calls for compression, or test-specific retrieval rules.
- Disable arbitrary character cutting for this profile. Before the main generation call, measure serialized system/user/tool/schema bytes; if the configured limit is exceeded, return unavailable rather than silently omit selected evidence. This protects the selected projection, not all possible historical evidence. It does not guarantee the initial provider request fits an actual token window, and does not cap adapter-generated follow-up turns.
- Record first-request measurement and dispatch status in generation provenance. Measure provider input tokens separately from adapter receipts.

Enable:
```python
rt = IdentityRuntime(adapter=adapter, compact_context=True,
                     max_context_tokens=1024, max_initial_context_bytes=4096)
```
The byte limit is an independent configurable engineering bound, not a token count. If omitted it defaults to four bytes per configured legacy token estimate. No new model calls are required for projection. Direct ContextComposer callers must enforce their own budget.

## Required next phases

1. Token-aware request packing using actual model tokenization or conservative provider metadata; reserve output, protocol, tool schemas and subsequent tool-result budgets. Record p50/p95 total input and output tokens, model calls, wall time, peak RAM and successful tasks/hour. Separate initial context from whole interaction costs.
2. Provenance-aware query-conditioned retrieval over indexed authorized records, including exact IDs, semantic candidates, temporal links, corrections, active task dependencies and references. Compare lexical and hybrid retrieval against independently annotated relevant evidence. Never silently discard a contradictory or superseding event. If relevance cannot be established, broaden search or explicitly defer. Keep source records immutable and fetch exact spans on demand.
3. Progressive disclosure of tool descriptions, long artifacts and historical state using stable references and permission checks. Do not expose source existence across user boundaries. Never trim mandatory policy to fit.
4. Benchmark using identical model digest, output budgets and matched controls: bare, legacy IDOS and compact IDOS. First use held-out synthetic histories with identical queries/identity/goal/drafts and only the historical approved choice varied. Also test scheduling, corrections, invoice processing, multi-turn reasoning, unknowns, permission negatives, interrupted workflows and large memory stores. No hardcoded answer extraction or answer-dependent retrieval. Independently score actual outcomes and exact evidence recall.
5. Measure context budgets at several sizes, including 4K where feasible. Aim for at least 50% lower median input tokens than legacy at noninferior verified task success (predefine 5 pp noninferiority margin, confidence intervals, no security regressions). Track absolute latency and resource costs; do not count failed/blocked cases as success or savings. A 4K configuration for Ouroboros is not established and its native constraints remain independent.
6. Gate promotion on multiple model families and independent held-out workloads, not the Mara task alone. No production or main merge pending review.

## Reproduce

```bash
python -m pytest tests/test_context_compact.py -q
python -m benchmarks.augmentation run --model llama3.2:1b --seed 20261211 --per-family 2 --batch 12 --context-profile compact --out /tmp/idos-compact-pilot
```

Run legacy in a separate output directory with the same seed and model. The current augmentation runner records per-turn context measurements for both; paired legacy/compact aggregation, provider-token accounting completeness, and independent native task success remain to be verified. Do not infer a native model improvement from deterministic unit tests.
