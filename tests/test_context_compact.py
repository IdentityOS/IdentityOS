"""Compact context is opt-in: preserve evidence, avoid redundant rendering, measure input."""
from core.cognitive_engine import ContextComposer
from core.context_compact import measure_request
from core.identity import IdentitySpec
from core.identity_facts import FactSource, FactStore
from core.memory import MemoryFragment, MemoryStore
from runtime.orchestrator import IdentityRuntime, InteractionRequest


def test_compact_projection_preserves_selected_sources_across_task_families():
    identity = IdentitySpec(id="mara", name="Mara", persona="Research assistant")
    facts = FactStore()
    fact = facts.merge_or_reinforce("preferences.color", "violet", .9, [],
                                    FactSource.RUNTIME_INFERRED, evidence_id="fixture-fact")
    for query, prior in [
        ("Finish the report", "Finish the report with approved record A."),
        ("Schedule the meeting", "Schedule the meeting on the approved day."),
        ("Review the invoice", "Review the invoice using the corrected amount."),
    ]:
        store = MemoryStore()
        target = MemoryFragment(identity_id="mara", user_id="alice", session_id="old", content=prior)
        store.add(target)
        store.add(MemoryFragment(identity_id="mara", user_id="bob", session_id="old",
                                 content=query + " PRIVATE_CANARY"))
        kwargs = dict(identity=identity, memory_store=store, fact_store=facts,
                      query=query, session_id="new", user_id="alice")
        full = ContextComposer(max_tokens=100000).compose(**kwargs)
        compact = ContextComposer(max_tokens=100000, compact_context=True).compose(**kwargs)
        assert compact.source_ids == full.source_ids
        assert target.id in compact.source_ids["memory"]
        assert fact.fact_id in compact.source_ids["facts"]
        assert compact.memory_block == full.memory_block
        assert prior in compact.render()
        assert "PRIVATE_CANARY" not in compact.render()
        assert compact.identity_evolution_block.count("violet") == 1
        assert full.identity_evolution_block.count("violet") >= 2
        assert len(compact.render().encode()) < .6 * len(full.render().encode())


def test_compact_projection_does_not_truncate_records_or_directives():
    identity = IdentitySpec(id="mara", name="Mara", persona="Complete identity.")
    store = MemoryStore()
    record = MemoryFragment(identity_id="mara", user_id="alice", session_id="old",
                            content="Finish the report. " + "evidence " * 500)
    store.add(record)
    ctx = ContextComposer(max_tokens=32, compact_context=True).compose(
        identity=identity, memory_store=store, query="Finish the report",
        user_id="alice", session_id="new")
    assert record.content in ctx.memory_block
    assert record.id in ctx.source_ids["memory"]
    assert "never simulate tools" in ctx.runtime_directives_block
    assert "truncated" not in ctx.render()


def test_measurement_includes_unicode_user_and_tool_schema():
    base = measure_request("rules", "hello", {})
    bigger = measure_request("rules", "你好", {"tools": [{"name": "file", "description": "x"*100}]},
                             budget_bytes=base["initial_envelope_bytes"])
    assert bigger["user_utf8_bytes"] == 6
    assert bigger["initial_envelope_bytes"] > base["initial_envelope_bytes"]
    assert bigger["over_budget"]
    assert bigger["provider_tokens"] is None


class RecordingAdapter:
    model = "fixture-model"
    def __init__(self):
        self.calls = []
    def generate(self, context, user_input, identity, **kwargs):
        self.calls.append(context)
        return "fixture answer"


def test_compact_runtime_defers_before_adapter_on_overflow():
    adapter = RecordingAdapter()
    rt = IdentityRuntime(adapter=adapter, compact_context=True, max_initial_context_bytes=64)
    rt.prometheus = None
    rt.register(IdentitySpec(id="mara", name="Mara"))
    try:
        response = rt.process(InteractionRequest(identity_id="mara", user_input="Explain a ledger."))
        assert not adapter.calls
        p = response.metadata["generation_provenance"]
        assert p["context_measurement"]["over_budget"]
        assert not p["context_measurement"]["adapter_dispatched"]
        assert p["generation_mode"] == "unavailable"
        assert not p["memory_ids"] and not p["fact_ids"]
    finally:
        rt.shutdown()


def test_compact_runtime_dispatches_under_budget_and_records_measurement():
    adapter = RecordingAdapter()
    rt = IdentityRuntime(adapter=adapter, compact_context=True, max_initial_context_bytes=100000)
    rt.prometheus = None
    rt.register(IdentitySpec(id="mara", name="Mara"))
    try:
        response = rt.process(InteractionRequest(identity_id="mara", user_input="Explain a ledger."))
        assert adapter.calls
        metrics = response.metadata["generation_provenance"]["context_measurement"]
        assert metrics["adapter_dispatched"] and not metrics["over_budget"]
        assert metrics["system_utf8_bytes"] == len(adapter.calls[0].encode())
    finally:
        rt.shutdown()


