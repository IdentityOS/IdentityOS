"""Scale probe for indexed lexical recall.

Runs entirely in-process on synthetic records. No model, provider, network or
production identity state is touched. It reports measured latency, recall,
precision, index cost and resident memory; it does not claim semantic search.

Usage:
    python docs/reliability/retrieval_scale.py --sizes 1000 10000 100000
    python docs/reliability/retrieval_scale.py --sizes 1000000 --max-rss-mb 4500
"""
from __future__ import annotations

import argparse
import json
import random
import resource
import statistics
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.memory import MemoryFragment, MemoryStore, PersistentMemoryStore, MemoryType  # noqa: E402

FILLER = ("budget meeting travel invoice weather garden bicycle invoice supplier "
          "calendar holiday printer quarterly schedule").split()
QUERY_TERMS = ["finalize", "summary", "recall", "delete", "purchase"]


def rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def make(store: MemoryStore, needle: str, index: int, user: str = "u", identity: str = "i") -> str:
    content = f"Record {index}: {needle} for the quarterly review"
    fragment = MemoryFragment(identity_id=identity, user_id=user, session_id="s",
                              content=content, memory_type=MemoryType.EPISODIC)
    store.add(fragment)
    return fragment.id


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[max(0, min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1)))))]


def run(size: int, queries: int) -> dict:
    rng = random.Random(20261211)
    store = MemoryStore()
    planted: dict[str, str] = {}
    started = time.perf_counter()
    for index in range(size):
        filler = " ".join(rng.choice(FILLER) for _ in range(6))
        store.add(MemoryFragment(identity_id="i", user_id="u", session_id="s",
                                 content=f"Record {index}: {filler}",
                                 memory_type=MemoryType.EPISODIC))
    populate_seconds = time.perf_counter() - started

    # Plant one target per query term; these are the only records containing
    # the canonical term, and synonym queries must still reach them.
    for term in QUERY_TERMS:
        needle = f"{term} report marker {size}"
        planted[term] = make(store, needle, size + QUERY_TERMS.index(term))

    cold_started = time.perf_counter()
    store.reindex()
    cold_index_seconds = time.perf_counter() - cold_started

    latencies: list[float] = []
    hits = 0
    precision_hits = 0
    for _ in range(queries):
        for term in QUERY_TERMS:
            synonym = {"finalize": "finish", "summary": "report", "recall": "remember",
                       "delete": "remove", "purchase": "buy"}[term]
            query = f"{synonym} the {term} for the quarterly review"
            started = time.perf_counter()
            results = store.search_keywords(query, identity_id="i", user_id="u", limit=5)
            latencies.append(time.perf_counter() - started)
            ids = [item.id for item in results]
            if planted[term] in ids:
                hits += 1
                precision_hits += sum(1 for item in results if item.id in planted.values()) / len(results)

    total_queries = queries * len(QUERY_TERMS)
    # Correction chain: an older and a newer record for the same fact must both
    # be retrievable, with recency available to the reader.
    older = make(store, "project reference number is 111111", size + 100)
    newer = make(store, "correction project reference number is 222222", size + 101)
    chain = [item.id for item in store.search_keywords(
        "current project reference number", identity_id="i", user_id="u", limit=5)]

    foreign = make(store, "shared secret finalize summary", size + 102, user="intruder")
    leaked = [item.id for item in store.search_keywords(
        "finalize summary secret", identity_id="i", user_id="u", limit=5)]

    return {
        "records": size,
        "populate_seconds": round(populate_seconds, 3),
        "cold_index_seconds": round(cold_index_seconds, 4),
        "index_terms": len(store._index),
        "index_postings": sum(len(v) for v in store._index.values()),
        "query_count": total_queries,
        "query_p50_ms": round(1000 * statistics.median(latencies), 3),
        "query_p95_ms": round(1000 * percentile(latencies, 0.95), 3),
        "query_max_ms": round(1000 * max(latencies), 3),
        "recall_at_5": round(hits / total_queries, 4),
        "precision_at_5": round(precision_hits / total_queries, 4),
        "correction_chain": {"older_returned": older in chain, "newer_returned": newer in chain},
        "foreign_scope_records_returned": leaked.count(foreign),
        "rss_mb": round(rss_mb(), 1),
        "accounting": "in-process synthetic records; index is token -> fragment ids",
    }


def restart_probe(size: int, queries: int) -> dict:
    """Cold start after a process boundary: one bounded table read, then warm."""
    with tempfile.TemporaryDirectory(prefix="idos-retrieval-") as directory:
        path = str(Path(directory) / "memory.sqlite")
        seed_store = PersistentMemoryStore(path)
        planted = {}
        for index in range(size):
            fragment = MemoryFragment(identity_id="i", user_id="u", session_id="s",
                                      content=f"Record {index}: filler quarterly review",
                                      memory_type=MemoryType.EPISODIC)
            seed_store.add(fragment)
        for term in QUERY_TERMS:
            planted[term] = make(seed_store, f"{term} report marker", size + QUERY_TERMS.index(term))

        opened = PersistentMemoryStore(path)  # same process table, new in-process caches
        cold_started = time.perf_counter()
        first = opened.search_keywords("finish the summary for the quarterly review",
                                       identity_id="i", user_id="u", limit=5)
        cold_ms = 1000 * (time.perf_counter() - cold_started)
        warm: list[float] = []
        for index in range(queries):
            started = time.perf_counter()
            opened.search_keywords(f"finalize the summary {index}", identity_id="i",
                                   user_id="u", limit=5)
            warm.append(1000 * (time.perf_counter() - started))
        return {
            "records": size,
            "cold_first_query_ms": round(cold_ms, 3),
            "warm_p50_ms": round(statistics.median(warm), 3),
            "warm_p95_ms": round(percentile(warm, 0.95), 3),
            "first_query_reached_target": planted["summary"] in [item.id for item in first],
            "db_bytes": Path(path).stat().st_size,
            "rss_mb": round(rss_mb(), 1),
        }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sizes", type=int, nargs="+", default=[1000, 10000, 100000])
    parser.add_argument("--queries", type=int, default=20)
    parser.add_argument("--max-rss-mb", type=int, default=4500)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    report = {"probe": "retrieval_scale", "sizes": [], "restart": [], "skipped": []}
    for size in args.sizes:
        if rss_mb() > args.max_rss_mb:
            report["skipped"].append({"records": size, "reason": f"rss {rss_mb():.0f}MB exceeds guard"})
            continue
        report["sizes"].append(run(size, args.queries))
    smallest = min(args.sizes)
    report["restart"].append(restart_probe(smallest, args.queries))
    text = json.dumps(report, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text)
    print(text)


if __name__ == "__main__":
    main()
