"""
core/operations/principal_events.py

Event-driven principal notifications on the existing Aster email transport.

Aster keeps the principal informed about real external events (a confirmed
send, a reply, a company post going live, a follow-up becoming due, a
publication failure). Events are recorded durably first, then flushed through
the operator's configured transport. Nothing here invents engagement: an event
exists only because a runtime-observed state change produced it.

Design constraints:

* Durable before external: the event is persisted as ``pending`` before any
  send is attempted, so a crash never loses a notice.
* Idempotent: each event carries a deterministic RFC Message-ID, so provider
  or local retries cannot produce duplicate emails for the same event.
* Restart-safe: ``pending`` events survive restarts and are flushed by the
  operator loop; already-``sent`` events are never re-sent.
* Honest: ``uncertain`` outcomes keep the event pending with a bounded retry;
  exhausted retries become ``failed`` and stay visible for the principal.
"""

from __future__ import annotations

import hashlib
import re
from datetime import datetime, timezone
from typing import Any, Optional

from .models import utcnow

NAMESPACE = "operations.principal_events"

_MAX_ATTEMPTS = 5
_RETRY_SECONDS = 600.0


def _hash(value: str) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def _backend(store: Any) -> tuple[Any, str]:
    """Accept an OperationsStore or a raw storage backend."""
    if hasattr(store, "_storage"):          # OperationsStore
        return store._storage, store.identity_id
    if hasattr(store, "storage"):           # raw backend wrapper
        return store.storage, store.identity_id
    return store, store.identity_id  # type: ignore[attr-defined]


def _load(storage: Any, identity_id: str) -> list[dict[str, Any]]:
    raw = storage.load(identity_id, NAMESPACE) or {}
    return list(raw.get("items", []))


def _save(storage: Any, identity_id: str, items: list[dict[str, Any]]) -> None:
    storage.save(identity_id, NAMESPACE, {"items": items[-500:]})


def record_event(
    store: Any,
    *,
    kind: str,
    summary: str,
    detail: str = "",
    link: str = "",
    action: str = "",
    requires_action: bool = False,
    authorization: str = "runtime_event",
    dedupe_key: str = "",
) -> Optional[dict[str, Any]]:
    """Persist one principal notification event; returns None on dedupe."""
    if not (summary or "").strip():
        raise ValueError("event summary is required")
    identity = " ".join([
        kind, dedupe_key or "", summary, link,
    ])
    event_id = f"pev_{_hash(identity)[:20]}"
    storage_backend, identity_id = _backend(store)
    items = _load(storage_backend, identity_id)
    if any(item.get("id") == event_id for item in items):
        return None
    event = {
        "id": event_id,
        "kind": kind,
        "summary": summary.strip(),
        "detail": (detail or "").strip(),
        "link": (link or "").strip(),
        "action": (action or "").strip(),
        "requires_action": bool(requires_action),
        "authorization": authorization,
        "status": "pending",
        "attempts": 0,
        "message_id": "",
        "external_id": "",
        "last_error": "",
        "created_at": utcnow().isoformat(),
        "sent_at": None,
        "retry_at": 0.0,
    }
    items.append(event)
    _save(storage_backend, identity_id, items)
    return event


def pending_events(store: Any) -> list[dict[str, Any]]:
    storage_backend, identity_id = _backend(store)
    return [e for e in _load(storage_backend, identity_id) if e.get("status") == "pending"]


def all_events(store: Any, limit: int = 50) -> list[dict[str, Any]]:
    storage_backend, identity_id = _backend(store)
    return _load(storage_backend, identity_id)[-max(1, int(limit)):]


def compose_event_email(event: dict[str, Any]) -> tuple[str, str]:
    """A short, human-sounding update from Aster. No secrets, no boilerplate."""
    kind = str(event.get("kind", "event"))
    summary = str(event.get("summary", "")).strip()
    subject = f"Aster: {summary}" if len(summary) <= 60 else f"Aster: {summary[:57]}..."
    parts = ["Hi Arsène,", ""]
    parts.append(summary)
    detail = str(event.get("detail", "")).strip()
    if detail:
        parts.append("")
        parts.append(detail)
    link = str(event.get("link", "")).strip()
    if link:
        parts.append("")
        parts.append(link)
    action = str(event.get("action", "")).strip()
    if action:
        parts.append("")
        parts.append(action)
    parts.extend(["", "Aster", "AI Identity · IdentityOS"])
    body = "\n".join(parts)
    # Identity-wide voice rule: no em dashes in Aster-authored outbound.
    body = body.replace("\u2014", ", ")
    subject = subject.replace("\u2014", ", ")
    return subject, body


def _principal_email(engine: Any) -> str:
    store = engine.store
    from .principal import find_builder_relationship

    principal = find_builder_relationship(store)
    if principal is None:
        for rel in store.list_relationships():
            if str(getattr(rel, "purpose", "")).startswith("principal"):
                principal = rel
                break
    return str(getattr(principal, "email", "") or "") if principal is not None else ""


