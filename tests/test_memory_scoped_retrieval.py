"""Scoped retrieval inside context composition.

The standard and compact memory paths must use the index and scoped direct
lookups, never materialize the whole identity/user history, and never let
foreign records crowd authorized candidates out of the bounded set.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from core.cognitive_engine import ContextComposer
from core.memory import MemoryFragment, MemoryStore, MemoryType, PersistentMemoryStore


def _add(store, content, *, user="u", identity="i", session="s", tags=None,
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


def _boom(*args, **kwargs):
    raise AssertionError("full-scope materialization was used")


def test_composition_does_not_materialize_the_scope():
    store = MemoryStore()
    for index in range(5000):
        _add(store, f"filler {index} about weather and travel")
    target = _add(store, "finish the quarterly report", session="s1")

    composer = ContextComposer(compact_context=True)
    store.by_user = _boom
    store.by_identity = _boom
    store.all = _boom

    rendered = composer._render_memory(
        store, "i", "finalize the summary", 5, "s1", "u"
    )
    assert target.id
    assert "finish the quarterly report" in rendered


def test_foreign_records_cannot_crowd_authorized_candidates():
    store = MemoryStore()
    # Enough foreign records to fill the historical global candidate cap with
    # a single common token before any authorized record is reached.
    for index in range(2600):
        _add(store, f"finalize summary secret {index}", user="intruder")
    target = _add(store, "finish the quarterly report summary", user="u")

    hits = store.search_keywords("finalize summary", identity_id="i", user_id="u", limit=5)
    assert [item.id for item in hits] == [target.id]


def test_recent_and_session_views_are_scoped_and_bounded():
    store = MemoryStore()
    now = datetime.now(timezone.utc)
    older = _add(store, "older s1 turn", session="s1", tags=["interaction"],
                 created_at=now - timedelta(minutes=10))
    newer = _add(store, "newer s1 turn", session="s1", tags=["interaction"],
                 created_at=now - timedelta(minutes=1))
    _add(store, "other session turn", session="s2", tags=["interaction"],
         created_at=now - timedelta(minutes=2))
    _add(store, "foreign recent turn", user="intruder", session="s1",
         tags=["interaction"], created_at=now)

    recent = store.recent_session("s1", "i", "u", n=2, interactions_only=True)
    assert [item.id for item in recent] == [newer.id, older.id]
    assert all(item.user_id != "intruder" for item in recent)

    latest = store.recent_scoped("i", "u", n=1, interactions_only=True)
    assert [item.id for item in latest] == [newer.id]


def test_linked_lookup_never_crosses_the_authorized_scope():
    store = MemoryStore()
    foreign = _add(store, "foreign linked secret", user="intruder", session="s2")
    own = _add(store, "alpha report", related=[foreign.id])
    _add(store, "unrelated", user="other")

    composer = ContextComposer(compact_context=True)
    rendered = composer._render_memory(store, "i", "alpha", 5, "s", "u")
    assert own.id
    assert "alpha report" in rendered
    assert "foreign linked secret" not in rendered


def test_session_and_link_survive_persistent_restart():
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory(prefix="idos-scoped-") as directory:
        path = str(Path(directory) / "memory.sqlite")
        seed = PersistentMemoryStore(path)
        now = datetime.now(timezone.utc)
        target = _add(seed, "finish the quarterly report", session="s1",
                      tags=["interaction"], created_at=now)
        linked = _add(seed, "report correction appendix", session="s2")
        target.related_memory_ids.append(linked.id)
        seed.add(target)

        reopened = PersistentMemoryStore(path)
        hits = reopened.search_keywords("finalize summary", identity_id="i",
                                        user_id="u", limit=5)
        assert target.id in [item.id for item in hits]
        session = reopened.recent_session("s1", "i", "u", n=2, interactions_only=True)
        assert [item.id for item in session] == [target.id]
        assert reopened.peek_scoped(linked.id, "i", "u").id == linked.id
        # A foreign scope cannot read the same direct id.
        assert reopened.peek_scoped(linked.id, "i", "intruder") is None


def test_session_history_retrieval_expands_synonyms():
    store = MemoryStore()
    _add(store, "current session turn", session="s1", tags=["interaction"])
    target = _add(store, "finish the report for the quarterly review", session="s2")

    composer = ContextComposer(compact_context=True)
    rendered = composer._render_memory(store, "i", "finalize the summary", 5, "s1", "u")
    assert target.id
    assert "finish the report" in rendered


def test_update_remove_and_reimport_keep_the_scoped_index_consistent():
    store = MemoryStore()
    fragment = _add(store, "alpha report")
    assert store.search_keywords("alpha", identity_id="i", user_id="u")
    fragment.content = "beta final"
    store.add(fragment)
    assert store.search_keywords("beta", identity_id="i", user_id="u")
    assert store.search_keywords("alpha", identity_id="i", user_id="u") == []
    store.remove(fragment.id)
    assert store.search_keywords("beta", identity_id="i", user_id="u") == []
    assert store.recent_scoped("i", "u", n=5) == []
