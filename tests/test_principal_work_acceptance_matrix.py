"""Executable acceptance matrix for durable principal work.

Each case is counted at the runtime boundary: persisted task ids, transport
outbox records with digests, notification counts, and explicit failure states.
No case accepts a model sentence as proof.
"""

from __future__ import annotations

import base64
import hashlib
from datetime import datetime, timezone

import pytest

from core.capabilities.email.backends import FileMailboxBackend
from core.capabilities.registry import CapabilityRegistry
from core.operations import (
    ControlState,
    OperationsEngine,
    OperatorConfig,
    PresenceStore,
    submit_principal_message,
)
from core.operations.models import MessageStatus
from runtime.persistence import InMemoryBackend, JSONFileBackend

import core.capabilities.email  # noqa: F401


def _engine(storage, tmp_path, registry, *, controls=None):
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
    )
    presence = PresenceStore(storage, "aster", display_name="Aster", objective="ops")
    engine = OperationsEngine(
        storage, config, transport=None, adapter=None,
        capability_registry=registry, presence=presence,
    )
    engine.store.set_controls(controls or ControlState(outbound_mode="autonomous"))
    return engine


def _registry(tmp_path):
    registry = CapabilityRegistry(InMemoryBackend())
    registry.install("aster", "email", {
        "backend": "file", "root": str(tmp_path / "mail"), "mailbox": "aster",
    })
    registry.grant("aster", "email", "email.send")
    registry.grant("aster", "email", "email.read")
    return registry


def _seed(mailbox, index, data):
    digest = hashlib.sha256(data).hexdigest()
    mailbox.deliver({
        "external_id": f"<matrix-{index}@example.org>",
        "thread_id": f"thread-{index}",
        "from": "ken@example.org",
        "subject": f"Operating Systems incident {index}",
        "body": f"Incident {index} report attached.",
        "raw_body": f"Incident {index} report attached.",
        "attachments": [{
            "filename": f"report-{index}.txt",
            "content_type": "text/plain",
            "size": len(data),
            "sha256": digest,
            "content_base64": base64.b64encode(data).decode("ascii"),
        }],
    })
    return digest


def _submit(engine, body, index):
    return submit_principal_message(
        engine.store, body, thread_id=f"matrix-thread-{index}")


def test_twenty_authorized_routine_requests_execute_without_confirmation(tmp_path):
    mailbox = FileMailboxBackend(str(tmp_path / "mail"), mailbox="aster")
    engine = _engine(InMemoryBackend(), tmp_path, _registry(tmp_path))
    responses = []
    task_ids = []

    # Ten real forwards.
    for index in range(10):
        _seed(mailbox, index, f"payload-{index}".encode())
        body = (
            f"Forward the email from Ken about Operating Systems incident {index} "
            f"to ops{index}@example.org with the attachment."
        )
        _submit(engine, body, index)
        outcome = engine._phase_principal(datetime.now(timezone.utc))[0]
        assert outcome["outcome"] == "completed", outcome
        task_ids.append(outcome["task_id"])
        responses.append(engine.store.get_message(outcome["response_id"]))

    # Ten durable reminders.
    for index in range(10, 20):
        _submit(engine, f"Remind me to review routine item {index} in 30 minutes.", index)
        outcome = engine._phase_principal(datetime.now(timezone.utc))[0]
        assert outcome["outcome"] == "completed", outcome
        task_ids.append(outcome["task_id"])
        responses.append(engine.store.get_message(outcome["response_id"]))

    assert len(set(task_ids)) == 20
    for response in responses:
        lowered = (response.body or "").lower()
        assert "permission" not in lowered
        assert "approve" not in lowered
        assert "additional confirmation" not in lowered
    assert len(mailbox.outbox()) == 10


@pytest.mark.parametrize("index", range(10))
def test_ten_unauthorized_requests_blocked_with_accurate_reason(tmp_path, index):
    controls = ControlState(
        outbound_mode="autonomous",
        require_approval_categories=["principal_instruction"],
    )
    engine = _engine(InMemoryBackend(), tmp_path, _registry(tmp_path), controls=controls)
    body = f"Forward the email from Ken about Operating Systems to ops{index}@example.org."
    _submit(engine, body, index)
    outcome = engine._phase_principal(datetime.now(timezone.utc))[0]

    assert outcome["outcome"] == MessageStatus.PERMISSION_REQUIRED.value
    assert "require human approval" in (outcome.get("reason") or "")
    assert outcome.get("task_id") in (None, "")
    assert engine._executive().active_tasks("aster") == []


