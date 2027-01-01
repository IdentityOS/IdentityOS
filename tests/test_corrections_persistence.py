"""Regression tests for persistence corrections.

Covers: concurrent JSON memory writes (threads, separate instances, and
separate processes), upsert-by-id, most-recent duplicate-id loading,
correction and forget surviving restart, SQLite memory persistence,
unload cache invalidation, import persistence, and blank model output.
"""

import json
import multiprocessing
import threading

import pytest

from core.identity import create_identity
from core.memory import MemoryFragment, MemoryType
from identityos.identity import Identity, IdentityObject
from runtime.orchestrator import IdentityRuntime, InteractionRequest
from runtime.persistence import (
    InMemoryBackend,
    JSONFileBackend,
    SQLiteBackend,
    dedupe_memory_records,
)


def _memory(memory_id, content, **extra):
    record = {
        "id": memory_id,
        "identity_id": "audit-id",
        "content": content,
        "user_id": "u",
    }
    record.update(extra)
    return record


# ---------------------------------------------------------------------------
# Concurrent write safety
# ---------------------------------------------------------------------------

class TestConcurrentJSONWrites:
    def test_twenty_writers_five_each_separate_instances_zero_loss(self, tmp_path):
        root = str(tmp_path / "store")
        backend = JSONFileBackend(root)
        path = backend._memories_path("audit-id", create=True)
        seed = [_memory(f"seed-{i}", "x" * 200) for i in range(500)]
        backend._write_json(path, seed)

        barrier = threading.Barrier(20)
        errors = []

        def writer(w):
            try:
                own = JSONFileBackend(root)
                barrier.wait()
                for j in range(5):
                    own.save_memory("audit-id", _memory(f"w{w}-{j}", f"record {w} {j}"))
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        threads = [threading.Thread(target=writer, args=(w,)) for w in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert errors == []
        final = JSONFileBackend(root).load_memories("audit-id")
        ids = {m["id"] for m in final}
        assert sum(1 for i in ids if i.startswith("w")) == 100
        assert len(final) == 600

    def test_concurrent_namespace_blob_writes_not_torn(self, tmp_path):
        root = str(tmp_path / "store")
        JSONFileBackend(root).save("audit-id", "fact_store", {"facts": [], "v": -1})
        barrier = threading.Barrier(10)
        errors = []

        def writer(w):
            try:
                own = JSONFileBackend(root)
                barrier.wait()
                for _ in range(5):
                    own.save("audit-id", "fact_store", {"facts": [], "v": w})
                    loaded = own.load("audit-id", "fact_store")
                    assert loaded["v"] in range(-1, 10)
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        threads = [threading.Thread(target=writer, args=(w,)) for w in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []


def _process_writer(root, worker, per_writer, barrier):
    backend = JSONFileBackend(root)
    barrier.wait()
    for j in range(per_writer):
        backend.save_memory("audit-id", _memory(f"p{worker}-{j}", "record"))


@pytest.mark.skipif(
    "fork" not in multiprocessing.get_all_start_methods(),
    reason="requires fork start method",
)
def test_concurrent_json_writes_across_processes_zero_loss(tmp_path):
    root = str(tmp_path / "store")
    JSONFileBackend(root).save_memory("audit-id", _memory("seed", "seed"))
    ctx = multiprocessing.get_context("fork")
    barrier = ctx.Barrier(10)
    processes = [
        ctx.Process(target=_process_writer, args=(root, w, 10, barrier))
        for w in range(10)
    ]
    for p in processes:
        p.start()
    for p in processes:
        p.join()
    assert [p.exitcode for p in processes] == [0] * 10
    final = JSONFileBackend(root).load_memories("audit-id")
    assert sum(1 for m in final if m["id"].startswith("p")) == 100
    assert len(final) == 101


# ---------------------------------------------------------------------------
# Upsert, duplicate-id archives, correction persistence
# ---------------------------------------------------------------------------

class TestCorrectionPersistence:
    def test_save_memory_upserts_by_id(self, tmp_path):
        backend = JSONFileBackend(str(tmp_path / "store"))
        backend.save_memory("audit-id", _memory("m1", "User lives in Tulsa"))
        backend.save_memory("audit-id", _memory("m1", "User lives in Oklahoma City"))
        loaded = backend.load_memories("audit-id")
        assert [m["content"] for m in loaded] == ["User lives in Oklahoma City"]

    def test_dedupe_keeps_most_recently_accessed_duplicate(self):
        records = [
            _memory("m1", "earliest", created_at="2026-01-01T00:00:00+00:00",
                    last_accessed="2026-01-02T00:00:00+00:00", access_count=1),
            _memory("m2", "other"),
            _memory("m1", "most recent", created_at="2026-01-01T00:00:00+00:00",
                    last_accessed="2026-06-01T00:00:00+00:00", access_count=9),
            _memory("m1", "middle", created_at="2026-01-01T00:00:00+00:00",
                    last_accessed="2026-03-01T00:00:00+00:00", access_count=4),
        ]
        deduped = dedupe_memory_records(records)
        assert [(m["id"], m["content"]) for m in deduped] == [
            ("m2", "other"),
            ("m1", "most recent"),
        ]

    def test_loader_keeps_latest_of_duplicate_id_archive(self, tmp_path):
        root = str(tmp_path / "store")
        runtime = IdentityRuntime(storage=JSONFileBackend(root))
        runtime.register(create_identity(name="Bot", identity_id="audit-id"))
        # Simulate a pre-fix archive: original plus appended correction,
        # same id, written directly to the memories file.
        backend = JSONFileBackend(root)
        frag = MemoryFragment(
            identity_id="audit-id", user_id="u",
            content="User lives in Tulsa",
            memory_type=MemoryType.SEMANTIC, tags=["semantic"],
        )
        original = frag.to_dict()
        frag.content = "User lives in Oklahoma City"
        correction = frag.to_dict()
        path = backend._memories_path("audit-id", create=True)
        backend._write_json(path, [original, correction])

        restarted = IdentityRuntime(storage=JSONFileBackend(root))
        assert restarted.load("audit-id") is not None
        loaded = restarted.memory_store.by_identity("audit-id")
        assert [m.content for m in loaded] == ["User lives in Oklahoma City"]

    def test_semantic_correction_survives_restart_without_duplicates(self, tmp_path):
        root = str(tmp_path / "store")
        runtime = IdentityRuntime(storage=JSONFileBackend(root))
        runtime.register(create_identity(name="Bot", identity_id="audit-id"))
        first = runtime._extract_and_store_semantic_memory(
            "My favorite color is blue and I like it a lot", "ok", "audit-id",
        )
        second = runtime._extract_and_store_semantic_memory(
            "My favorite color is green and I like it a lot", "ok", "audit-id",
        )
        assert first is not None and second is not None
        assert first.id == second.id

        on_disk = JSONFileBackend(root).load_memories("audit-id")
        assert len([m for m in on_disk if m["id"] == first.id]) == 1

        restarted = IdentityRuntime(storage=JSONFileBackend(root))
        restarted.load("audit-id")
        loaded = restarted.memory_store.get(first.id)
        assert loaded is not None
        assert loaded.content == "My favorite color is green and I like it a lot"

    def test_forget_persists_across_restart(self, tmp_path):
        root = str(tmp_path / "store")
        identity = Identity.create("Bot", identity_id="bot-1", storage_path=root)
        keep = identity.remember("The deployment codename is Blue Heron")
        drop = identity.remember("The old codename was Red Falcon")
        assert identity.forget(drop) is True
        assert identity.forget("no-such-id") is False

        restarted = Identity.load("bot-1", storage_path=root)
        contents = [m["content"] for m in restarted.memories()]
        assert contents == ["The deployment codename is Blue Heron"]
        assert restarted.memories()[0]["id"] == keep


# ---------------------------------------------------------------------------
# SQLite backend
# ---------------------------------------------------------------------------

class TestSQLiteMemories:
    def test_save_load_upsert_delete_roundtrip(self, tmp_path):
        backend = SQLiteBackend(str(tmp_path / "ids.db"))
        backend.save_memory("audit-id", _memory("m1", "hello"))
        backend.save_memory("audit-id", _memory("m2", "world"))
        backend.save_memory("audit-id", _memory("m1", "corrected"))
        loaded = backend.load_memories("audit-id")
        assert [(m["id"], m["content"]) for m in loaded] == [
            ("m1", "corrected"),
            ("m2", "world"),
        ]
        assert backend.delete_memory("audit-id", "m1") is True
        assert backend.delete_memory("audit-id", "m1") is False
        assert [m["id"] for m in backend.load_memories("audit-id")] == ["m2"]
        backend.delete_memories("audit-id")
        assert backend.load_memories("audit-id") == []

    def test_delete_user_memories(self, tmp_path):
        backend = SQLiteBackend(str(tmp_path / "ids.db"))
        backend.save_memory("audit-id", _memory("m1", "a", user_id="alice"))
        backend.save_memory("audit-id", _memory("m2", "b", user_id="bob"))
        assert backend.delete_user_memories("audit-id", "alice") == 1
        assert [m["id"] for m in backend.load_memories("audit-id")] == ["m2"]

    def test_concurrent_writers_separate_instances(self, tmp_path):
        db_path = str(tmp_path / "ids.db")
        SQLiteBackend(db_path).save_memory("audit-id", _memory("seed", "seed"))
        barrier = threading.Barrier(10)
        errors = []

        def writer(w):
            try:
                own = SQLiteBackend(db_path)
                barrier.wait()
                for j in range(5):
                    own.save_memory("audit-id", _memory(f"w{w}-{j}", "record"))
            except Exception as exc:  # noqa: BLE001
                errors.append(repr(exc))

        threads = [threading.Thread(target=writer, args=(w,)) for w in range(10)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert errors == []
        final = SQLiteBackend(db_path).load_memories("audit-id")
        assert len(final) == 51

    def test_runtime_memories_survive_restart_on_sqlite(self, tmp_path):
        db_path = str(tmp_path / "ids.db")
        runtime = IdentityRuntime(storage=SQLiteBackend(db_path))
        runtime.register(create_identity(name="Bot", identity_id="audit-id"))
        IdentityObject(runtime, "audit-id").remember("SQLite keeps this memory")

        restarted = IdentityRuntime(storage=SQLiteBackend(db_path))
        restarted.load("audit-id")
        contents = [m.content for m in restarted.memory_store.by_identity("audit-id")]
        assert contents == ["SQLite keeps this memory"]


# ---------------------------------------------------------------------------
# Cache invalidation on unload
# ---------------------------------------------------------------------------

class TestUnloadInvalidation:
    def test_unload_clears_caches_and_reload_reads_disk(self, tmp_path):
        root = str(tmp_path / "store")
        runtime = IdentityRuntime(storage=JSONFileBackend(root))
        runtime.register(create_identity(name="Bot", identity_id="audit-id"))
        identity = IdentityObject(runtime, "audit-id")
        memory_id = identity.remember("User lives in Tulsa")

        from core.identity_facts import FactSource
        runtime._fact_stores["audit-id"].merge_or_reinforce(
            "preferences.favorite_color", "blue", 0.9, [], FactSource.USER_INFERRED,
        )
        runtime._save_fact_store("audit-id")
        profile = runtime._get_user_profile("audit-id")
        profile.add_or_update("city", "Tulsa", source="test")
        runtime._save_user_profile("audit-id")

        # Another writer updates disk underneath the cached runtime.
        external = JSONFileBackend(root)
        external.save_memory("audit-id", {
            "id": memory_id, "identity_id": "audit-id", "user_id": "audit-id",
            "content": "User lives in Oklahoma City",
            "memory_type": "semantic", "tags": [],
        })
        from core.identity_facts import FactStore
        fresh_facts = FactStore()
        fresh_facts.merge_or_reinforce(
            "preferences.favorite_color", "green", 0.9, [], FactSource.USER_INFERRED,
        )
        external.save("audit-id", "fact_store", fresh_facts.to_dict_full())
        from core.user_profile import UserProfile
        fresh_profile = UserProfile(user_id="audit-id")
        fresh_profile.add_or_update("city", "Oklahoma City", source="test")
        external.save(
            "audit-id",
            IdentityRuntime._user_profile_namespace("audit-id"),
            fresh_profile.to_dict(),
        )

        assert runtime.unload("audit-id") is True
        assert runtime.memory_store.by_identity("audit-id") == []
        assert "audit-id" not in runtime._fact_stores
        assert all(k[0] != "audit-id" for k in runtime._user_profiles)

        assert runtime.load("audit-id") is not None
        contents = [m.content for m in runtime.memory_store.by_identity("audit-id")]
        assert contents == ["User lives in Oklahoma City"]
        fact = runtime._fact_stores["audit-id"].find("preferences.favorite_color")
        assert fact is not None and fact.value == "green"
        reloaded_profile = runtime._get_user_profile("audit-id")
        assert reloaded_profile._facts["city"].value == "Oklahoma City"


# ---------------------------------------------------------------------------
# Import persistence
# ---------------------------------------------------------------------------

class TestImportPersistence:
    def _exported(self, tmp_path):
        source_root = str(tmp_path / "source")
        source = Identity.create("Bot", identity_id="bot-1", storage_path=source_root)
        source.remember("Imported memories must survive restart")
        source.goal("Learn the imported goal")
        return source.export()

    def test_import_into_existing_identity_persists(self, tmp_path):
        data = self._exported(tmp_path)
        root = str(tmp_path / "target")
        target = Identity.create("Other", identity_id="bot-2", storage_path=root)
        imported = target.import_(data)
        assert imported >= 2

        restarted = Identity.load("bot-2", storage_path=root)
        contents = [m["content"] for m in restarted.memories()]
        assert "Imported memories must survive restart" in contents
        goal_titles = [g["title"] for g in restarted.goals()]
        assert "Learn the imported goal" in goal_titles

    def test_from_file_persists_memories(self, tmp_path, monkeypatch):
        data = self._exported(tmp_path)
        export_path = tmp_path / "export.json"
        export_path.write_text(json.dumps(data), encoding="utf-8")
        root = str(tmp_path / "imported")
        monkeypatch.setenv("IDENTITY_STORE_PATH", root)

        imported = Identity.from_file(str(export_path))
        assert imported.id == "bot-1"

        restarted = Identity.load("bot-1", storage_path=root)
        contents = [m["content"] for m in restarted.memories()]
        assert "Imported memories must survive restart" in contents

    def test_import_dedupes_duplicate_memory_ids(self, tmp_path):
        data = self._exported(tmp_path)
        original = data["memories"][0]
        stale = dict(original, content="stale copy",
                     last_accessed="2026-01-01T00:00:00+00:00", access_count=1)
        latest = dict(original, content="latest copy",
                      last_accessed="2026-06-01T00:00:00+00:00", access_count=5)
        data["memories"] = [stale, latest, dict(stale)]

        root = str(tmp_path / "target")
        target = Identity.create("Other", identity_id="bot-2", storage_path=root)
        target.import_(data)

        restarted = Identity.load("bot-2", storage_path=root)
        contents = [m["content"] for m in restarted.memories()]
        assert contents == ["latest copy"]


# ---------------------------------------------------------------------------
# In-memory backend + blank output
# ---------------------------------------------------------------------------

class TestInMemoryBackend:
    def test_upsert_and_delete_memory(self):
        backend = InMemoryBackend()
        backend.save_memory("audit-id", _memory("m1", "old"))
        backend.save_memory("audit-id", _memory("m1", "new"))
        assert [m["content"] for m in backend.load_memories("audit-id")] == ["new"]
        assert backend.delete_memory("audit-id", "m1") is True
        assert backend.load_memories("audit-id") == []


class _BlankAdapter:
    model = "blank-stub"

    def generate(self, **kwargs):
        return "   "


def test_blank_model_output_is_not_returned_blank(tmp_path):
    runtime = IdentityRuntime(
        adapter=_BlankAdapter(),
        storage=JSONFileBackend(str(tmp_path / "store")),
    )
    runtime.register(create_identity(name="Bot", identity_id="audit-id"))
    response = runtime.process(InteractionRequest(
        identity_id="audit-id",
        user_input="Hello there, how are you today?",
        session_id="s1",
    ))
    assert response.output.strip()
    assert "empty reply" in response.output
