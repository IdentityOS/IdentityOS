#!/usr/bin/env python3
"""Controlled, offline rehearsal for durable principal work.

This harness replays the accepted corpus against the real ``OperationsEngine``
and the real ``ExecutiveRuntime`` using only local fixtures:

* a temporary JSON store (so restart behavior is real),
* a local file mailbox (no live mail is read or sent),
* synthetic attachment bytes with known SHA-256 digests.

It measures two paths over the same instructions:

``control``
    The pre-change behavior: the durable-work planner is disabled, so an
    actionable instruction has no executor and is deferred with an explicit
    "no safe executor" reason. This is a genuine executable baseline, not a
    remembered claim.

``durable``
    The current behavior: the instruction becomes a persisted task, runs the
    installed capability, records receipts and acceptance, and reports a real
    outcome.

Usage::

    python3 scripts/principal_work_rehearsal.py --out .backups/rehearsal.json
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import statistics
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

import core.capabilities.email  # noqa: F401
from core.capabilities.email.backends import FileMailboxBackend
from core.capabilities.registry import CapabilityRegistry
from core.operations import (
    ControlState,
    OperationsEngine,
    OperatorConfig,
    PresenceStore,
    submit_principal_message,
)
from runtime.persistence import InMemoryBackend, JSONFileBackend


PRINCIPAL = "lace@example.org"
SENDER = "ken@example.org"
ATTACHMENT = (
    b"Operating Systems postmortem\n"
    b"root cause: kernel panic on the storage node\n"
    b"action: failover completed at 03:12 UTC\n"
)
DIGEST = hashlib.sha256(ATTACHMENT).hexdigest()


def _config(root: Path) -> OperatorConfig:
    return OperatorConfig(
        identity_id="aster",
        project_root=str(root),
        project_name="IdentityOS",
        sender_name="Aster",
        sender_email="aster@identityos.local",
        signature="Aster",
        transparency="I am an AI operator.",
        purpose="IdentityOS operations",
        need_rules=[],
        candidate_sources=[],
        required_skills=[],
    )


def _registry(root: Path) -> CapabilityRegistry:
    registry = CapabilityRegistry(InMemoryBackend())
    registry.install("aster", "email", {
        "backend": "file",
        "root": str(root / "mail"),
        "mailbox": "aster",
    })
    registry.grant("aster", "email", "email.send")
    registry.grant("aster", "email", "email.read")
    return registry


def _engine(storage, root: Path, registry) -> OperationsEngine:
    presence = PresenceStore(
        storage, "aster", display_name="Aster", objective="IdentityOS operations")
    engine = OperationsEngine(
        storage, _config(root), transport=None, adapter=None,
        capability_registry=registry, presence=presence,
    )
    engine.store.set_controls(ControlState(outbound_mode="autonomous"))
    return engine


def _seed(mailbox: FileMailboxBackend, index: int) -> str:
    data = ATTACHMENT + f"\ncase: {index}\n".encode()
    digest = hashlib.sha256(data).hexdigest()
    mailbox.deliver({
        "external_id": f"<incident-{index}@example.org>",
        "thread_id": f"incident-{index}",
        "from": SENDER,
        "to": "aster@identityos.local",
        "subject": f"Operating Systems incident {index}",
        "body": "The Operating Systems host failed. Postmortem attached.",
        "raw_body": "The Operating Systems host failed. Postmortem attached.",
        "attachments": [{
            "filename": f"postmortem-{index}.txt",
            "content_type": "text/plain",
            "size": len(data),
            "sha256": digest,
            "content_base64": base64.b64encode(data).decode("ascii"),
        }],
    })
    return digest


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, int(round(fraction * (len(ordered) - 1))))
    return ordered[index]


def _run_corpus(root: Path, *, durable: bool) -> dict:
    """Run 10 forwards + 10 reminders and return runtime-observed outcomes."""
    registry = _registry(root)
    mailbox = FileMailboxBackend(str(root / "mail"), mailbox="aster")
    shared_engine = None
    if durable:
        shared_engine = _engine(InMemoryBackend(), root, registry)

    outcomes = []
    dispatch_latencies = []
    completion_latencies = []
    task_ids = []
    expected_digests = []

    def engine_for_case():
        if shared_engine is not None:
            return shared_engine
        # The control path leaves instructions deferred, so each case needs its
        # own store to avoid the principal backpressure/rate window. This does
        # not change the mechanism under test.
        case_engine = _engine(InMemoryBackend(), root, _registry(root))
        case_engine._try_principal_work = lambda inbound, command: None
        return case_engine

    for index in range(10):
        body = (
            f"Forward the email from Ken about Operating Systems incident {index} "
            f"to ops{index}@example.org with the attachment."
        )
        engine = engine_for_case()
        # Deliver exactly the message this instruction names. The local
        # transport consumes the inbox on read, so seeding all ten up front
        # would model a single fetch clearing the whole mailbox.
        expected_digests.append(_seed(mailbox, index))
        start = time.perf_counter()
        submit_principal_message(engine.store, body, thread_id=f"fwd-{index}")
        result = engine._phase_principal(datetime.now(timezone.utc))[0]
        dispatch_latencies.append(time.perf_counter() - start)
        outcomes.append(result["outcome"])
        if result.get("task_id"):
            task_ids.append(result["task_id"])
            task = engine._executive().require("aster", result["task_id"])
            if task.status.value == "completed":
                # Immediate work is executed inside dispatch, so the verified
                # completion latency is the measured dispatch span for that case.
                completion_latencies.append(dispatch_latencies[-1])

    for index in range(10):
        body = f"Remind me to review routine item {index} in 30 minutes."
        engine = engine_for_case()
        start = time.perf_counter()
        submit_principal_message(engine.store, body, thread_id=f"rem-{index}")
        result = engine._phase_principal(datetime.now(timezone.utc))[0]
        dispatch_latencies.append(time.perf_counter() - start)
        outcomes.append(result["outcome"])
        if result.get("task_id"):
            task_ids.append(result["task_id"])

    inspect_engine = shared_engine or engine
    outbox = mailbox.outbox()
    delivered_digests = [
        item["attachments"][0]["sha256"]
        for item in outbox if item.get("attachments")
    ]
    acceptance_ok = 0
    for task_id in task_ids:
        task = inspect_engine._executive().require("aster", task_id)
        if task.status.value == "completed" and task.completion_result:
            checks = task.completion_result.get("acceptance") or []
            if checks and all(c.get("ok") for c in checks):
                acceptance_ok += 1

    return {
        "durable": durable,
        "outcomes": outcomes,
        "outcome_counts": {value: outcomes.count(value) for value in sorted(set(outcomes))},
        "tasks_registered": len(task_ids),
        "acceptance_satisfied": acceptance_ok,
        "forwards_sent": len(outbox),
        "digests_expected": expected_digests,
        "digests_delivered": delivered_digests,
        "digests_match": expected_digests == delivered_digests,
        "dispatch_seconds": {
            "p50": statistics.median(dispatch_latencies) if dispatch_latencies else 0.0,
            "p95": _percentile(dispatch_latencies, 0.95),
            "max": max(dispatch_latencies) if dispatch_latencies else 0.0,
        },
        "completion_seconds": {
            "p50": statistics.median(completion_latencies) if completion_latencies else 0.0,
            "p95": _percentile(completion_latencies, 0.95),
        },
    }


def _restart_rehearsal(root: Path) -> dict:
    """Register 10 reminders, restart the process view, fire each exactly once."""
    store_root = str(root / "restart-store")
    first = _engine(JSONFileBackend(root_dir=store_root), root, _registry(root))
    task_ids = []
    dues = []
    for index in range(10):
        submit_principal_message(
            first.store, f"Remind me to verify restart item {index} in 15 minutes.",
            thread_id=f"restart-{index}")
        result = first._phase_principal(datetime.now(timezone.utc))[0]
        task_ids.append(result["task_id"])
        task = first._executive().require("aster", result["task_id"])
        dues.append(float(task.not_before))

    restarted = _engine(JSONFileBackend(root_dir=store_root), root, _registry(root))
    executive = restarted._executive()
    completed = 0
    duplicates = 0
    for task_id, due in zip(task_ids, dues):
        executive._clock = lambda due=due: due + 1
        restarted._advance_due_work()
        if executive.require("aster", task_id).status.value == "completed":
            completed += 1
        executive._clock = lambda due=due: due + 1
        restarted._advance_due_work()
        notes = [
            n for n in restarted.store.list_notifications()
            if n.refs.get("task_id") == task_id
        ]
        if len(notes) > 1:
            duplicates += 1

    return {
        "registered": len(task_ids),
        "completed_after_restart": completed,
        "duplicate_notifications": duplicates,
    }


def _incident_rehearsal(root: Path) -> dict:
    storage = InMemoryBackend()
    registry = _registry(root)
    mailbox = FileMailboxBackend(str(root / "mail"), mailbox="aster")
    engine = _engine(storage, root, registry)
    expected = _seed(mailbox, 99)
    submit_principal_message(
        engine.store,
        "Ken sent me an email about the Operating Systems incident. "
        f"Forward it to me at {PRINCIPAL} with the original attachment.",
        thread_id="incident-replay",
    )
    outcome = engine._phase_principal(datetime.now(timezone.utc))[0]
    task = engine._executive().require("aster", outcome["task_id"]) if outcome.get("task_id") else None
    outbox = mailbox.outbox()
    delivered = outbox[0]["attachments"][0]["sha256"] if outbox and outbox[0].get("attachments") else ""
    return {
        "outcome": outcome["outcome"],
        "task_status": task.status.value if task else "",
        "acceptance_ok": bool(task and task.completion_result and all(
            c.get("ok") for c in task.completion_result.get("acceptance") or [])),
        "transport_message_id": outbox[0].get("external_id", "") if outbox else "",
        "digest_expected": expected,
        "digest_delivered": delivered,
        "digest_match": delivered == expected,
        "reply_cites_task": bool(
            task and outcome.get("response_id") and outcome["task_id"] in (
                engine.store.get_message(outcome["response_id"]).body or "")),
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default="", help="optional JSON evidence path")
    args = parser.parse_args()

    with tempfile.TemporaryDirectory(prefix="principal-rehearsal-") as tmp:
        root = Path(tmp)
        evidence = {
            "at": datetime.now(timezone.utc).isoformat(),
            "fixture": "local file mailbox + in-memory/JsonFile store; no live mail",
            "control": _run_corpus(root / "control", durable=False),
            "durable": _run_corpus(root / "durable", durable=True),
            "restart": _restart_rehearsal(root / "restart"),
            "incident": _incident_rehearsal(root / "incident"),
        }

    print(json.dumps(evidence, indent=2))
    if args.out:
        out = Path(args.out)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(evidence, indent=2), encoding="utf-8")
        print(f"\nwrote {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
