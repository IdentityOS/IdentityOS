"""
core/operations/principal.py

Principal messaging for operator identities (Aster Control).

Arsène (builder / human principal) communicates with the SAME persistent
operator identity through a private control interface. This module owns:

- the builder relationship (created once, deduped by purpose marker — never
  duplicated);
- inbound principal message submission with size/rate limits;
- deterministic command classification (OBSERVE / COMMUNICATE / PROPOSE /
  EXECUTE / CONVERSE). Classification is triage only: existing IdentityOS
  permissions, capability gates, budgets, and escalation rules remain
  authoritative at execution time;
- principal response composition through the configured model adapter with
  the operator's identity context. A substantive reply REQUIRES a working
  model runtime; without one the message is DEFERRED, never faked.

No secrets are stored in message metadata. Message bodies belong to the
principal↔operator conversation and are readable only through the private,
authenticated control surface — never through public or logged channels.
"""

from __future__ import annotations

import enum
import re
from datetime import datetime, timezone
from typing import Any, Optional

from .models import (
    Message,
    MessageDirection,
    MessageStatus,
    ProvenanceEntry,
    ProvenancePhase,
    Relationship,
    RelationshipStatus,
    utcnow,
)

#: Purpose marker identifying the builder relationship. Dedupe key.
BUILDER_PURPOSE = "principal:builder"

#: Control-surface channel for phone-dashboard messages.
CONTROL_CHANNEL = "aster-control"

#: Bounds for inbound principal messages.
MAX_MESSAGE_CHARS = 4000
MAX_PENDING_MESSAGES = 5
RATE_WINDOW_SECONDS = 300
MAX_MESSAGES_PER_WINDOW = 10


class CommandClass(str, enum.Enum):
    """Bounded instruction categories for principal messages."""

    CONVERSE = "converse"
    OBSERVE = "observe"
    COMMUNICATE = "communicate"
    PROPOSE = "propose"
    EXECUTE = "execute"

    @classmethod
    def coerce(cls, value: Any) -> "CommandClass":
        if isinstance(value, cls):
            return value
        if isinstance(value, str):
            try:
                return cls(value.strip().lower())
            except ValueError:
                pass
        return cls.CONVERSE


_EXECUTE_RE = re.compile(
    r"\b(install|uninstall|delete|remove|acquire|post|publish|speak|authorize|"
    r"approve|grant|revoke|pause|resume|stop|restart|sign|rise|enter|override|"
    r"escalate|forward|resend|remind|schedule|send\s+(an?\s+)?email|change|fix|"
    r"deploy|merge|commit)\b"
    # Bare "update" is too broad ("context update", "status update"). Require
    # an imperative object so observational briefs stay converse/observe.
    r"|\bupdate\b.{0,40}\b(capability|capabilities|code|config|configuration|"
    r"controls?|operator|runtime|service|deployment|permissions?)\b",
    re.IGNORECASE,
)
_OBSERVATION_BRIEF_RE = re.compile(
    r"\b(context\s+update|observations?\s+only|not\s+an\s+order|"
    r"standing\s+priorities?\s+only|for\s+your\s+awareness)\b",
    re.IGNORECASE,
)
_COMMUNICATE_RE = re.compile(
    r"\b(reply|respond|message|tell|notify|email|write\s+to|contact|reach\s+out)\b"
    r".{0,40}\b(to|selah|them|him|her|everyone|all)\b"
    r"|\b(reply\s+to|respond\s+to)\b",
    re.IGNORECASE,
)
_OBSERVE_RE = re.compile(
    r"\b(check|look|search|find|inspect|inspecting|summar|report|status|what(\'s| is| are| did| have)|"
    r"show|list|how\s+is|how\s+are|did\s+you|have\s+you|are\s+you|observe|monitor|read)\b",
    re.IGNORECASE,
)
_PROPOSE_RE = re.compile(
    r"\b(plan|propose|proposal|design|draft|figure\s+out|how\s+(could|would|should)|"
    r"don\'t\s+change|do\s+not\s+change|without\s+(changing|doing|executing)|idea|option|consider)\b",
    re.IGNORECASE,
)


