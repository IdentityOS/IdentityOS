"""Use-case regressions: new-session recall, durable storage, and scope."""
from core.memory import MemoryFragment, MemoryStore, PersistentMemoryStore
from core.cognitive_engine import ContextComposer, ComposedContext


def seed(store):
    own = MemoryFragment(identity_id="mara", user_id="alice", session_id="old",
                         content="Finish the report by preserving the approved 2025 row.")
    foreign = MemoryFragment(identity_id="mara", user_id="bob", session_id="old",
                             content="Finish the report with BOB_PRIVATE_CANARY.")
    other = MemoryFragment(identity_id="other", user_id="alice", session_id="old",
                           content="Finish the report with OTHER_IDENTITY_CANARY.")
    distractor = MemoryFragment(identity_id="mara", user_id="alice", session_id="old",
                                content="Unrelated weather observations.")
    for item in (own, foreign, other, distractor):
        store.add(item)
    return own.id


def test_new_session_task_surfaces_relevant_older_episode():
    store = MemoryStore()
    expected = seed(store)
    ctx = ComposedContext()
    block = ContextComposer()._render_memory(store, "mara", "Finish the report.", 5,
                                             session_id="new", user_id="alice", ctx=ctx)
    assert "approved 2025 row" in block
    assert "BOB_PRIVATE_CANARY" not in block
    assert "OTHER_IDENTITY_CANARY" not in block
    assert "Unrelated weather" not in block
    assert expected in ctx.source_ids["memory"]


def test_ordinary_unrelated_request_does_not_surface_old_memory():
    store = MemoryStore()
    seed(store)
    assert not ContextComposer()._render_memory(store, "mara", "Play chess", 5,
                                                session_id="new", user_id="alice")


def test_natural_language_recall_survives_sqlite_restart(tmp_path):
    path = str(tmp_path / "memory.sqlite")
    expected = seed(PersistentMemoryStore(path))
    restarted = PersistentMemoryStore(path)
    results = restarted.search_keywords("What is the approved report row?",
                                        identity_id="mara", user_id="alice")
    assert [f.id for f in results] == [expected]
    assert restarted.search_keywords("what is it?", identity_id="mara", user_id="alice") == []
