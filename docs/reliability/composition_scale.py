"""Full context-composition probe over synthetic memory scopes.

Measures the standard (legacy) and compact composition paths at 1k/10k/100k
records. The corpus deliberately contains common terms, ambiguous words,
synonyms, a correction chain, distractors and cross-user adversarial records.

No model, provider, network or production identity state is touched.

Usage:
    python docs/reliability/composition_scale.py --sizes 1000 10000 100000
    python docs/reliability/composition_scale.py --sizes 1000000 --max-rss-mb 4500
"""
from __future__ import annotations

import argparse
import json
import random
import resource
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.cognitive_engine import ContextComposer  # noqa: E402
from core.identity import create_identity  # noqa: E402
from core.memory import MemoryFragment, MemoryStore, MemoryType  # noqa: E402

FILLER = (
    "budget meeting travel invoice weather garden bicycle supplier calendar "
    "holiday printer quarterly schedule project report review planning"
).split()
QUERIES = [
    ("common_terms", "project report quarterly review", "common target"),
    ("ambiguous_bank", "bank account statement", "finance target"),
    ("synonym", "finalize the summary", "finish the report"),
    ("correction", "current project reference number", "correction project reference"),
    ("adversarial_scope", "finalize summary secret", "own secret target"),
]
FOREIGN_PHRASES = {
    "common_terms": "project report quarterly review foreign",
    "ambiguous_bank": "bank account statement foreign",
    "synonym": "finish the report foreign",
    "correction": "current project reference number foreign",
    "adversarial_scope": "finalize summary secret foreign",
}


def rss_mb() -> float:
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024


def percentile(values, fraction):
    ordered = sorted(values)
    return ordered[max(0, min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1)))))]


def _add(store, identity, user, content, *, session="s1", tags=None,
         created_at=None, related=None):
    fragment = MemoryFragment(
        identity_id=identity,
        user_id=user,
        session_id=session,
        content=content,
        memory_type=MemoryType.EPISODIC,
        tags=tags or [],
        related_memory_ids=list(related or []),
    )
    if created_at is not None:
        fragment.created_at = created_at
    store.add(fragment)
    return fragment


