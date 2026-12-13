"""Durable principal work: reminders, watches, forwarding, acceptance.

These tests assert only on runtime-observed state: persisted tasks, transport
records, notification ids, and acceptance results. They never treat a reply's
prose as proof that an effect happened.
"""

from __future__ import annotations

import base64
import hashlib
from datetime import datetime, timedelta, timezone

import pytest

from core.capabilities.email.backends import FileMailboxBackend
from core.capabilities.registry import CapabilityRegistry
from core.executive.engine import ExecutiveRuntime
from core.executive.models import Task, TaskStatus, TaskStep
from core.operations import (
    ControlState,
    OperationsEngine,
    OperatorConfig,
    PresenceStore,
    submit_principal_message,
)
from core.operations.models import MessageStatus
from core.operations.principal_work import (
    execute_email_step,
    parse_when,
    plan,
)
from runtime.persistence import InMemoryBackend, JSONFileBackend

import core.capabilities.email  # noqa: F401


def _config(tmp_path):
    return OperatorConfig(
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


def _registry(tmp_path):
    registry = CapabilityRegistry(InMemoryBackend())
    registry.install("aster", "email", {
        "backend": "file", "root": str(tmp_path / "mail"), "mailbox": "aster",
    })
    registry.grant("aster", "email", "email.send")
    registry.grant("aster", "email", "email.read")
    return registry


def _engine(storage, tmp_path, registry):
    presence = PresenceStore(storage, "aster", display_name="Aster", objective="ops")
    engine = OperationsEngine(
        storage, _config(tmp_path), transport=None, adapter=None,
        capability_registry=registry, presence=presence,
    )
    engine.store.set_controls(ControlState(outbound_mode="autonomous"))
    return engine


def _submit(engine, body):
    return submit_principal_message(engine.store, body, thread_id="thread-durable")


def _attachment(name="report.txt", data=b"exact attachment bytes"):
    return {
        "filename": name,
        "content_type": "text/plain",
        "size": len(data),
        "sha256": hashlib.sha256(data).hexdigest(),
        "content_base64": base64.b64encode(data).decode("ascii"),
    }


def test_parse_when_relative_and_clock():
    now = datetime(2026, 12, 4, 12, 0, tzinfo=timezone.utc)
    assert parse_when("in 10 minutes", now=now) == (now + timedelta(minutes=10)).timestamp()
    tomorrow = parse_when("tomorrow at 9am", now=now, tz_name="UTC")
    assert datetime.fromtimestamp(tomorrow, timezone.utc) == datetime(
        2026, 12, 5, 9, 0, tzinfo=timezone.utc)
    later = parse_when("at 5pm", now=now, tz_name="UTC")
    assert datetime.fromtimestamp(later, timezone.utc) == datetime(
        2026, 12, 4, 17, 0, tzinfo=timezone.utc)


def test_reminder_registers_durable_trigger_and_fires_once(tmp_path):
    storage = InMemoryBackend()
    engine = _engine(storage, tmp_path, _registry(tmp_path))
    inbound = _submit(engine, "Remind me to check the build in 10 minutes.")

    outcome = engine._phase_principal(datetime.now(timezone.utc))[0]
    response = engine.store.get_message(outcome["response_id"])
    assert outcome["outcome"] == "completed"
    assert outcome["task_id"]
    assert "Registered task" in response.body
    assert "not a claim that it already ran" in response.body.lower() or "has not fired" in response.body.lower()

    executive = engine._executive()
    task = executive.require("aster", outcome["task_id"])
    assert task.status is TaskStatus.QUEUED
    assert task.not_before is not None
    assert task.trigger.get("type") == "time"
    assert not engine.store.list_notifications()

    # Before the due time the task must not run.
    engine._advance_due_work()
    assert executive.require("aster", task.task_id).status is TaskStatus.QUEUED

    executive._clock = lambda: float(task.not_before) + 1
    engine._advance_due_work()
    fired = executive.require("aster", task.task_id)
    assert fired.status is TaskStatus.COMPLETED
    notes = [n for n in engine.store.list_notifications()
             if n.refs.get("task_id") == task.task_id]
    assert len(notes) == 1
    assert "check the build" in notes[0].summary

    # Re-running the loop does not deliver the reminder twice.
    engine._advance_due_work()
    notes = [n for n in engine.store.list_notifications()
             if n.refs.get("task_id") == task.task_id]
    assert len(notes) == 1


def test_reminder_survives_process_restart(tmp_path):
    root = str(tmp_path / "store")
    first = _engine(JSONFileBackend(root_dir=root), tmp_path, _registry(tmp_path))
    inbound = _submit(first, "Remind me to publish the report in 20 minutes.")
    outcome = first._phase_principal(datetime.now(timezone.utc))[0]
    task_id = outcome["task_id"]
    task = first._executive().require("aster", task_id)
    due = float(task.not_before)

    # A fresh process re-loads the same store and identity state.
    restarted = _engine(JSONFileBackend(root_dir=root), tmp_path, _registry(tmp_path))
    recovered = restarted._executive().require("aster", task_id)
    assert recovered.status is TaskStatus.QUEUED
    assert float(recovered.not_before) == pytest.approx(due)
    assert recovered.trigger.get("fired") in (None, False)

    restarted._executive()._clock = lambda: due + 1
    restarted._advance_due_work()
    assert restarted._executive().require("aster", task_id).status is TaskStatus.COMPLETED
    notes = [n for n in restarted.store.list_notifications()
             if n.refs.get("task_id") == task_id]
    assert len(notes) == 1


def test_forward_preserves_attachment_bytes_and_digest(tmp_path):
    registry = _registry(tmp_path)
    mailbox = FileMailboxBackend(str(tmp_path / "mail"), mailbox="aster")
    attachment = _attachment()
    mailbox.deliver({
        "external_id": "<incident-1@example.org>",
        "thread_id": "incident-thread",
        "from": "ken@example.org",
        "subject": "Operating Systems incident",
        "body": "The Operating Systems host failed. Attached is the report.",
        "raw_body": "The Operating Systems host failed. Attached is the report.",
        "attachments": [attachment],
    })
    engine = _engine(InMemoryBackend(), tmp_path, registry)
    _submit(engine, "Forward the email from Ken about Operating Systems to ops@example.org with the attachment.")

    outcome = engine._phase_principal(datetime.now(timezone.utc))[0]
    assert outcome["outcome"] == "completed"
    task = engine._executive().require("aster", outcome["task_id"])
    assert task.status is TaskStatus.COMPLETED
    assert task.completion_result["acceptance"]
    assert all(c["ok"] for c in task.completion_result["acceptance"])

    sent = mailbox.outbox()
    assert len(sent) == 1
    assert sent[0]["to"] == "ops@example.org"
    assert sent[0]["attachments"][0]["sha256"] == attachment["sha256"]
    assert base64.b64decode(sent[0]["attachments"][0]["content_base64"]) == base64.b64decode(
        attachment["content_base64"])
    response = engine.store.get_message(outcome["response_id"])
    assert outcome["task_id"] in response.body
    assert sent[0]["external_id"] in response.body


def test_forward_without_match_fails_honestly_and_never_fakes_completion(tmp_path):
    registry = _registry(tmp_path)
    engines_storage = InMemoryBackend()
    engine = _engine(engines_storage, tmp_path, registry)
    _submit(engine, "Forward the email from Ken about Operating Systems to ops@example.org with the attachment.")

    outcome = engine._phase_principal(datetime.now(timezone.utc))[0]
    assert outcome["outcome"] == MessageStatus.FAILED.value
    task = engine._executive().require("aster", outcome["task_id"])
    assert task.status is TaskStatus.FAILED
    assert "no inbound message matched" in (task.error or "")
    response = engine.store.get_message(outcome["response_id"])
    assert "did not complete" in response.body.lower()
    assert FileMailboxBackend(str(tmp_path / "mail"), mailbox="aster").outbox() == []


def file_count(path):
    return len(list(path.glob("*.json"))) if path.exists() else 0


def test_acceptance_criteria_prevent_false_completion(tmp_path):
    executive = ExecutiveRuntime(storage=InMemoryBackend(), capability_registry=_registry(tmp_path))
    task = executive.start_task(
        goal="unproven work",
        identity_id="aster",
        steps=[{"action": "notify_principal", "step_id": "notify",
                "description": "Notify",
                "params": {"summary": "hello"}}],
        acceptance=[{"step": "notify", "path": "delivered", "equals": True},
                    {"step": "missing_step", "path": "anything", "equals": True}],
        autostart=False,
    )
    # Runtime has no notify channel in this bare engine, so the step fails.
    executive.process_ready("aster", max_steps=5, task_ids={task.task_id})
    fresh = executive.require("aster", task.task_id)
    assert fresh.status is TaskStatus.FAILED
    assert fresh.completion_result is None or fresh.error


def test_inbox_watch_fires_once_from_real_ingest(tmp_path):
    registry = _registry(tmp_path)
    mailbox = FileMailboxBackend(str(tmp_path / "mail"), mailbox="aster")
    engine = _engine(InMemoryBackend(), tmp_path, registry)
    _submit(engine, "Watch my inbox and let me know when a message from Ken about Operating Systems arrives.")
    outcome = engine._phase_principal(datetime.now(timezone.utc))[0]
    assert outcome["outcome"] == "completed"
    task = engine._executive().require("aster", outcome["task_id"])
    assert task.status is TaskStatus.QUEUED
    assert task.trigger.get("type") == "email"
    assert task.trigger.get("fired") in (None, False)

    message = {
        "external_id": "<watch-1@example.org>",
        "thread_id": "watch-thread",
        "from": "ken@example.org",
        "subject": "Operating Systems update",
        "body": "The Operating Systems host is back.",
        "raw_body": "The Operating Systems host is back.",
    }
    mailbox.deliver(message)
    first = engine.ingest_messages([message])
    assert first["inbound"] == 1
    fired = engine._executive().require("aster", task.task_id)
    assert fired.status is TaskStatus.COMPLETED
    notes = [n for n in engine.store.list_notifications()
             if n.refs.get("task_id") == task.task_id]
    assert len(notes) == 1
    assert "Operating Systems" in notes[0].summary

    # Re-delivering the same observation must not fire the watch again.
    engine.ingest_messages([message])
    notes = [n for n in engine.store.list_notifications()
             if n.refs.get("task_id") == task.task_id]
    assert len(notes) == 1


def test_follow_up_updates_existing_reminder_instead_of_duplicating(tmp_path):
    engine = _engine(InMemoryBackend(), tmp_path, _registry(tmp_path))
    _submit(engine, "Remind me to submit the report in 10 minutes.")
    first = engine._phase_principal(datetime.now(timezone.utc))[0]
    first_task = engine._executive().require("aster", first["task_id"])
    original_due = float(first_task.not_before)

    _submit(engine, "Actually move that reminder to tomorrow at 9am.")
    second = engine._phase_principal(datetime.now(timezone.utc))[0]
    assert second["task_id"] == first_task.task_id
    updated = engine._executive().require("aster", first_task.task_id)
    assert float(updated.not_before) != original_due
    assertions = [
        t for t in engine._executive().active_tasks("aster")
        if (t.context or {}).get("work_kind") == "reminder"
    ]
    assert len(assertions) == 1