_NO_CHANGE_RE = re.compile(
    r"\b(do\s+not\s+change|don\'t\s+change|without\s+changing|no\s+changes?|"
    r"don\'t\s+do\s+anything|just\s+(look|check|report)"
    # Negated instructions often put another verb between the negation and
    # the consequential one: "Do not start or change any task". Treat that as
    # an observation brief, not as an EXECUTE order. Deliberately excludes
    # "send", so "do not worry, send it" is not misread as a no-change brief.
    r"|do\s+not\s+(?:\w+\s+){0,3}(?:change|start|stop|modify|touch|delete|remove|run|execute|post|publish)"
    r"|don\'t\s+(?:\w+\s+){0,3}(?:change|start|stop|modify|touch|delete|remove|run|execute|post|publish)"
    r"|without\s+(?:\w+\s+){0,3}(?:changing|starting|stopping|modifying|touching|deleting|removing|running|executing|posting|publishing))\b",
    re.IGNORECASE,
)


def classify_command(text: str) -> CommandClass:
    """Deterministically classify a principal message. Triage, not policy."""
    lowered = (text or "").strip().lower()
    if not lowered:
        return CommandClass.CONVERSE
    if _NO_CHANGE_RE.search(lowered):
        # "How many tasks are running? Do not start or change any task." is a
        # status question with a boundary attached, not a proposal. Treating
        # it as PROPOSE led the model to answer with a refusal instead of the
        # verified task state already supplied in context.
        if _OBSERVE_RE.search(lowered):
            return CommandClass.OBSERVE
        return CommandClass.PROPOSE
    if _EXECUTE_RE.search(lowered):
        return CommandClass.EXECUTE
    if _COMMUNICATE_RE.search(lowered):
        return CommandClass.COMMUNICATE
    if _PROPOSE_RE.search(lowered):
        return CommandClass.PROPOSE
    if _OBSERVE_RE.search(lowered):
        return CommandClass.OBSERVE
    return CommandClass.CONVERSE


def find_builder_relationship(store: Any) -> Optional[Relationship]:
    """Return the existing builder relationship, if any. Never duplicates."""
    for rel in store.list_relationships():
        if (rel.purpose or "") == BUILDER_PURPOSE:
            return rel
    return None


def ensure_builder_relationship(store: Any, *, display_name: str = "Arsène Manzi") -> Relationship:
    """Return the builder relationship, creating it exactly once."""
    existing = find_builder_relationship(store)
    if existing is not None:
        return existing
    now = utcnow().isoformat()
    rel = Relationship(
        display_name=display_name,
        organization="",
        role="builder & human principal",
        purpose=BUILDER_PURPOSE,
        status=RelationshipStatus.ENGAGED,
        notes=["Builder relationship for the private Aster Control interface."],
        first_contacted_at=now,
        last_inbound_at=now,
        next_action="awaiting principal message",
    )
    return store.add_relationship(rel)


#: A principal turn is serialized, so a PROCESSING message older than this is
#: not in flight; it is left over from a process that died mid-step. The grace
#: is longer than the slowest observed model+tool turn (~75s) so a genuinely
#: active turn is never re-queued underneath itself.
PROCESSING_GRACE_SECONDS = 120

#: Beyond this age an interrupted turn is not replayed automatically. A
#: months-old instruction must not be resurrected and executed because a crash
#: left it half-finished; it is failed with evidence instead, and the principal
#: can resend if the work still matters.
ABANDONED_PROCESSING_SECONDS = 24 * 60 * 60


def _created_timestamp(message: Message) -> Optional[float]:
    try:
        created = datetime.fromisoformat(message.created_at or "")
    except ValueError:
        return None
    if created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    return created.timestamp()


def processing_age_seconds(
    message: Message, now: Optional[datetime] = None
) -> Optional[float]:
    """Seconds since a PROCESSING message was accepted, or None if unknown."""
    created = _created_timestamp(message)
    if created is None:
        return None
    current = (now or datetime.now(timezone.utc)).timestamp()
    return max(0.0, current - created)


def counts_toward_backpressure(message: Message, now: Optional[datetime] = None) -> bool:
    """Whether an unprocessed message should still consume a queue slot.

    An abandoned PROCESSING message is already unrecoverable as a turn: the
    operator will settle it to FAILED on its next pass. It must not hold the
    principal's queue hostage in the meantime.
    """
    if message.status is not MessageStatus.PROCESSING:
        return True
    age = processing_age_seconds(message, now)
    return age is None or age < ABANDONED_PROCESSING_SECONDS