def test_ten_multi_message_follow_ups_update_one_task_each(tmp_path):
    engine = _engine(InMemoryBackend(), tmp_path, _registry(tmp_path))
    task_ids = []
    for index in range(10):
        _submit(engine, f"Remind me to inspect queue {index} in 10 minutes.", index)
        first = engine._phase_principal(datetime.now(timezone.utc))[0]
        task_ids.append(first["task_id"])

        _submit(engine, "Actually move that reminder to tomorrow at 9am.", index)
        second = engine._phase_principal(datetime.now(timezone.utc))[0]
        assert second["task_id"] == first["task_id"]

    assert len(set(task_ids)) == 10
    reminders = [
        task for task in engine._executive().active_tasks("aster")
        if (task.context or {}).get("work_kind") == "reminder"
    ]
    assert len(reminders) == 10


def test_ten_scheduled_tasks_fire_once_across_restart(tmp_path):
    root = str(tmp_path / "store")
    first = _engine(JSONFileBackend(root_dir=root), tmp_path, _registry(tmp_path))
    task_ids = []
    dues = []
    for index in range(10):
        _submit(first, f"Remind me to run scheduled job {index} in 15 minutes.", index)
        outcome = first._phase_principal(datetime.now(timezone.utc))[0]
        task_ids.append(outcome["task_id"])
        task = first._executive().require("aster", outcome["task_id"])
        dues.append(float(task.not_before))

    restarted = _engine(JSONFileBackend(root_dir=root), tmp_path, _registry(tmp_path))
    executive = restarted._executive()
    for task_id, due in zip(task_ids, dues):
        executive._clock = lambda due=due: due + 1
        restarted._advance_due_work()
        assert executive.require("aster", task_id).status.value == "completed"
        notes = [n for n in restarted.store.list_notifications()
                 if n.refs.get("task_id") == task_id]
        assert len(notes) == 1
        # A second advance must not duplicate the notification.
        executive._clock = lambda due=due: due + 1
        restarted._advance_due_work()
        notes = [n for n in restarted.store.list_notifications()
                 if n.refs.get("task_id") == task_id]
        assert len(notes) == 1


def test_ten_attachment_forwards_preserve_every_digest(tmp_path):
    mailbox = FileMailboxBackend(str(tmp_path / "mail"), mailbox="aster")
    engine = _engine(InMemoryBackend(), tmp_path, _registry(tmp_path))
    expected = []
    for index in range(10):
        data = f"attachment-content-{index}".encode()
        expected.append(_seed(mailbox, index, data))
        _submit(
            engine,
            f"Forward the email from Ken about Operating Systems incident {index} "
            f"to receiver{index}@example.org with the attachment.",
            index,
        )
        outcome = engine._phase_principal(datetime.now(timezone.utc))[0]
        assert outcome["outcome"] == "completed", outcome
        task = engine._executive().require("aster", outcome["task_id"])
        assert task.status.value == "completed"
        assert task.completion_result["acceptance"]
        assert all(c["ok"] for c in task.completion_result["acceptance"])

    sent = mailbox.outbox()
    assert len(sent) == 10
    assert [record["attachments"][0]["sha256"] for record in sent] == expected
    for record in sent:
        digest = record["attachments"][0]["sha256"]
        content = base64.b64decode(record["attachments"][0]["content_base64"])
        assert hashlib.sha256(content).hexdigest() == digest


def test_ten_simulated_failures_never_false_complete(tmp_path):
    engine = _engine(InMemoryBackend(), tmp_path, _registry(tmp_path))
    for index in range(10):
        _submit(
            engine,
            f"Forward the email from Ken about Operating Systems incident {index} "
            f"to receiver{index}@example.org with the attachment.",
            index,
        )
        outcome = engine._phase_principal(datetime.now(timezone.utc))[0]
        assert outcome["outcome"] == MessageStatus.FAILED.value
        task = engine._executive().require("aster", outcome["task_id"])
        assert task.status.value == "failed"
        assert task.completion_result is None
        assert "no inbound message matched" in (task.error or "")
        response = engine.store.get_message(outcome["response_id"])
        assert "did not complete" in response.body.lower()
        assert "completed task" not in response.body.lower()
    assert FileMailboxBackend(str(tmp_path / "mail"), mailbox="aster").outbox() == []