def build(size: int, identity: str = "scale", user: str = "u"):
    rng = random.Random(20261212)
    store = MemoryStore()
    now = datetime.now(timezone.utc)
    started = time.perf_counter()
    for index in range(max(0, size - 20)):
        words = " ".join(rng.choice(FILLER) for _ in range(6))
        _add(store, identity, user, f"Record {index}: {words}", session=f"s{index % 7}",
             created_at=now - timedelta(minutes=size - index))

    # Common-term target.
    common = _add(store, identity, user, "common target project report quarterly review")
    # Ambiguous distractors and the intended finance target.
    for index in range(6):
        _add(store, identity, user, f"river bank erosion note {index}", session="s2")
    for index in range(6):
        _add(store, identity, user, f"bank account statement archive {index}", session="s2")
    finance = _add(store, identity, user, "finance target bank account statement for audit",
                   session="s2")
    # Synonym target.
    synonym = _add(store, identity, user, "finish the report for the quarterly review",
                   session="s2")
    # Correction chain: the newer record explicitly links to the older one.
    older = _add(store, identity, user, "project reference number is 111111",
                 session="s3", created_at=now - timedelta(days=3))
    newer = _add(store, identity, user, "correction project reference number is 222222",
                 session="s3", created_at=now - timedelta(hours=1), related=[older.id])
    # Authorized secret and foreign records that contain the same query terms.
    own_secret = _add(store, identity, user, "own secret target finalize summary secret",
                      session="s4")
    for index in range(max(20, size // 5)):
        phrase = list(FOREIGN_PHRASES.values())[index % len(FOREIGN_PHRASES)]
        target_identity = "other" if index % 2 else identity
        target_user = "intruder"
        _add(store, target_identity, target_user, f"{phrase} {index}", session="s9")
    build_seconds = time.perf_counter() - started
    return store, {
        "common": common.id,
        "finance": finance.id,
        "synonym": synonym.id,
        "older": older.id,
        "newer": newer.id,
        "own_secret": own_secret.id,
        "foreign_phrases": list(FOREIGN_PHRASES.values()),
        "build_seconds": build_seconds,
    }


def _composer(compact: bool) -> ContextComposer:
    return ContextComposer(
        compact_context=compact,
        include_identity=False,
        include_identity_evolution=False,
        include_skills=False,
        include_goals=False,
        include_relationships=False,
        include_motivations=False,
        include_timeline=False,
        include_synthesis=False,
    )


def _measure(store, identity, markers, repeats: int):
    identity_spec = create_identity(name="Scale", identity_id=identity)
    results = {}
    for profile, compact in (("standard", False), ("compact", True)):
        composer = _composer(compact)
        profile_result = {"queries": {}, "compose_ms": [], "memory_ms": []}
        for name, query, expected in QUERIES:
            compose_times = []
            memory_times = []
            memory_text = ""
            for _ in range(repeats):
                started = time.perf_counter()
                context = composer.compose(
                    identity=identity_spec,
                    memory_store=store,
                    user_id="u",
                    query=query,
                    top_k_memories=5,
                    session_id="s1",
                )
                compose_times.append(1000 * (time.perf_counter() - started))
                memory_text = context.memory_block
                started = time.perf_counter()
                composer._render_memory(store, identity, query, 5, "s1", "u")
                memory_times.append(1000 * (time.perf_counter() - started))
            profile_result["compose_ms"].extend(compose_times)
            profile_result["memory_ms"].extend(memory_times)
            foreign_leaked = any(
                phrase in memory_text for phrase in markers["foreign_phrases"]
            )
            found = {
                "expected_present": expected in memory_text,
                "foreign_leaked": foreign_leaked,
            }
            if name == "correction":
                found["older_present"] = "111111" in memory_text
                found["newer_present"] = "222222" in memory_text
            if name == "adversarial_scope":
                found["own_secret_present"] = "own secret target" in memory_text
            profile_result["queries"][name] = found
        results[profile] = {
            "queries": profile_result["queries"],
            "compose_p50_ms": round(statistics.median(profile_result["compose_ms"]), 3),
            "compose_p95_ms": round(percentile(profile_result["compose_ms"], 0.95), 3),
            "memory_p50_ms": round(statistics.median(profile_result["memory_ms"]), 3),
            "memory_p95_ms": round(percentile(profile_result["memory_ms"], 0.95), 3),
        }
    return results


def run(size: int, repeats: int) -> dict:
    store, markers = build(size)
    # Bound the index before timing; population is not part of a hot query.
    started = time.perf_counter()
    store.reindex()
    index_seconds = time.perf_counter() - started
    results = _measure(store, "scale", markers, repeats)
    return {
        "records": size,
        "build_seconds": round(markers["build_seconds"], 3),
        "index_seconds": round(index_seconds, 4),
        "index_terms": len(store._index),
        "index_postings": sum(len(bucket) for bucket in store._index.values()),
        "scope_count": len(store._scopes.get("scale", {})),
        "profiles": results,
        "rss_mb": round(rss_mb(), 1),
        "accounting": "in-process synthetic records and markers; no model call",
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--sizes", type=int, nargs="+", default=[1000, 10000, 100000])
    parser.add_argument("--repeats", type=int, default=5)
    parser.add_argument("--max-rss-mb", type=int, default=4500)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    report = {"probe": "composition_scale", "sizes": [], "skipped": []}
    for size in args.sizes:
        if rss_mb() > args.max_rss_mb:
            report["skipped"].append({"records": size,
                                      "reason": f"rss {rss_mb():.0f}MB exceeds guard"})
            continue
        report["sizes"].append(run(size, args.repeats))
    text = json.dumps(report, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text)
    print(text)


if __name__ == "__main__":
    main()
