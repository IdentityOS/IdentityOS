"""Regression coverage for automatic portable recall and durable memory writes."""

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from core.cognitive_engine import ContextComposer
from core.identity import create_identity
from core.memory import MemoryFragment, MemoryStore, MemoryType
from identityos.paths import get_paths
from identityos.portability import export_identity, import_identity
from runtime.orchestrator import IdentityRuntime, InteractionRequest
from runtime.persistence import JSONFileBackend


def test_previous_session_recall_matches_topic_and_user():
    identity = create_identity(name="Archivist", identity_id="archivist")
    store = MemoryStore()
    relevant = store.add(MemoryFragment(
        identity_id=identity.id, user_id="operator", session_id="old",
        content="The Winter Lantern pickup location is Hall F.", memory_type=MemoryType.SEMANTIC,
    ))
    store.add(MemoryFragment(
        identity_id=identity.id, user_id="someone-else", session_id="old",
        content="The Winter Lantern pickup location is Hall Z.", importance=1,
    ))
    store.add(MemoryFragment(
        identity_id=identity.id, user_id="operator", session_id="other",
        content="The orchard keys are at reception.", importance=1, tags=["interaction"],
    ))

    composer = ContextComposer()
    current = composer.compose(identity, memory_store=store, user_id="operator",
                               session_id="new", query="Where can I pick up the Winter Lantern?")
    assert "Hall F" in current.memory_block
    assert "Hall Z" not in current.render()
    assert "orchard keys" not in current.render()
    assert current.source_ids["memory"] == [relevant.id]
    unrelated = composer.compose(identity, memory_store=store, user_id="operator",
                                 session_id="new", query="Calculate the total cost.")
    assert unrelated.memory_block == ""


def test_portable_reload_prefers_latest_committed_version(monkeypatch, tmp_path):
    monkeypatch.setenv("IDENTITYOS_HOME", str(tmp_path / "source"))
    source = get_paths().ensure()
    storage = JSONFileBackend(str(source.identity_store))
    runtime = IdentityRuntime(storage=storage)
    runtime.register(create_identity(name="Archivist", identity_id="archivist"))
    memory = MemoryFragment(
        identity_id="archivist", user_id="operator", session_id="old",
        content="The ceramics pickup code is 502.", memory_type=MemoryType.SEMANTIC,
    )
    storage.save_memory("archivist", memory.to_dict())
    memory.content = "The ceramics pickup code is 619."
    storage.save_memory("archivist", memory.to_dict())
    runtime.shutdown()

    archive = tmp_path / "identity.json"
    export_identity("archivist", archive, paths=source)
    monkeypatch.setenv("IDENTITYOS_HOME", str(tmp_path / "destination"))
    destination = get_paths().ensure()
    import_identity(archive, paths=destination)
    check = """
from identityos.paths import get_paths
from runtime.persistence import JSONFileBackend
from runtime.orchestrator import IdentityRuntime, InteractionRequest

class Capture:
    model = "capture"
    def generate(self, context, user_input, identity, **kwargs):
        self.context = context
        return "Fixture response"

adapter = Capture()
runtime = IdentityRuntime(adapter=adapter, storage=JSONFileBackend(str(get_paths().identity_store)))
runtime.load("archivist")
runtime.process(InteractionRequest(identity_id="archivist", user_id="operator",
                                   user_input="What is the ceramics pickup code?"))
assert "619" in adapter.context
assert "502" not in adapter.context
runtime.shutdown()
"""
    subprocess.run([sys.executable, "-c", check], check=True, capture_output=True, text=True)


def test_parallel_json_writers_keep_every_record(tmp_path):
    workers = 8
    iterations = 20
    barrier = Barrier(workers)

    def write(worker):
        storage = JSONFileBackend(str(tmp_path))
        barrier.wait(timeout=10)
        for step in range(iterations):
            storage.save_memory("archivist", {"id": f"{worker}-{step}", "user_id": "operator"})

    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(write, range(workers)))
    reloaded = JSONFileBackend(str(tmp_path)).load_memories("archivist")
    assert {row["id"] for row in reloaded} == {
        f"{worker}-{step}" for worker in range(workers) for step in range(iterations)
    }


def test_engineer_reports_runtime_facts_without_model(tmp_path, monkeypatch):
    class MustNotGenerate:
        model = "sentinel"

        def generate(self, **kwargs):
            raise AssertionError("host inspection must not call the model")

    monkeypatch.setenv("COLAB_RELEASE_TAG", "test-host-marker")
    monkeypatch.setenv("HOSTNAME", "private-instance-id")
    runtime = IdentityRuntime(
        adapter=MustNotGenerate(), storage=JSONFileBackend(str(tmp_path)),
    )
    runtime.register(create_identity(name="Engineer", identity_id="engineer"))
    try:
        reply = runtime.process(InteractionRequest(
            identity_id="engineer", user_input="Where are you running?",
        ))
        assert reply.metadata["generation_provenance"]["generation_mode"] == "runtime_self_inspection"
        assert "Google Colab" in reply.output
        assert "JSONFileBackend" in reply.output
        assert "private-instance-id" not in reply.output
        assert "test-host-marker" not in reply.output
    finally:
        runtime.shutdown()


def test_job_reasoning_uses_normal_chat_while_self_state_stays_grounded():
    from core.self_knowledge import needs_grounding

    assert not needs_grounding("Jobs have these memory costs: A=3, B=5. How many fit below 5?")
    assert not needs_grounding("Help me write a test for the job queue.")
    assert needs_grounding("Which of your skills are installed?")
    assert needs_grounding("Report your job status.")


def test_parallel_processes_share_json_memory_lock(tmp_path):
    worker = """
import sys
from runtime.persistence import JSONFileBackend

store = JSONFileBackend(sys.argv[1])
for index in range(20):
    store.save_memory("archivist", {"id": f"{sys.argv[2]}-{index}"})
"""
    children = [
        subprocess.Popen([sys.executable, "-c", worker, str(tmp_path), str(index)])
        for index in range(4)
    ]
    try:
        assert all(child.wait(timeout=20) == 0 for child in children)
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.wait()
    rows = JSONFileBackend(str(tmp_path)).load_memories("archivist")
    assert len(rows) == 80
    assert len({row["id"] for row in rows}) == 80