def flush_events(engine: Any, *, now: Optional[float] = None, limit: int = 10) -> list[dict[str, Any]]:
    """Send pending event notices through the operator's configured transport.

    Uses the existing engine transport and principal relationship. Transient
    failures keep the event pending with a bounded retry; the deterministic
    Message-ID makes retries idempotent at the provider.
    """
    import time as _time

    now = _time.time() if now is None else now
    store = engine.store
    transport = getattr(engine, "_transport", None)
    recipient = _principal_email(engine)
    if transport is None or not recipient:
        return []

    storage_backend, identity_id = _backend(store)
    items = _load(storage_backend, identity_id)
    sent_now: list[dict[str, Any]] = []
    changed = False
    for event in items:
        if event.get("status") != "pending":
            continue
        if float(event.get("retry_at", 0.0) or 0.0) > now:
            continue
        if int(event.get("attempts", 0)) >= _MAX_ATTEMPTS:
            event["status"] = "failed"
            event["last_error"] = "notification retries exhausted; principal must review the event log"
            event["requires_action"] = True
            changed = True
            continue
        subject, body = compose_event_email(event)
        message_id = f"<idos-event-{event['id'][4:]}@identityos.local>"
        event["attempts"] = int(event.get("attempts", 0)) + 1
        event["message_id"] = message_id
        try:
            result = transport.send(
                to=recipient, subject=subject, body=body, message_id=message_id,
                sender_display_name="Aster",
            )
        except Exception as exc:  # transient transport failure: keep pending
            event["status"] = "pending"
            event["last_error"] = f"{type(exc).__name__}"
            event["retry_at"] = now + _RETRY_SECONDS
            changed = True
            continue
        if isinstance(result, dict) and result.get("ok"):
            event["status"] = "sent"
            event["external_id"] = str(result.get("external_id") or message_id)
            event["sent_at"] = utcnow().isoformat()
            event["last_error"] = ""
            event["retry_at"] = 0.0
            sent_now.append(event)
        else:
            event["status"] = "pending"
            event["last_error"] = str((result or {}).get("error") or "transport did not accept")
            event["retry_at"] = now + _RETRY_SECONDS
        changed = True
    if changed:
        _save(storage_backend, identity_id, items)
    return sent_now


def campaign_follow_up_events(engine: Any) -> list[dict[str, Any]]:
    """Record a requires-action event once per due campaign follow-up."""
    from .networking import LINKEDIN_CHANNEL, NetworkingService

    service = NetworkingService(engine)
    recorded: list[dict[str, Any]] = []
    for opp_item in service.status()["items"]:
        if opp_item["stage"] != "follow_up_due":
            continue
        for follow_up in opp_item.get("follow_ups_due", []):
            event = record_event(
                engine.store,
                kind="campaign_follow_up_due",
                summary=f"Follow-up is due for {opp_item['target_name']}",
                detail=(
                    f"Message {opp_item['draft_message_id'] or '(sent draft)'} was confirmed sent and "
                    f"no reply has been recorded. Follow-up id {follow_up.get('id', '')}."
                ),
                link=opp_item.get("linkedin_url", ""),
                action=(
                    "Send a short manual follow-up from the approved thread, or close the "
                    "prospect with 'networking close'. The operator never auto-sends LinkedIn."
                ),
                requires_action=True,
                dedupe_key=f"followup:{follow_up.get('id', '')}",
            )
            if event is not None:
                recorded.append(event)
    return recorded


def campaign_send_confirmed_event(engine: Any, *, target_name: str, message_id: str,
                                  evidence_url: str, verification: str) -> Optional[dict[str, Any]]:
    return record_event(
        engine.store,
        kind="campaign_send_confirmed",
        summary=f"LinkedIn message to {target_name} confirmed sent",
        detail=(
            f"Approved draft {message_id} was sent manually and confirmed with evidence "
            f"({verification}). The body hash and evidence URL are recorded on the message."
        ),
        link=evidence_url,
        action="A follow-up reminder is scheduled; it stays quiet if a reply arrives first.",
        requires_action=False,
        dedupe_key=f"send:{message_id}",
    )


def campaign_reply_event(engine: Any, *, target_name: str, outbound_id: str,
                         inbound_id: str, evidence_url: str = "") -> Optional[dict[str, Any]]:
    return record_event(
        engine.store,
        kind="campaign_reply_received",
        summary=f"{target_name} replied on LinkedIn",
        detail=f"Reply recorded against outbound message {outbound_id} (inbound {inbound_id}).",
        link=evidence_url,
        action="Read the reply in the campaign status; scheduled follow-ups were cancelled.",
        requires_action=False,
        dedupe_key=f"reply:{inbound_id}",
    )


def publication_blocked_event(engine: Any, *, organization: str,
                              blockers: list[str]) -> Optional[dict[str, Any]]:
    return record_event(
        engine.store,
        kind="company_publication_blocked",
        summary=f"IdentityOS company update is prepared but publication is blocked",
        detail=(
            "The final Company Page update for "
            f"{organization or 'IdentityOS'} is stored as a draft. Publication needs: "
            + "; ".join(blockers)
        ),
        action=(
            "Provide the LinkedIn access token and organization URN for app 263886225, or "
            "paste the prepared update manually. The post is not published and nothing was sent."
        ),
        requires_action=True,
        authorization="principal_directed_campaign",
        dedupe_key="company-publication-blocked",
    )


def publication_succeeded_event(engine: Any, *, organization: str, remote_url: str,
                                post_id: str) -> Optional[dict[str, Any]]:
    return record_event(
        engine.store,
        kind="company_publication_succeeded",
        summary="IdentityOS company update published on LinkedIn",
        detail=f"Post {post_id} was accepted by the LinkedIn API as {organization or 'IdentityOS'}.",
        link=remote_url,
        action="No action needed; comments and reactions are monitored when API access allows.",
        requires_action=False,
        dedupe_key=f"publish:{post_id}",
    )