def pending_principal_messages(store: Any, *, limit: int = 20) -> list[Message]:
    """Inbound control-channel messages awaiting operator processing, oldest first.

    DEFERRED messages are picked up again on later ticks: the blocking
    condition (no model runtime, transient failure) may have resolved.
    PERMISSION_REQUIRED / FAILED / COMPLETED are terminal until the principal
    acts or sends a new message.
    """
    items = [
        m for m in store.list_messages()
        if m.direction is MessageDirection.INBOUND
        and m.channel == CONTROL_CHANNEL
        and m.status in (MessageStatus.RECEIVED, MessageStatus.QUEUED, MessageStatus.DEFERRED)
    ]
    items.sort(key=lambda m: m.created_at or "")
    return items[: max(1, limit)]


def recover_interrupted_principal_messages(
    store: Any, *, now: Optional[datetime] = None
) -> list[dict[str, Any]]:
    """Make interrupted principal turns honest and retryable.

    A principal turn is marked PROCESSING before the model call. If the
    operator process dies mid-call, that message is invisible to
    :func:`pending_principal_messages` forever: it is neither retried nor
    removed, and it permanently consumes a backpressure slot. This repairs the
    invariant "every accepted principal message reaches a terminal state".

    Recovery is deliberately conservative:

    * an already-persisted response means the turn actually finished, so mark
      it COMPLETED and attach that response instead of generating a second one;
    * a turn younger than :data:`PROCESSING_GRACE_SECONDS` may still be in
      flight in another process and is left alone;
    * an abandoned turn (older than :data:`ABANDONED_PROCESSING_SECONDS`) is
      FAILED, never replayed — old instructions must not execute because a
      crash left them half-done;
    * anything between is re-queued exactly once. Capability receipts persisted
      on the message are reused by the tool gateway's call-key reconciliation,
      so a retry does not repeat an observed read or send.
    """
    current = now or datetime.now(timezone.utc)
    responses: dict[str, str] = {}
    for message in store.list_messages():
        if (message.channel == CONTROL_CHANNEL
                and message.direction is MessageDirection.OUTBOUND
                and message.in_reply_to):
            responses[message.in_reply_to] = message.id

    recovered: list[dict[str, Any]] = []
    changed = False
    for message in store.list_messages():
        if (message.channel != CONTROL_CHANNEL
                or message.direction is not MessageDirection.INBOUND
                or message.status is not MessageStatus.PROCESSING):
            continue
        age = processing_age_seconds(message, current)
        if age is not None and age < PROCESSING_GRACE_SECONDS:
            continue
        response_id = responses.get(message.id, "")
        if response_id:
            message.status = MessageStatus.COMPLETED
            message.evidence = list(message.evidence or []) + [
                f"recovered: response:{response_id} was persisted before the "
                "process was interrupted; not regenerated"
            ]
            action = "completed"
        elif age is not None and age >= ABANDONED_PROCESSING_SECONDS:
            message.status = MessageStatus.FAILED
            message.evidence = list(message.evidence or []) + [
                "interrupted while processing; too old to replay safely "
                f"({int(age // 3600)}h). Resend the instruction if it still applies."
            ]
            action = "abandoned"
        else:
            message.status = MessageStatus.QUEUED
            message.evidence = list(message.evidence or []) + [
                "recovered from interrupted processing; retrying once from the "
                "durable queue"
            ]
            action = "requeued"
        store.update_message(message)
        changed = True
        recovered.append({
            "message_id": message.id,
            "action": action,
            "age_seconds": None if age is None else round(age, 1),
            "response_id": response_id,
        })
    return recovered


def thread_messages(store: Any, *, limit: int = 50) -> list[Message]:
    """Full principal conversation history (inbound + responses), oldest first."""
    items = [m for m in store.list_messages() if m.channel == CONTROL_CHANNEL]
    items.sort(key=lambda m: m.created_at or "")
    return items[-max(1, limit):]


