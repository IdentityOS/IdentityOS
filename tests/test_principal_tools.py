"""Generic, model-directed principal tool execution.

The model proposes; the runtime authorizes, executes, observes, and records.
These tests exercise the gateway directly and through the operations engine.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from core.capabilities.base import Skill, object_schema
from core.capabilities.result import CapabilityResult
from core.operations import (
    ControlState,
    OperationsEngine,
    OperatorConfig,
    PresenceStore,
    submit_principal_message,
)
from core.operations.models import MessageStatus
from core.operations.principal_tools import PrincipalToolSession, email_recipient_allowlist
from runtime.persistence import InMemoryBackend


class _Registry:
    """Authorized registry stand-in with observable executions."""

    def __init__(self, *, effects=None, results=None):
        self.calls: list[tuple[str, dict]] = []
        self.effects = effects or {
            "web.fetch": "read",
            "web.search": "read",
            "text.stats": "read",
            "email.send": "write",
            "command.exec": "execute",
        }
        self.results = results or {}

    def _skills(self):
        return [
            Skill(
                name=name,
                description=f"{name} test skill",
                permission="public",
                effect=effect,
                input_schema=object_schema({"url": {"type": "string"}, "query": {"type": "string"},
                                            "text": {"type": "string"}, "to": {"type": "string"},
                                            "subject": {"type": "string"}, "body": {"type": "string"}}),
            )
            for name, effect in self.effects.items()
        ]

    def tool_catalog(self, identity_id, *, query=None, limit=None):
        skills = self._skills()
        if limit is not None:
            if query:
                words = set(query.lower().split())
                skills.sort(key=lambda s: -len(words & set(s.description.lower().split())))
            skills = skills[:limit]
        defs, mapping = [], {}
        for skill in skills:
            safe = skill.name.replace(".", "__")
            defs.append(skill.tool_definition(name=safe))
            mapping[safe] = skill.name
        return defs, mapping

    def get_skill(self, identity_id, skill_name):
        return next((s for s in self._skills() if s.name == skill_name), None)

    def call(self, identity_id, skill_name, **params):
        self.calls.append((skill_name, params))
        data = self.results.get(skill_name, {"ok": True, "skill": skill_name, "params": params})
        return CapabilityResult.from_data(skill_name.split(".")[0], skill_name, data)


class _ToolAdapter:
    """Calls a fixed sequence of tools, then answers from their output."""

    model = "scripted-tools"

    def __init__(self, calls, *, fail_after_tools=False, final="Done."):
        self.calls = list(calls)
        self.fail_after_tools = fail_after_tools
        self.final = final
        self.invocations = 0
        self.observed: list[str] = []

    def generate(self, context, user_input, identity, **kwargs):
        self.invocations += 1
        execute = kwargs.get("execute_tool")
        assert kwargs.get("tools"), "principal turns must offer the authorized tool catalog"
        if self.invocations == 1:
            for name, args in self.calls:
                self.observed.append(execute(name, args))
            if self.fail_after_tools:
                raise RuntimeError("provider dropped after tool execution")
            return self.final
        return self.final


def _engine(tmp_path, *, registry=None, adapter=None):
    storage = InMemoryBackend()
    config = OperatorConfig(
        identity_id="aster",
        project_root=str(tmp_path),
        project_name="IdentityOS",
        sender_name="Aster",
        sender_email="aster@identityos.local",
        signature="Aster",
        transparency="I am an AI operator.",
        purpose="IdentityOS outreach",
        need_rules=[],
        candidate_sources=[],
        required_skills=[],
        pursue_threshold=0.45,
        hold_threshold=0.3,
    )
    presence = PresenceStore(storage, "aster", display_name="Aster", objective=config.purpose)
    engine = OperationsEngine(
        storage, config, transport=None, adapter=adapter,
        capability_registry=registry, presence=presence,
    )
    engine.store.set_controls(ControlState(outbound_mode="autonomous"))
    return engine


def _session(engine, body="Read https://example.com/"):
    inbound = submit_principal_message(engine.store, body)
    return PrincipalToolSession.build(
        engine._capability_registry, "aster", inbound, engine.store,
        engine._provenance, query=body,
    )


def test_catalog_offers_reads_and_meta_but_not_execute_or_unapproved_writes():
    registry = _Registry()
    engine = _engine("/tmp", registry=registry)
    session = _session(engine)
    names = {item["function"]["name"] for item in session.definitions}
    assert "web__fetch" in names
    assert "identity__execute" in names
    assert "command__exec" not in names
    meta = next(item for item in session.definitions if item["function"]["name"] == "identity__execute")
    enum = meta["function"]["parameters"]["properties"]["skill"]["enum"]
    assert "web.fetch" in enum
    assert "email.send" in enum
    assert "command.exec" not in enum


def test_execute_records_a_durable_receipt_and_reuses_it():
    import hashlib

    registry = _Registry()
    engine = _engine("/tmp", registry=registry)
    session = _session(engine)

    first = json.loads(session.execute("web__fetch", {"url": "https://example.com"}))
    assert first["status"] == "ok" and first["executed"] is True
    assert len(registry.calls) == 1

    second = json.loads(session.execute("web__fetch", {"url": "https://example.com"}))
    assert second["reused"] is True
    assert len(registry.calls) == 1

    saved = engine.store.get_message(session.inbound.id)
    assert saved.generation["capability_receipts"][0]["skill"] == "web.fetch"
    receipt = saved.generation["capability_receipts"][0]
    assert receipt["output_sha256"] == hashlib.sha256(receipt["output_excerpt"].encode()).hexdigest()


def test_web_result_points_at_authorized_text_transforms(monkeypatch):
    monkeypatch.setenv("ASTER_PRINCIPAL_FETCH_ALLOWLIST", "example.com")
    registry = _Registry()
    engine = _engine("/tmp", registry=registry)
    session = _session(engine)
    result = json.loads(session.execute("web__fetch", {"url": "https://example.com"}))
    assert result["next_step"].startswith("If the instruction asks to transform")
    assert "text.stats" in result["next_step"]


def test_fetch_outside_allowlist_is_denied_without_calling_the_capability(monkeypatch):
    monkeypatch.setenv("ASTER_PRINCIPAL_FETCH_ALLOWLIST", "example.com")
    registry = _Registry()
    engine = _engine("/tmp", registry=registry)
    session = _session(engine)

    result = json.loads(session.execute("web__fetch", {"url": "https://evil.example/private"}))
    assert result["status"] == "permission_required"
    assert result["executed"] is False
    assert registry.calls == []


def test_email_requires_an_explicit_recipient_allowlist(monkeypatch):
    monkeypatch.delenv("ASTER_PRINCIPAL_EMAIL_RECIPIENTS", raising=False)
    monkeypatch.setenv("ASTER_TEST_RECIPIENT", "principal@example.com")
    assert email_recipient_allowlist() == ("principal@example.com",)

    registry = _Registry()
    engine = _engine("/tmp", registry=registry)
    session = _session(engine)
    denied = json.loads(session.execute(
        "identity__execute",
        {"skill": "email.send", "arguments": {"to": "other@example.com", "body": "hi"}},
    ))
    assert denied["status"] == "permission_required"
    assert registry.calls == []

    allowed = json.loads(session.execute(
        "identity__execute",
        {"skill": "email.send", "arguments": {"to": "principal@example.com", "body": "hi"}},
    ))
    assert allowed["status"] == "ok"
    assert registry.calls[0][0] == "email.send"


def test_email_without_allowlist_is_unavailable_not_unrestricted(monkeypatch):
    monkeypatch.delenv("ASTER_PRINCIPAL_EMAIL_RECIPIENTS", raising=False)
    monkeypatch.delenv("ASTER_TEST_RECIPIENT", raising=False)
    registry = _Registry()
    engine = _engine("/tmp", registry=registry)
    session = _session(engine)
    denied = json.loads(session.execute(
        "identity__execute",
        {"skill": "email.send", "arguments": {"to": "anyone@example.com", "body": "hi"}},
    ))
    assert denied["status"] == "permission_required"
    assert registry.calls == []


def test_unbacked_action_claim_is_replaced_with_non_execution():
    registry = _Registry()
    engine = _engine("/tmp", registry=registry)
    session = _session(engine)
    text = "I fetched the page and sent the summary."
    scrubbed = session.scrub_unbacked_claims(text)
    assert "did not complete that action" in scrubbed
    assert "Nothing was sent, fetched, posted, or changed" in scrubbed


def test_backed_action_claim_survives():
    registry = _Registry()
    engine = _engine("/tmp", registry=registry)
    session = _session(engine)
    session.execute("web__fetch", {"url": "https://example.com"})
    text = "I fetched the page; the title is Example Domain."
    assert session.scrub_unbacked_claims(text) == text


def test_engine_offers_tools_and_attaches_observed_receipt(monkeypatch):
    monkeypatch.setenv("ASTER_PRINCIPAL_FETCH_ALLOWLIST", "example.com")
    registry = _Registry(results={
        "web.fetch": {"url": "https://example.com", "status": 200,
                      "content_type": "text/html", "title": "Example Domain",
                      "sha256": "a" * 64, "text": "Example Domain"},
    })
    adapter = _ToolAdapter([("web__fetch", {"url": "https://example.com"})],
                            final="The page title is Example Domain.")
    engine = _engine("/tmp", registry=registry, adapter=adapter)
    submit_principal_message(engine.store, "Fetch https://example.com/ and tell me the title.")
    outcomes = engine._phase_principal(datetime.now(timezone.utc))

    assert outcomes[0]["outcome"] == "completed"
    assert registry.calls == [("web.fetch", {"url": "https://example.com"})]
    response = engine.store.get_message(outcomes[0]["response_id"])
    assert "Runtime execution receipts" in response.body
    assert "web.fetch [ok]" in response.body
    assert response.generation["tool_calls"] == 1
    assert response.generation["capability_receipts"][0]["skill"] == "web.fetch"


def test_deferred_retry_reuses_a_prior_tool_receipt(monkeypatch):
    monkeypatch.setenv("ASTER_PRINCIPAL_FETCH_ALLOWLIST", "example.com")
    registry = _Registry(results={
        "web.fetch": {"url": "https://example.com", "status": 200,
                      "content_type": "text/html", "title": "Example Domain",
                      "sha256": "b" * 64, "text": "Example Domain"},
    })
    first = _ToolAdapter([("web__fetch", {"url": "https://example.com"})], fail_after_tools=True)
    engine = _engine("/tmp", registry=registry, adapter=first)
    submitted = submit_principal_message(engine.store, "Fetch https://example.com/")
    first_out = engine._phase_principal(datetime.now(timezone.utc))
    assert first_out[0]["outcome"] == "deferred"
    assert len(registry.calls) == 1
    saved = engine.store.get_message(submitted.id)
    assert saved.status is MessageStatus.DEFERRED
    assert saved.generation["capability_receipts"][0]["skill"] == "web.fetch"

    second = _ToolAdapter([], final="The earlier fetch already returned Example Domain.")
    engine._adapter = second
    later = datetime.now(timezone.utc) + __import__("datetime").timedelta(hours=1)
    second_out = engine._phase_principal(later)
    assert second_out[0]["outcome"] == "completed"
    assert len(registry.calls) == 1  # not re-executed


def test_no_registry_keeps_the_single_fetch_fallback(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTER_PRINCIPAL_FETCH_ALLOWLIST", "example.com")

    class _PlainAdapter:
        model = "plain"

        def __init__(self):
            self.invocations = 0

        def generate(self, context, user_input, identity, **kwargs):
            self.invocations += 1
            assert "tools" not in kwargs
            return "The runtime could not retrieve the page."

    adapter = _PlainAdapter()
    engine = _engine(tmp_path, registry=None, adapter=adapter)
    submit_principal_message(engine.store, "Fetch https://example.com/")
    outcomes = engine._phase_principal(datetime.now(timezone.utc))
    assert outcomes[0]["outcome"] == "failed"
    response = engine.store.get_message(outcomes[0]["response_id"])
    assert "Fetch failed" in response.body
    assert adapter.invocations == 0
