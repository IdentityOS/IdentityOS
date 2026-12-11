"""Measure retrieval separately from network/model latency."""
import json
import platform
from statistics import median, quantiles
from time import perf_counter_ns

from core.cognitive_engine import ComposedContext, ContextComposer
from core.memory import MemoryFragment, MemoryStore


def run(total):
    store = MemoryStore()
    for index in range(total):
        store.add(MemoryFragment(identity_id="target" if index % 2 else "foreign",
                                 user_id="operator" if index % 10 == 1 else "bystander",
                                 session_id="older", content=f"Weather station observation {index} measured wind."))
    store.add(MemoryFragment(id="target-episode", identity_id="target", user_id="operator",
                             session_id="older", content="Finish the quarterly report with the approved figures."))
    store.add(MemoryFragment(identity_id="target", user_id="bystander", session_id="older",
                             content="Finish the quarterly report using FOREIGN_SCOPE_CANARY."))
    composer = ContextComposer()
    result = []
    for query in ("Finish the report.", "Finalize the summary.", "What is the weather?", "Discuss chess openings."):
        samples = []
        for _ in range(75):
            context = ComposedContext()
            start = perf_counter_ns()
            text = composer._render_memory(store, "target", query, 3, "new", "operator", context)
            samples.append((perf_counter_ns() - start) / 1000)
        ids = context.source_ids.get("memory", [])
        result.append(dict(query=query, chars=len(text), selected=len(ids), expected_hit="target-episode" in ids,
                           scope_leak="FOREIGN_SCOPE_CANARY" in text, p50_us=round(median(samples), 2),
                           p95_us=round(quantiles(samples, n=20)[18], 2)))
    return dict(total=total + 2, queries=result)


if __name__ == "__main__":
    print(json.dumps(dict(python=platform.python_version(), fixtures=[run(n) for n in (1000, 10000)]), indent=2))