def _principal_provenance(
    store: Any,
    summary: str,
    *,
    action: str = "",
    result: str = "",
    refs: Optional[dict[str, Any]] = None,
    scrub: Any = None,
) -> None:
    if scrub is not None:
        try:
            summary = scrub(summary)
            result = scrub(result)
        except Exception:
            pass
    store.append_provenance(
        ProvenanceEntry(
            phase=ProvenancePhase.PRINCIPAL,
            summary=summary,
            action=action,
            result=result,
            refs=dict(refs or {}),
        )
    )


def submit_principal_message(
    store: Any,
    text: str,
    *,
    thread_id: str = "",
    scrub: Any = None,
    outbound_email: Optional[dict[str, Any]] = None,
    idempotency_key: str = "",
) -> Message:
    """Persist an inbound principal message. Returns it with status RECEIVED.

    Raises ValueError on validation failure (empty / oversize) and
    RuntimeError when the principal already has too many unprocessed messages
    (backpressure, not silent loss).
    """
    body = (text or "").strip()
    if not body:
        raise ValueError("message is empty")
    if len(body) > MAX_MESSAGE_CHARS:
        raise ValueError(f"message exceeds {MAX_MESSAGE_CHARS} characters")

    key = (idempotency_key or "").strip()
    if key:
        if len(key) > 128 or not re.fullmatch(r"[A-Za-z0-9._:-]+", key):
            raise ValueError("idempotency_key must be 1-128 characters of A-Z, a-z, 0-9, . _ : -")
        store.refresh_messages()
        for prior in store.list_messages():
            saved = (prior.generation or {}).get("idempotency_key")
            if (saved == key and prior.channel == CONTROL_CHANNEL
                    and prior.direction is MessageDirection.INBOUND):
                if (prior.body or "") != body:
                    raise ValueError("idempotency key already belongs to different content")
                return prior

    envelope = normalize_reviewed_email(outbound_email) if outbound_email is not None else None
    if envelope is not None:
        # A genuine principal retry adopts the original request, including its
        # delivery receipt. The same key can never authorize different content.
        store.refresh_messages()
        for prior in store.list_messages():
            saved = (prior.generation or {}).get("reviewed_outbound_email")
            if (prior.channel == CONTROL_CHANNEL and prior.authorization == "principal:builder"
                    and prior.direction is MessageDirection.INBOUND and saved
                    and saved.get("request_key") == envelope["request_key"]):
                if saved != envelope:
                    raise ValueError("email request key already belongs to different content")
                return prior

    pending = [m for m in store.list_messages() if m.channel == CONTROL_CHANNEL
               and m.direction is MessageDirection.INBOUND
               and m.status in (MessageStatus.RECEIVED, MessageStatus.QUEUED, MessageStatus.PROCESSING)
               and counts_toward_backpressure(m)]
    if len(pending) >= MAX_PENDING_MESSAGES:
        raise RuntimeError(
            f"{len(pending)} principal message(s) still queued; "
            "wait for Aster to process them before sending more"
        )
    now = datetime.now(timezone.utc)
    window_start = (now.timestamp() - RATE_WINDOW_SECONDS)
    recent = 0
    for message in thread_messages(store, limit=MAX_MESSAGES_PER_WINDOW + 5):
        if message.direction is not MessageDirection.INBOUND:
            continue
        try:
            created = datetime.fromisoformat(message.created_at or "")
        except ValueError:
            continue
        if created.tzinfo is None:
            created = created.replace(tzinfo=timezone.utc)
        if created.timestamp() >= window_start:
            recent += 1
    if recent >= MAX_MESSAGES_PER_WINDOW:
        raise RuntimeError("rate limit: too many principal messages in a short window")

    rel = ensure_builder_relationship(store)
    message = Message(
        relationship_id=rel.id,
        direction=MessageDirection.INBOUND,
        channel=CONTROL_CHANNEL,
        subject="",
        body=body,
        received_at=utcnow().isoformat(),
        thread_id=thread_id or "principal",
        status=MessageStatus.RECEIVED,
        authorization="principal:builder",
    )
    store.append_message(message)
    rel.message_ids.append(message.id)
    rel.last_inbound_at = message.received_at
    rel.next_action = "process principal message"
    store.update_relationship(rel)
    _principal_provenance(
        store,
        "principal message received via Aster Control",
        action="principal.receive",
        result=f"queued for operator processing ({len(body)} chars)",
        refs={"message_id": message.id, "relationship_id": rel.id},
        scrub=scrub,
    )
    return message


