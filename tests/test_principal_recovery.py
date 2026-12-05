"""Interrupted principal turns must not disappear or execute twice.

A principal message is marked PROCESSING before the model call. A process
death during that call used to leave it PROCESSING forever: invisible to the
retry scan, and permanently holding one of the five principal queue slots.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from core.operations import (
    ControlState,
    OperationsEngine,
    OperatorConfig,
    PresenceStore,
    submit_principal_message,
)
from core.operations.models import MessageStatus
from core.operations.principal import (
    ABANDONED_PROCESSING_SECONDS,
    CONTROL_CHANNEL,
    PROCESSING_GRACE_SECONDS,
    counts_toward_backpressure,
    pending_principal_messages,
    recover_interrupted_principal_messages,
)
from runtime.persistence import InMemoryBackend


def _engine(tmp_path):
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
    engine = OperationsEngine(storage, config, transport=None, adapter=None,
                              presence=presence)
    engine.store.set_controls(ControlState(outbound_mode="autonomous"))
    return engine


def _age(message, seconds: int, now: datetime) -> None:
    """Backdate a message so recovery sees it as interrupted."""
    message.created_at = (now - timedelta(seconds=seconds)).isoformat()


def test_fresh_processing_message_is_left_alone(tmp_path):
    now = datetime.now(timezone.utc)
    engine = _engine(tmp_path)
    inbound = submit_principal_message(engine.store, "Read the page.")
    inbound.status = MessageStatus.PROCESSING
    _age(inbound, PROCESSING_GRACE_SECONDS - 5, now)
    engine.store.update_message(inbound)

    assert recover_interrupted_principal_messages(engine.store, now=now) == []
    assert engine.store.get_message(inbound.id).status is MessageStatus.PROCESSING


def test_interrupted_turn_is_requeued_once(tmp_path):
    now = datetime.now(timezone.utc)
    engine = _engine(tmp_path)
    inbound = submit_principal_message(engine.store, "Read the page.")
    inbound.status = MessageStatus.PROCESSING
    _age(inbound, PROCESSING_GRACE_SECONDS + 60, now)
    engine.store.update_message(inbound)

    recovered = recover_interrupted_principal_messages(engine.store, now=now)
    assert [r["action"] for r in recovered] == ["requeued"]
    saved = engine.store.get_message(inbound.id)
    assert saved.status is MessageStatus.QUEUED
    assert "retrying once" in saved.evidence[-1]
    # Now visible to the normal worker exactly once.
    assert [m.id for m in pending_principal_messages(engine.store)] == [inbound.id]

    # A second recovery pass must not queue it again.
    assert recover_interrupted_principal_messages(engine.store, now=now) == []


def test_persisted_response_is_adopted_not_regenerated(tmp_path):
    now = datetime.now(timezone.utc)
    engine = _engine(tmp_path)
    inbound = submit_principal_message(engine.store, "Read the page.")
    inbound.status = MessageStatus.PROCESSING
    _age(inbound, PROCESSING_GRACE_SECONDS + 10, now)
    engine.store.update_message(inbound)

    from core.operations.models import Message, MessageDirection

    response = Message(
        relationship_id=inbound.relationship_id,
        direction=MessageDirection.OUTBOUND,
        channel=CONTROL_CHANNEL,
        body="The page title is Example Domain.",
        in_reply_to=inbound.id,
        status=MessageStatus.SENT,
    )
    engine.store.append_message(response)

    recovered = recover_interrupted_principal_messages(engine.store, now=now)
    assert recovered[0]["action"] == "completed"
    assert recovered[0]["response_id"] == response.id
    saved = engine.store.get_message(inbound.id)
    assert saved.status is MessageStatus.COMPLETED
    assert saved.status is not MessageStatus.QUEUED
    assert pending_principal_messages(engine.store) == []


def test_abandoned_turn_fails_instead_of_resurrecting_old_instructions(tmp_path):
    now = datetime.now(timezone.utc)
    engine = _engine(tmp_path)
    inbound = submit_principal_message(
        engine.store, "Permission granted for this research task only: ...")
    inbound.status = MessageStatus.PROCESSING
    _age(inbound, ABANDONED_PROCESSING_SECONDS + 60, now)
    engine.store.update_message(inbound)

    recovered = recover_interrupted_principal_messages(engine.store, now=now)
    assert recovered[0]["action"] == "abandoned"
    saved = engine.store.get_message(inbound.id)
    assert saved.status is MessageStatus.FAILED
    assert "Resend the instruction" in saved.evidence[-1]
    # Failed is terminal: it is not pending and does not block new work.
    assert pending_principal_messages(engine.store) == []


def test_abandoned_processing_does_not_hold_the_queue(tmp_path):
    now = datetime.now(timezone.utc)
    engine = _engine(tmp_path)
    blockers = []
    for index in range(5):
        message = submit_principal_message(engine.store, f"stale instruction {index}")
        message.status = MessageStatus.PROCESSING
        _age(message, ABANDONED_PROCESSING_SECONDS + 60, now)
        engine.store.update_message(message)
        blockers.append(message)

    for message in blockers:
        assert counts_toward_backpressure(message, now) is False

    # A new principal message is accepted, then the operator settles the stale
    # ones in the same pass instead of leaving them to occupy the queue.
    fresh = submit_principal_message(engine.store, "What is the current project state?")
    assert fresh.status is MessageStatus.RECEIVED


def test_engine_phase_recovers_and_reports(tmp_path):
    now = datetime.now(timezone.utc)
    engine = _engine(tmp_path)
    inbound = submit_principal_message(engine.store, "Read the page.")
    inbound.status = MessageStatus.PROCESSING
    _age(inbound, ABANDONED_PROCESSING_SECONDS + 60, now)
    engine.store.update_message(inbound)

    # No adapter is configured, so the fresh-turned-stale message is settled
    # and no fake reply is produced.
    engine._phase_principal(now)
    assert engine.store.get_message(inbound.id).status is MessageStatus.FAILED
