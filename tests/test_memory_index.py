"""Indexed lexical recall, synonym expansion, and scope isolation."""

from __future__ import annotations

import time

from core.memory import MemoryFragment, MemoryStore, MemoryType


def _fragment(store, content, *, user="u", identity="i", tags=None, importance=0.5):
    fragment = MemoryFragment(
        identity_id=identity, user_id=user, session_id="s", content=content,
        memory_type=MemoryType.EPISODIC, importance=importance, tags=tags or [],
    )
    store.add(fragment)
    return fragment


def test_synonym_query_reaches_relevant_episode_but_not_unrelated_records():
    store = MemoryStore()
    target = _fragment(store, "Finish the report for the quarterly review")
    _fragment(store, "The weather was sunny", user="other")
    hits = store.search_keywords("Finalize the summary.", identity_id="i", user_id="u", limit=3)
    assert [item.id for item in hits] == [target.id]
    assert store.search_keywords("Discuss chess openings.", identity_id="i", user_id="u") == []


def test_index_updates_on_add_remove_and_replacement():
    store = MemoryStore()
    first = _fragment(store, "alpha report")
    assert store.search_keywords("alpha", identity_id="i", user_id="u")
    store.remove(first.id)
    assert store.search_keywords("alpha", identity_id="i", user_id="u") == []

    second = _fragment(store, "alpha draft")
    second.content = "beta final"
    store.add(second)
    assert store.search_keywords("beta", identity_id="i", user_id="u")
    assert store.search_keywords("alpha", identity_id="i", user_id="u") == []


def test_scope_filter_is_applied_after_index_lookup():
    store = MemoryStore()
    mine = _fragment(store, "shared secret token", user="u")
    _fragment(store, "shared secret token", user="other")
    hits = store.search_keywords("secret token", identity_id="i", user_id="u")
    assert [item.id for item in hits] == [mine.id]


def test_indexed_query_does_not_scan_all_records_on_the_hot_path():
    store = MemoryStore()
    for index in range(20000):
        _fragment(store, f"filler record {index} about unrelated topic", user="u")
    target = _fragment(store, "Finish the report for the quarterly review", user="u")
    store.reindex()  # cold build is explicit; the hot path below must not scan
    started = time.perf_counter()
    hits = store.search_keywords("Finalize the summary.", identity_id="i", user_id="u", limit=5)
    elapsed = time.perf_counter() - started
    assert hits and hits[0].id == target.id
    # A full scan of 20k records is far slower than one inverted lookup. The
    # threshold is deliberately generous for slow CI machines.
    assert elapsed < 0.25, elapsed