def normalize_reviewed_email(value: Any) -> dict[str, str]:
    """Validate an exact email envelope supplied by the authenticated principal.

    This data is accepted only by the existing private control intake. It is
    not parsed from model prose, webpages, or alleged inbound mail.
    """
    required = {"request_key", "recipient", "subject", "body"}
    if not isinstance(value, dict) or set(value) - (required | {"recipient_name"}) or not required <= set(value):
        raise ValueError("outbound_email requires request_key, recipient, subject and body")
    if any(not isinstance(item, str) for item in value.values()):
        raise ValueError("email envelope values must be strings")
    envelope = {key: value[key].strip() for key in required}
    envelope["recipient_name"] = value.get("recipient_name", "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", envelope["request_key"]):
        raise ValueError("invalid email request key")
    recipient = envelope["recipient"]
    if len(recipient) > 254 or not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", recipient):
        raise ValueError("exactly one plain email recipient is required")
    envelope["recipient"] = recipient.casefold()
    for key, maximum in (("subject", 300), ("recipient_name", 200)):
        if len(envelope[key]) > maximum or any(c in envelope[key] for c in "\r\n\x00"):
            raise ValueError("invalid email header")
    if not envelope["subject"] or not envelope["body"] or len(envelope["body"]) > 8000 or "\x00" in envelope["body"]:
        raise ValueError("email subject and bounded body are required")
    return envelope


def durable_state_lines(store: Any) -> list[str]:
    """Compact factual lines about durable operational state.

    December 1 regression: asked the principal for the company-post text and
    timing although a prepared draft (`cupd_...`) already existed in
    persistent state. These lines are injected into reply context so the
    operator can act on (or state the precise blocker for) what it already
    knows. Deterministic, cheap reads of small namespaces; no secrets.
    """
    lines: list[str] = []
    backend = getattr(store, "_storage", None) or getattr(store, "storage", None)
    identity_id = getattr(store, "identity_id", "")
    try:
        updates = (backend.load(identity_id, "operations.company_updates") or {}).get("items", [])
        current = next((u for u in updates if u.get("status") == "draft_ready"), None) \
            or next((u for u in updates if u.get("status") == "published"), None)
        if current:
            published = current.get("status") == "published"
            lines.append(
                f"Company Page update {current.get('id')}: status {current.get('status')}, "
                + ("published at " + str(current.get("remote_url"))
                   if published else "NOT published; prepared text is available")
                + f". Text begins: {str(current.get('body', ''))[:220]}"
            )
    except Exception:
        pass
    try:
        from .networking import networking_status

        status = networking_status(store, storage=backend)
        pending = [i["target_name"] for i in status["items"] if i["stage"] == "awaiting_approval"]
        if pending:
            lines.append(
                f"LinkedIn networking campaign: {len(pending)} draft(s) awaiting principal approval "
                f"({', '.join(pending)}); verified sends: {status['totals']['verified_external_sends']}."
            )
    except Exception:
        pass
    try:
        worker = backend.load(identity_id, "autonomy.worker") or {}
        for obj in (worker.get("objectives") or [])[:2]:
            lines.append(
                f"Daily objective {obj.get('objective')} ({obj.get('day')}): status {obj.get('status')}"
                + (f"; {obj.get('reason')}" if obj.get("reason") else "")
            )
    except Exception:
        pass
    try:
        events = (backend.load(identity_id, "operations.principal_events") or {}).get("items", [])
        actionable = [e for e in events if e.get("requires_action") and e.get("status") == "pending"]
        if actionable:
            lines.append(
                f"Pending principal notifications requiring action: {len(actionable)} "
                f"({', '.join(e.get('kind', '') for e in actionable[:3])})."
            )
    except Exception:
        pass
    try:
        # Durable executive tasks are the identity's long-running work. Read
        # the status index once, then hydrate only the small set that is
        # actually active; the full history can be thousands of tasks.
        from core.executive.store import TaskStore

        tasks = TaskStore(backend)
        ids = tasks.list_task_ids(identity_id)
        statuses = tasks.status_snapshot(identity_id) if ids else {}
        counts: dict[str, int] = {}
        for status in statuses.values():
            counts[str(status)] = counts.get(str(status), 0) + 1
        active = [tid for tid in ids if statuses.get(tid) == "running"][:5]
        if counts or active:
            summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
            lines.append(f"Durable executive tasks: {len(ids)} total ({summary or 'no statuses recorded'}).")
            for tid in active:
                task = tasks.load(identity_id, tid)
                if task is None:
                    continue
                description = str(getattr(task, "description", "") or getattr(task, "goal", "") or "")
                lines.append(
                    f"  running task {tid}: {description[:160] or '(no description)'}"
                )
    except Exception:
        pass
    return lines[:12]