def test_compact_prefers_current_conversation_and_relevant_history():
    from datetime import datetime, timedelta, timezone

    store = MemoryStore()
    now = datetime.now(timezone.utc)
    target = MemoryFragment(identity_id="mara", user_id="alice", session_id="old",
                            tags=["interaction"], content="Schedule the meeting on approved Tuesday.",
                            created_at=now-timedelta(days=2))
    store.add(target)
    for index in range(4):
        store.add(MemoryFragment(identity_id="mara", user_id="alice", session_id="other",
                                 tags=["interaction"], content=f"Unrelated weather archive {index} " + "rain "*100,
                                 created_at=now-timedelta(minutes=index+1)))
    current = MemoryFragment(identity_id="mara", user_id="alice", session_id="new",
                             tags=["interaction"], content="We are working on the calendar.",
                             created_at=now)
    store.add(current)
    kw = dict(identity=IdentitySpec(id="mara", name="Mara"), memory_store=store,
              user_id="alice", session_id="new", query="Schedule the meeting.")
    full = ContextComposer(max_tokens=100000).compose(**kw)
    compact = ContextComposer(max_tokens=100000, compact_context=True).compose(**kw)
    # Both profiles now retrieve instead of materializing unrelated history, so
    # an irrelevant prior conversation must not crowd either one.
    assert "Unrelated weather archive" not in full.memory_block
    assert "Unrelated weather archive" not in compact.memory_block
    assert target.content in full.memory_block
    assert target.content in compact.memory_block and current.content in compact.memory_block
    assert target.id in compact.source_ids["memory"]
    assert current.id in compact.source_ids["recent"]


def test_compact_follows_visible_links_without_merging_distinct_events():
    store = MemoryStore()
    first = MemoryFragment(id="source-one", identity_id="mara", user_id="alice",
                           session_id="old", content="2025 was approved.")
    second = MemoryFragment(id="source-two", identity_id="mara", user_id="alice",
                            session_id="old", content="2025 was approved.")
    foreign = MemoryFragment(id="foreign", identity_id="mara", user_id="bob",
                             session_id="old", content="PRIVATE_CANARY")
    other = MemoryFragment(id="other-identity", identity_id="other", user_id="alice",
                           session_id="old", content="OTHER_CANARY")
    record = MemoryFragment(id="task", identity_id="mara", user_id="alice",
                            session_id="old", content="Finish the report from the linked approvals.",
                            related_memory_ids=[first.id, second.id, foreign.id, other.id, "missing", first.id])
    for item in (first, second, foreign, other, record):
        store.add(item)
    ctx = ContextComposer(max_tokens=100000, compact_context=True).compose(
        identity=IdentitySpec(id="mara", name="Mara"), memory_store=store,
        user_id="alice", session_id="new", query="Finish the report.")
    assert record.id in ctx.source_ids["memory"]
    assert first.id in ctx.source_ids["memory"] and second.id in ctx.source_ids["memory"]
    assert ctx.memory_block.count("2025 was approved.") == 2
    assert "PRIVATE_CANARY" not in ctx.render() and "OTHER_CANARY" not in ctx.render()
    assert "foreign" not in ctx.source_ids["memory"]
    assert "missing" not in ctx.source_ids["memory"]


def test_compact_retains_recent_turn_for_elliptical_new_session():
    store = MemoryStore()
    previous = MemoryFragment(identity_id="mara", user_id="alice", session_id="old",
                              tags=["interaction"], content="We were arranging tomorrow's visit.")
    store.add(previous)
    ctx = ContextComposer(max_tokens=100000, compact_context=True).compose(
        identity=IdentitySpec(id="mara", name="Mara"), memory_store=store,
        user_id="alice", session_id="new", query="Continue.")
    assert previous.id in ctx.source_ids["recent"]


def test_compact_does_not_expand_links_without_explicit_user_scope():
    store = MemoryStore()
    source = MemoryFragment(id="source", identity_id="mara", user_id="alice",
                            session_id="old", content="Hidden linked detail.")
    task = MemoryFragment(id="task", identity_id="mara", user_id="alice",
                          session_id="old", content="Finish the report.",
                          related_memory_ids=[source.id])
    store.add(source)
    store.add(task)
    ctx = ContextComposer(max_tokens=100000, compact_context=True).compose(
        identity=IdentitySpec(id="mara", name="Mara"), memory_store=store,
        session_id="new", query="Finish the report.")
    assert task.id in ctx.source_ids["memory"]
    assert source.id not in ctx.source_ids["memory"]
