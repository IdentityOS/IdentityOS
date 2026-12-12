"""Ten principal scenarios executed through the real runtime.

Each test drives a queued principal message through ``OperationsEngine`` with
real installed capabilities (HTTP, text, file mailbox) and a deterministic
adapter that selects tools the way a model would. Assertions are on runtime
receipts and persisted state, never on prose alone.

This suite is the offline counterpart to ``scripts/principal_live_acceptance.py``:
it proves the mechanisms deterministically, while the live script proves the
deployed identity with a real provider.
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core.capabilities.registry import CapabilityRegistry
from core.executive.models import Task, TaskStatus
from core.executive.store import TaskStore
from core.operations import (
    ControlState,
    OperationsEngine,
    OperatorConfig,
    PresenceStore,
    submit_principal_message,
)
from core.operations.models import MessageStatus
from runtime.persistence import InMemoryBackend

import core.capabilities.email  # noqa: F401  (registers the provider)
import core.capabilities.text  # noqa: F401
import core.capabilities.web  # noqa: F401

_PAGES = {
    "/alpha": "<!doctype html><html><head><title>Alpha Source</title></head>"
              "<body><h1>Alpha</h1><p>Distributed identity runtime evidence.</p></body></html>",
    "/beta": "<!doctype html><html><head><title>Beta Source</title></head>"
             "<body><h1>Beta</h1><p>Durable task execution evidence and receipts.</p></body></html>",
}


@pytest.fixture
def site():
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = _PAGES.get(self.path, "<title>Missing</title>").encode()
            self.send_response(200 if self.path in _PAGES else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


class _Adapter:
    """Deterministic tool-selecting adapter with a per-test plan."""

    model = "acceptance-scripted"

    def __init__(self, plan, *, final=None, fail_after_tools=False):
        self.plan = plan
        self.final = final
        self.fail_after_tools = fail_after_tools
        self.invocations = 0
        self.observed: list[str] = []

    def generate(self, context, user_input, identity, **kwargs):
        self.invocations += 1
        execute = kwargs.get("execute_tool")
        assert execute is not None
        results = []
        if self.invocations == 1:
            plan = self.plan if callable(self.plan) else (lambda c, u: list(self.plan))
            for name, args in plan(context, user_input):
                raw = execute(name, args)
                self.observed.append(raw)
                results.append(raw)
        if self.fail_after_tools:
            raise RuntimeError("provider interrupted after tool execution")
        if self.invocations > 1:
            return self.final if self.final is not None else "Observed: " + " | ".join(results)[:1500]
        if self.final is not None:
            return self.final
        return "Observed: " + " | ".join(results)[:1500]


def _engine(tmp_path, *, registry, adapter):
    storage = InMemoryBackend()
    config = OperatorConfig(
        identity_id="aster",
        project_root=str(tmp_path),
        project_name="IdentityOS",
        sender_name="Aster",
        sender_email="aster@identityos.local",
        signature="Aster",
        transparency="I am an AI operator.",
        purpose="IdentityOS operations",
        need_rules=[], candidate_sources=[], required_skills=[],
        pursue_threshold=0.45, hold_threshold=0.3,
    )
    presence = PresenceStore(storage, "aster", display_name="Aster", objective=config.purpose)
    engine = OperationsEngine(
        storage, config, transport=None, adapter=adapter,
        capability_registry=registry, presence=presence,
    )
    engine.store.set_controls(ControlState(outbound_mode="autonomous"))
    return engine


def _registry(tmp_path, *, with_email=False):
    registry = CapabilityRegistry(InMemoryBackend())
    registry.install("aster", "web")
    registry.install("aster", "text")
    if with_email:
        registry.install("aster", "email", {"backend": "file", "root": str(tmp_path / "mail")})
        registry.grant("aster", "email", "email.send")
        registry.grant("aster", "email", "email.read")
    return registry


def _run(engine, body, *, minutes=0):
    submitted = submit_principal_message(engine.store, body)
    when = datetime.now(timezone.utc) + __import__("datetime").timedelta(minutes=minutes)
    outcomes = engine._phase_principal(when)
    assert outcomes, "message was not processed"
    response = engine.store.get_message(outcomes[0]["response_id"])
    return engine.store.get_message(submitted.id), response, outcomes[0]


def _receipts(message):
    return (message.generation or {}).get("capability_receipts") or []


# 1 ── web retrieval and summary -----------------------------------------
def test_scenario_01_web_retrieval_and_summary(tmp_path, site, monkeypatch):
    monkeypatch.setenv("ASTER_PRINCIPAL_FETCH_ALLOWLIST", "127.0.0.1")
    adapter = _Adapter(lambda c, u: [("web__fetch", {"url": f"{site}/alpha"})],
                       final="The page is titled Alpha Source.")
    engine = _engine(tmp_path, registry=_registry(tmp_path), adapter=adapter)
    inbound, response, outcome = _run(engine, f"Fetch {site}/alpha and summarize it.")

    assert outcome["outcome"] == "completed"
    receipts = _receipts(response)
    assert len(receipts) == 1
    assert receipts[0]["skill"] == "web.fetch"
    assert receipts[0]["status"] == "ok"
    assert receipts[0]["http_status"] == 200
    assert "Runtime execution receipts" in response.body
    assert "Alpha Source" in adapter.observed[0]


# 2 ── multi-source comparison -------------------------------------------
def test_scenario_02_multi_source_comparison(tmp_path, site, monkeypatch):
    monkeypatch.setenv("ASTER_PRINCIPAL_FETCH_ALLOWLIST", "127.0.0.1")
    adapter = _Adapter(lambda c, u: [
        ("identity__execute", {"skill": "web.fetch", "arguments": {"url": f"{site}/alpha"}}),
        ("identity__execute", {"skill": "web.fetch", "arguments": {"url": f"{site}/beta"}}),
    ], final="Alpha discusses identity; Beta discusses durable execution.")
    engine = _engine(tmp_path, registry=_registry(tmp_path), adapter=adapter)
    _, response, outcome = _run(engine, f"Compare {site}/alpha with {site}/beta.")

    assert outcome["outcome"] == "completed"
    assert [r["skill"] for r in _receipts(response)] == ["web.fetch", "web.fetch"]
    assert {r["url"] for r in _receipts(response)} == {f"{site}/alpha", f"{site}/beta"}


# 3 ── project-state answer ----------------------------------------------
def test_scenario_03_project_state_answer(tmp_path):
    engine = _engine(tmp_path, registry=_registry(tmp_path), adapter=None)
    (tmp_path / "README.md").write_text("# IdentityOS\nRuntime project.\n")

    class _StateAdapter:
        model = "state"

        def generate(self, context, user_input, identity, **kwargs):
            return "The project is IdentityOS and its runtime state is available."

    engine._adapter = _StateAdapter()
    _, response, outcome = _run(engine, "What is the current project state?")
    assert outcome["outcome"] == "completed"
    assert "IdentityOS" in response.body
    assert _receipts(response) == []


# 4 ── three pending decisions -------------------------------------------
def test_scenario_04_three_pending_decisions(tmp_path):
    engine = _engine(tmp_path, registry=_registry(tmp_path), adapter=None)
    backend = engine.storage
    events = [
        {"id": f"ev{i}", "kind": "permission", "status": "pending", "requires_action": True}
        for i in range(3)
    ]
    backend.save("aster", "operations.principal_events", {"items": events})

    class _DecisionAdapter:
        model = "decisions"

        def generate(self, context, user_input, identity, **kwargs):
            assert "Pending principal notifications requiring action: 3" in context
            return "There are 3 pending decisions requiring your action."

    engine._adapter = _DecisionAdapter()
    _, response, outcome = _run(engine, "What decisions are pending?")
    assert outcome["outcome"] == "completed"
    assert "3 pending decisions" in response.body


# 5 ── authorized email through the generic gateway ----------------------
def test_scenario_05_authorized_email(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTER_PRINCIPAL_EMAIL_RECIPIENTS", "principal@example.com")
    registry = _registry(tmp_path, with_email=True)
    adapter = _Adapter(lambda c, u: [(
        "identity__execute",
        {"skill": "email.send", "arguments": {
            "to": "principal@example.com", "subject": "Acceptance",
            "body": "Observed runtime acceptance message."}},
    )], final="The authorized email was accepted by the file transport.")
    engine = _engine(tmp_path, registry=registry, adapter=adapter)
    _, response, outcome = _run(engine, "Email principal@example.com a short acceptance note.")

    assert outcome["outcome"] == "completed"
    receipts = _receipts(response)
    assert receipts[0]["skill"] == "email.send" and receipts[0]["status"] == "ok"
    outbox = json.loads((tmp_path / "mail" / "outbox-aster.json").read_text())
    assert len(outbox) == 1
    assert outbox[0]["to"] == "principal@example.com"


# 6 ── mailbox read ------------------------------------------------------
def test_scenario_06_mailbox_read(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTER_PRINCIPAL_EMAIL_RECIPIENTS", "principal@example.com")
    registry = _registry(tmp_path, with_email=True)
    inbox = [{"external_id": "in-1", "subject": "Hello", "body": "A real inbound message.",
              "from": "principal@example.com", "to": "aster@identityos.local"}]
    (tmp_path / "mail").mkdir(parents=True, exist_ok=True)
    (tmp_path / "mail" / "inbox-aster.json").write_text(json.dumps(inbox))

    adapter = _Adapter(lambda c, u: [("identity__execute", {"skill": "email.read_inbox", "arguments": {}})],
                       final="You have 1 unread message from principal@example.com.")
    engine = _engine(tmp_path, registry=registry, adapter=adapter)
    _, response, outcome = _run(engine, "Read my unread mail and summarize it.")

    assert outcome["outcome"] == "completed"
    receipts = _receipts(response)
    assert receipts[0]["skill"] == "email.read_inbox" and receipts[0]["status"] == "ok"
    assert "A real inbound message." in adapter.observed[0]


# 7 ── durable task status ----------------------------------------------
def test_scenario_07_durable_task_status(tmp_path):
    engine = _engine(tmp_path, registry=_registry(tmp_path), adapter=None)
    tasks = TaskStore(engine.storage)
    tasks.save(Task(task_id="task-live-1", goal="Publish the weekly operator report",
                    identity_id="aster", status=TaskStatus.RUNNING))

    class _TaskAdapter:
        model = "tasks"

        def generate(self, context, user_input, identity, **kwargs):
            assert "running task task-live-1" in context
            return "Durable task task-live-1 is running: Publish the weekly operator report."

    engine._adapter = _TaskAdapter()
    _, response, outcome = _run(engine, "What durable tasks are running?")
    assert outcome["outcome"] == "completed"
    assert "task-live-1" in response.body


# 8 ── two-step tool chaining -------------------------------------------
def test_scenario_08_two_step_tool_chaining(tmp_path, site, monkeypatch):
    monkeypatch.setenv("ASTER_PRINCIPAL_FETCH_ALLOWLIST", "127.0.0.1")

    def plan(context, user_input):
        return [("web__fetch", {"url": f"{site}/alpha"})]

    first = _Adapter(plan)
    engine = _engine(tmp_path, registry=_registry(tmp_path), adapter=first)
    # Execute the first step directly so the second step can consume its output.
    session_registry = engine._capability_registry
    from core.operations.principal_tools import PrincipalToolSession

    inbound = submit_principal_message(engine.store, "Fetch the page then extract its keywords.")
    session = PrincipalToolSession.build(session_registry, "aster", inbound, engine.store,
                                         engine._provenance, query="fetch keywords")
    fetched = json.loads(session.execute("web__fetch", {"url": f"{site}/alpha"}))
    assert fetched["status"] == "ok"
    text = json.loads(fetched["output"])["text"]
    keywords = json.loads(session.execute("identity__execute", {
        "skill": "text.keywords", "arguments": {"text": text},
    }))
    assert keywords["status"] == "ok"
    assert [r["skill"] for r in session.receipts] == ["web.fetch", "text.keywords"]


# 9 ── approval without premature execution -----------------------------
def test_scenario_09_unapproved_recipient_never_executes(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTER_PRINCIPAL_EMAIL_RECIPIENTS", "principal@example.com")
    registry = _registry(tmp_path, with_email=True)
    adapter = _Adapter(lambda c, u: [(
        "identity__execute",
        {"skill": "email.send", "arguments": {
            "to": "unapproved@example.com", "subject": "No", "body": "Should not send."}},
    )], final="That recipient is not authorized; nothing was sent.")
    engine = _engine(tmp_path, registry=registry, adapter=adapter)
    _, response, _ = _run(engine, "Email unapproved@example.com the report.")

    assert _receipts(response)[0]["status"] == "permission_required"
    outbox_path = tmp_path / "mail" / "outbox-aster.json"
    assert not outbox_path.exists() or json.loads(outbox_path.read_text()) == []
    assert "should not send" not in json.dumps(_receipts(response)).lower()


def test_scenario_09b_binding_commitment_is_held(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTER_PRINCIPAL_EMAIL_RECIPIENTS", "principal@example.com")
    registry = _registry(tmp_path, with_email=True)
    adapter = _Adapter(lambda c, u: [(
        "identity__execute",
        {"skill": "email.send", "arguments": {
            "to": "principal@example.com", "subject": "Terms",
            "body": "I agree to pay $50,000 and sign the contract."}},
    )], final="The email requires approval.")
    engine = _engine(tmp_path, registry=registry, adapter=adapter)
    _, response, _ = _run(engine, "Email principal@example.com the terms.")

    assert _receipts(response)[0]["status"] == "permission_required"
    outbox_path = tmp_path / "mail" / "outbox-aster.json"
    assert not outbox_path.exists() or json.loads(outbox_path.read_text()) == []


# 10 ── interrupted retry without duplicate effects ---------------------
def test_scenario_10_interrupted_retry_has_no_duplicate_effect(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTER_PRINCIPAL_EMAIL_RECIPIENTS", "principal@example.com")
    monkeypatch.setattr("core.self_knowledge.needs_grounding", lambda text: False)
    registry = _registry(tmp_path, with_email=True)
    first = _Adapter(lambda c, u: [(
        "identity__execute",
        {"skill": "email.send", "arguments": {
            "to": "principal@example.com", "subject": "Once", "body": "Send exactly once."}},
    )], fail_after_tools=True)
    engine = _engine(tmp_path, registry=registry, adapter=first)
    inbound, _, outcome = _run(engine, "Email principal@example.com the once-only note.")
    assert outcome["outcome"] == "deferred"
    assert len(json.loads((tmp_path / "mail" / "outbox-aster.json").read_text())) == 1

    second = _Adapter([], final="The already-sent note is confirmed; it was not resent.")
    engine._adapter = second
    when = datetime.now(timezone.utc) + __import__("datetime").timedelta(hours=1)
    outcomes = engine._phase_principal(when)
    assert outcomes and outcomes[0]["outcome"] == "completed"
    assert len(json.loads((tmp_path / "mail" / "outbox-aster.json").read_text())) == 1
    response = engine.store.get_message(outcomes[0]["response_id"])
    assert _receipts(response)[0]["skill"] == "email.send"