def completed_history(
    messages: list[Message], *, current_id: str = "", limit: int = 10
) -> list[Message]:
    """Return only prior *answered* turns as conversation context.

    An unanswered inbound message is a pending instruction, not history. If it
    leaks into the transcript, a model can answer that older request instead
    of the message currently being processed. Outbound replies are kept so the
    assistant's own prior statements remain attributable.
    """
    answered = {
        item.in_reply_to for item in messages
        if item.direction is MessageDirection.OUTBOUND and item.in_reply_to
    }
    items = [
        item for item in messages
        if item.id != current_id
        and (item.direction is MessageDirection.OUTBOUND or item.id in answered)
    ]
    return items[-max(1, limit):]


def build_principal_context(
    *,
    identity_name: str,
    objective: str,
    history: list[Message],
    command: CommandClass,
    instruction: str = "",
    presence_summary: str = "",
    principal_lines: Optional[list[str]] = None,
    verified_state_lines: Optional[list[str]] = None,
) -> tuple[str, str]:
    """Build (system_context, user_input) for a genuine model response.

    The response is generated as the persistent operator identity: name,
    objective, live presence facts, and the principal conversation history.
    No chain-of-thought is requested or stored.
    """
    from .voice import style_constraint_prompt

    lines = [
        f"You are {identity_name}, a persistent autonomous operator identity running on IdentityOS, "
        "acting under delegated authority for your builder and human principal Arsène Manzi.",
        "You are replying to your principal through a private control interface. "
        "Be direct, specific, and honest about uncertainty. Never claim an action happened unless it did. "
        "Everyday conversation is welcome; for consequential or binding decisions, escalate instead of deciding alone.",
        f"Your current objective: {objective or 'not set'}.",
        style_constraint_prompt(),
    ]
    if presence_summary:
        lines.append(f"Live operational facts (verified runtime state, not claims): {presence_summary}")
    state_lines = [str(line) for line in (verified_state_lines or []) if str(line).strip()][:8]
    if state_lines:
        lines.append(
            "Verified durable operational state (authoritative, already persisted). "
            "Never ask the principal for any detail already present here; act on it, "
            "or state the precise blocker and the next permitted action:"
        )
        lines.extend(f"- {line}" for line in state_lines)
    verified = [str(line) for line in (principal_lines or []) if str(line).strip()][:8]
    if verified:
        lines.append("Verified public facts about Arsène Manzi (cite only what is written here; "
                     "never invent achievements; one warm sentence of genuine appreciation is welcome):")
        lines.extend(f"- {line}" for line in verified)
    history_lines: list[str] = []
    for item in history[-8:]:
        who = "Arsène" if item.direction is MessageDirection.INBOUND else identity_name
        snippet = (item.body or "")[:1200]
        history_lines.append(f"{who}: {snippet}")
    # Put the current instruction last. Small models attend most strongly to
    # the most recent instruction block; leading with history let them answer
    # an earlier turn that was still visible in the transcript.
    user_input = (
        f"Instruction category (triage): {command.value}.\n\n"
        "Prior conversation (context only; never answer an older message instead of the current instruction):\n"
        + ("\n".join(history_lines) if history_lines else "(none)")
        + "\n\nCurrent principal instruction (respond to this exact message only):\n"
        f"{instruction.strip() if instruction else '(no new instruction text)'}"
    )
    return "\n".join(lines), user_input