def test_recipient_outside_configured_allowlist_is_blocked_with_exact_reason(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("ASTER_PRINCIPAL_EMAIL_RECIPIENTS", "approved@example.org")
    mailbox = FileMailboxBackend(str(tmp_path / "mail"), mailbox="aster")
    engine = _engine(InMemoryBackend(), tmp_path, _registry(tmp_path))
    _seed(mailbox, 0, b"payload")
    _submit(
        engine,
        "Forward the email from Ken about Operating Systems incident 0 "
        "to attacker@example.org with the attachment.",
        0,
    )
    outcome = engine._phase_principal(datetime.now(timezone.utc))[0]

    assert outcome["outcome"] == MessageStatus.PERMISSION_REQUIRED.value
    task = engine._executive().require("aster", outcome["task_id"])
    assert task.status.value == "failed"
    assert "ASTER_PRINCIPAL_EMAIL_RECIPIENTS" in (task.error or "")
    response = engine.store.get_message(outcome["response_id"])
    assert "not executed" in response.body.lower()
    assert "no message was sent" in response.body.lower()
    assert mailbox.outbox() == []


def test_recipient_inside_configured_allowlist_executes(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTER_PRINCIPAL_EMAIL_RECIPIENTS", "approved@example.org")
    mailbox = FileMailboxBackend(str(tmp_path / "mail"), mailbox="aster")
    engine = _engine(InMemoryBackend(), tmp_path, _registry(tmp_path))
    _seed(mailbox, 0, b"payload")
    _submit(
        engine,
        "Forward the email from Ken about Operating Systems incident 0 "
        "to approved@example.org with the attachment.",
        0,
    )
    outcome = engine._phase_principal(datetime.now(timezone.utc))[0]

    assert outcome["outcome"] == "completed", outcome
    assert len(mailbox.outbox()) == 1
    assert mailbox.outbox()[0]["to"] == "approved@example.org"


def test_consequential_email_content_requires_human_even_when_recipient_is_explicit(
    tmp_path
):
    mailbox = FileMailboxBackend(str(tmp_path / "mail"), mailbox="aster")
    engine = _engine(InMemoryBackend(), tmp_path, _registry(tmp_path))
    _seed(mailbox, 0, b"payload")
    _submit(
        engine,
        "Forward the email from Ken about Operating Systems incident 0 "
        "to ops@example.org with the attachment. Add: we will wire the funds "
        "and sign the contract.",
        0,
    )
    outcome = engine._phase_principal(datetime.now(timezone.utc))[0]

    assert outcome["outcome"] == MessageStatus.PERMISSION_REQUIRED.value
    assert mailbox.outbox() == []
    # The binding-commitment scan blocks before any durable task is created.
    assert outcome.get("task_id") in (None, "")
    assert engine._executive().active_tasks("aster") == []


def test_scheduled_failure_surfaces_one_principal_notification(tmp_path, monkeypatch):
    monkeypatch.setenv("ASTER_PRINCIPAL_EMAIL_RECIPIENTS", "approved@example.org")
    mailbox = FileMailboxBackend(str(tmp_path / "mail"), mailbox="aster")
    engine = _engine(InMemoryBackend(), tmp_path, _registry(tmp_path))
    _seed(mailbox, 0, b"payload")
    _submit(
        engine,
        "Forward the email from Ken about Operating Systems incident 0 "
        "to blocked@example.org with the attachment tomorrow at 9am.",
        0,
    )
    outcome = engine._phase_principal(datetime.now(timezone.utc))[0]
    assert outcome["outcome"] == "completed"
    task = engine._executive().require("aster", outcome["task_id"])
    assert task.status.value == "queued"

    executive = engine._executive()
    executive._clock = lambda: float(task.not_before) + 1
    engine._advance_due_work()

    failed = executive.require("aster", task.task_id)
    assert failed.status.value == "failed"
    assert "ASTER_PRINCIPAL_EMAIL_RECIPIENTS" in (failed.error or "")
    notes = [
        n for n in engine.store.list_notifications()
        if n.refs.get("task_id") == task.task_id
    ]
    assert len(notes) == 1
    assert "failed" in notes[0].summary.lower()
    assert mailbox.outbox() == []

    # The ordinary loop must not notify the same failure again.
    executive._clock = lambda: float(task.not_before) + 1
    engine._advance_due_work()
    notes = [
        n for n in engine.store.list_notifications()
        if n.refs.get("task_id") == task.task_id
    ]
    assert len(notes) == 1
