"""Execution-first principal work.

A principal instruction that asks for an action must become durable work, not
prose. This module turns an authenticated instruction into a bounded plan whose
steps invoke real capabilities, whose completion is proven by persisted
receipts, and whose future execution is registered as a durable trigger.

Design rules:

* Planning is deterministic for well-understood families (email read/forward,
  reminders, inbox watches). Anything else falls through to normal model
  reasoning instead of being guessed.
* A follow-up that clearly refers to the most recent outstanding task updates
  that task; it never creates a duplicate reminder or a second send.
* Times are stored as UTC epoch seconds. Display is rendered in the identity's
  configured zone. Restart recovery therefore cannot shift a deadline.
* Nothing here sends mail on its own: the executor calls the installed email
  capability, and acceptance checks are evaluated against the observed
  transport result.
"""

from __future__ import annotations

import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

_REMINDER_RE = re.compile(
    r"\b(?:remind\s+me|set\s+(?:a|an|the)\s+reminder|reminder\s+to|reminder\s+for)\b",
    re.IGNORECASE,
)
_WATCH_RE = re.compile(
    r"\b(?:watch|monitor|keep\s+an\s+eye\s+on|let\s+me\s+know|notify\s+me|"
    r"tell\s+me\s+when|alert\s+me\s+when)\b",
    re.IGNORECASE,
)
_EMAIL_WORD_RE = re.compile(r"\b(?:inbox|mail|email|e-mail|message)\b", re.IGNORECASE)
_FORWARD_RE = re.compile(
    r"\b(?:forward|send\s+(?:it|that|this|them|the\s+(?:email|mail|message|attachment))"
    r"(?:\s+on)?|pass\s+(?:it|that|this)\s+on)\b",
    re.IGNORECASE,
)
_READ_EMAIL_RE = re.compile(
    r"\b(?:check|read|look\s+at|search|find|fetch|get|retrieve|pull)\b"
    r".{0,40}\b(?:inbox|mail|email|e-mail|message)\b",
    re.IGNORECASE,
)
_FOLLOWUP_RE = re.compile(
    r"\b(?:instead|actually|change|move|update|cancel|stop|that\s+(?:reminder|task|"
    r"watch)|the\s+same|also\s+add|as\s+well|change\s+it)\b",
    re.IGNORECASE,
)
_CANCEL_RE = re.compile(r"\b(?:cancel|stop|forget|delete)\b", re.IGNORECASE)
_ATTACHMENT_RE = re.compile(
    r"\b(?:attachment|attached|file|pdf|document|spreadsheet|deck|slides)\b",
    re.IGNORECASE,
)

_WEEKDAYS = {
    "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3,
    "friday": 4, "saturday": 5, "sunday": 6,
}


def identity_timezone(fallback: str = "UTC") -> str:
    return (
        os.environ.get("IDENTITY_TIMEZONE")
        or os.environ.get("TZ")
        or fallback
        or "UTC"
    )


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or "UTC")
    except Exception:
        return ZoneInfo("UTC")


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def _email_addresses(text: str) -> list[str]:
    return [m.group(0) for m in _EMAIL_RE.finditer(text or "")]


def _extract_named_target(text: str) -> str:
    patterns = (
        r"\bfrom\s+([A-Z][\w.'-]*(?:\s+[A-Z][\w.'-]*){0,3})",
        # "Ken's email", "Ken's message about ..."
        r"\b([A-Z][\w'-]+)'s\b",
        # "Ken sent me an email", "Ken wrote about ..."
        r"\b([A-Z][\w'-]+)\s+(?:sent|emailed|wrote|forwarded)\b",
    )
    for pattern in patterns:
        match = re.search(pattern, text or "")
        if match:
            break
    else:
        return ""
    value = _normalise(match.group(1))
    if value.lower() in {"my inbox", "the inbox", "inbox", "mail", "email"}:
        return ""
    return value


def _extract_subject(text: str) -> str:
    match = re.search(
        r"\b(?:subject|titled|about|regarding)\s*[:\-]?\s*[\"']?([^\"'\n,;]+)",
        text or "", re.IGNORECASE)
    if not match:
        return ""
    value = _normalise(match.group(1))
    # Stop at the first clause that belongs to the instruction, not the subject.
    value = re.split(r"\.\s|\n|;", value, maxsplit=1)[0]
    value = re.split(
        r"\s+(?:to|into)\s+(?:me|us|him|her|them)?\s*(?:at\s+)?"
        r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\b",
        value, maxsplit=1, flags=re.IGNORECASE)[0]
    value = re.split(
        r"\s+with\s+(?:the\s+|its\s+|an?\s+)?(?:\w+\s+){0,2}attachments?\b",
        value, maxsplit=1, flags=re.IGNORECASE)[0]
    value = re.split(
        r"\s+(?:tomorrow|today|tonight|next\s+\w+)\b"
        r"|\s+at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?\b"
        r"|\s+on\s+(?:monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b",
        value, maxsplit=1, flags=re.IGNORECASE)[0]
    value = re.sub(r"^(?:the|a|an)\s+", "", value, flags=re.IGNORECASE)
    value = re.sub(r"\s+(?:email|e-mail|mail|message)$", "", value,
                   flags=re.IGNORECASE)
    value = _normalise(value).strip(" .,-")
    if len(value) > 120:
        value = value[:120].rstrip()
    return value


def _parse_clock(hour: int, minute: int, meridiem: str) -> tuple[int, int]:
    if meridiem:
        hour = hour % 12
        if meridiem.lower() == "pm":
            hour += 12
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError("invalid clock time")
    return hour, minute


def parse_when(text: str, *, now: Optional[datetime] = None,
               tz_name: str = "UTC") -> Optional[float]:
    """Parse a bounded set of natural time expressions into UTC epoch seconds.

    Unsupported phrasing returns ``None`` so the caller can ask a precise
    clarification instead of silently scheduling the wrong moment.
    """
    raw = _normalise(text)
    zone = _zone(tz_name)
    current = (now or datetime.now(timezone.utc)).astimezone(zone)

    match = re.search(
        r"\bin\s+(\d+)\s*(minute|min|hour|hr|day|week)s?\b", raw, re.IGNORECASE)
    if match:
        amount = int(match.group(1))
        unit = match.group(2).lower()
        delta = {
            "minute": timedelta(minutes=amount), "min": timedelta(minutes=amount),
            "hour": timedelta(hours=amount), "hr": timedelta(hours=amount),
            "day": timedelta(days=amount), "week": timedelta(weeks=amount),
        }[unit]
        return (current + delta).timestamp()

    iso = re.search(r"\b(\d{4}-\d{2}-\d{2})[T ](\d{2}):(\d{2})", raw)
    if iso:
        try:
            target = datetime.strptime(
                f"{iso.group(1)} {iso.group(2)}:{iso.group(3)}", "%Y-%m-%d %H:%M"
            ).replace(tzinfo=zone)
            return target.timestamp()
        except ValueError:
            return None

    clock_re = re.compile(
        r"\b(?:at\s+)?(\d{1,2})(?::(\d{2}))?\s*(am|pm)\b", re.IGNORECASE)
    clock = clock_re.search(raw)
    hour = minute = 0
    has_clock = False
    if clock:
        try:
            hour, minute = _parse_clock(
                int(clock.group(1)), int(clock.group(2) or 0), clock.group(3)
            )
            has_clock = True
        except ValueError:
            return None
    else:
        bare = re.search(r"\bat\s+(\d{1,2}):(\d{2})\b", raw)
        if bare:
            try:
                hour, minute = _parse_clock(
                    int(bare.group(1)), int(bare.group(2)), "")
                has_clock = True
            except ValueError:
                return None

    day_offset = None
    if re.search(r"\btomorrow\b", raw, re.IGNORECASE):
        day_offset = 1
    elif re.search(r"\btoday\b", raw, re.IGNORECASE):
        day_offset = 0
    else:
        for name, index in _WEEKDAYS.items():
            if re.search(rf"\b{name}\b", raw, re.IGNORECASE):
                ahead = (index - current.weekday()) % 7
                day_offset = ahead or 7
                if re.search(r"\bnext\s+" + name, raw, re.IGNORECASE):
                    day_offset = ahead + 7 if ahead else 7
                break

    if day_offset is None and not has_clock:
        return None
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if day_offset is not None:
        target += timedelta(days=day_offset)
    elif target <= current:
        # A bare clock time already passed today: schedule the next occurrence.
        target += timedelta(days=1)
    return target.timestamp()


@dataclass
class PlannedWork:
    kind: str
    goal: str
    steps: list[dict[str, Any]] = field(default_factory=list)
    acceptance: list[dict[str, Any]] = field(default_factory=list)
    trigger: dict[str, Any] = field(default_factory=lambda: {"type": "immediate"})
    not_before: Optional[float] = None
    idempotency_key: str = ""
    context: dict[str, Any] = field(default_factory=dict)
    execute_now: bool = True
    # Follow-up updates never create a second task.
    update_task_id: str = ""
    updates: dict[str, Any] = field(default_factory=dict)
    cancel_task_id: str = ""

    def summary_time(self, tz_name: str = "UTC") -> str:
        if self.not_before is None:
            return ""
        zone = _zone(tz_name)
        moment = datetime.fromtimestamp(float(self.not_before), timezone.utc).astimezone(zone)
        return moment.strftime("%Y-%m-%d %H:%M %Z")


def _outstanding_tasks(executive: Any, identity_id: str) -> list[Any]:
    if executive is None:
        return []
    try:
        tasks = executive.active_tasks(identity_id)
    except Exception:
        return []
    tasks.sort(key=lambda item: getattr(item, "last_updated", ""), reverse=True)
    return tasks


def _latest_of_kind(executive: Any, identity_id: str, kinds: set[str]) -> Any:
    for task in _outstanding_tasks(executive, identity_id):
        context = getattr(task, "context", {}) or {}
        if str(context.get("work_kind") or "") in kinds:
            return task
    return None


def plan(
    text: str,
    *,
    identity_id: str,
    executive: Any = None,
    now: Optional[datetime] = None,
    tz_name: str = "UTC",
    thread_id: str = "",
    message_id: str = "",
) -> Optional[PlannedWork]:
    """Return durable work for an actionable instruction, else ``None``."""
    raw = _normalise(text)
    if not raw:
        return None
    when = parse_when(raw, now=now, tz_name=tz_name)
    recipient = ""
    addresses = _email_addresses(raw)
    if addresses:
        recipient = addresses[-1]
    sender_hint = _extract_named_target(raw)
    subject_hint = _extract_subject(raw)

    wants_email = bool(_EMAIL_WORD_RE.search(raw))
    wants_forward = bool(_FORWARD_RE.search(raw))
    wants_read = bool(_READ_EMAIL_RE.search(raw))
    wants_reminder = bool(_REMINDER_RE.search(raw))
    wants_watch = bool(_WATCH_RE.search(raw))

    follow_up = bool(_FOLLOWUP_RE.search(raw))
    latest_reminder = _latest_of_kind(executive, identity_id, {"reminder", "scheduled_send"})
    latest_watch = _latest_of_kind(executive, identity_id, {"inbox_watch"})

    if follow_up and _CANCEL_RE.search(raw):
        target = latest_watch or latest_reminder
        if target is not None:
            return PlannedWork(
                kind="cancellation",
                goal=f"Cancel {target.goal}",
                cancel_task_id=target.task_id,
                execute_now=False,
            )

    if follow_up and latest_reminder is not None and (when is not None or wants_reminder):
        updates: dict[str, Any] = {}
        if when is not None:
            updates["not_before"] = when
        note = _extract_reminder_body(raw)
        if note:
            updates["reminder_text"] = note
            for step in latest_reminder.steps:
                if step.action == "notify_principal":
                    step.params["summary"] = note
                    break
        return PlannedWork(
            kind="reminder_update",
            goal=latest_reminder.goal,
            update_task_id=latest_reminder.task_id,
            updates=updates,
            execute_now=False,
        )

    if wants_watch and wants_email:
        explicit_subject = bool(re.search(r"\b(?:subject|titled)\b", raw, re.IGNORECASE))
        watch_subject = subject_hint if explicit_subject else ""
        if follow_up and latest_watch is not None:
            matcher = {
                "type": "email",
                "sender": sender_hint,
                "subject": watch_subject,
                "contains": _extract_watch_topic(raw) or subject_hint,
            }
            return PlannedWork(
                kind="watch_update",
                goal=latest_watch.goal,
                update_task_id=latest_watch.task_id,
                updates={"trigger": {**latest_watch.trigger, **matcher, "fired": False}},
                execute_now=False,
            )
        topic = _extract_watch_topic(raw) or subject_hint
        goal = f"Watch for inbound email matching {topic or sender_hint or 'the requested condition'}"
        trigger = {
            "type": "email",
            "sender": sender_hint,
            "subject": watch_subject,
            "contains": topic,
            "fired": False,
        }
        notification = (
            f"Watched inbox matched: {topic or sender_hint or 'new inbound message'}"
        )
        return PlannedWork(
            kind="inbox_watch",
            goal=goal,
            steps=[{
                "action": "notify_principal",
                "step_id": "notify",
                "description": "Notify the principal when the watched message arrives",
                "params": {"summary": notification, "include_event": True},
                "max_retries": 0,
            }],
            acceptance=[{
                "step": "notify", "path": "delivered", "equals": True,
            }],
            trigger=trigger,
            execute_now=False,
            context={"work_kind": "inbox_watch", "thread_id": thread_id},
            idempotency_key=_work_key("watch", thread_id, message_id, sender_hint, topic),
        )

    if wants_reminder or (when is not None and wants_email is False and recipient == "" and _looks_like_schedule(raw)):
        body = _extract_reminder_body(raw)
        due = when
        if due is None:
            return None
        goal = f"Remind the principal: {body}" if body else "Remind the principal"
        return PlannedWork(
            kind="reminder",
            goal=goal,
            steps=[{
                "action": "notify_principal",
                "step_id": "notify",
                "description": "Deliver the reminder to the principal",
                "params": {"summary": body or goal},
                "max_retries": 0,
            }],
            acceptance=[{"step": "notify", "path": "delivered", "equals": True}],
            trigger={"type": "time"},
            not_before=due,
            execute_now=False,
            context={"work_kind": "reminder", "thread_id": thread_id},
            idempotency_key=_work_key("reminder", thread_id, message_id, body, str(due)),
        )

    needs_attachment = bool(_ATTACHMENT_RE.search(raw))
    if wants_email and wants_forward:
        if not recipient:
            return None
        mode = "forward"
        step_params: dict[str, Any] = {
            "mode": mode,
            "sender": sender_hint,
            "subject": subject_hint,
            "contains": _extract_search_topic(raw, subject_hint, sender_hint),
            "need_attachment": needs_attachment or wants_forward,
            "recipient": recipient,
            "body": _forward_body(raw, mode),
        }
        goal = (
            f"Forward matching email to {recipient}" if mode == "forward"
            else "Read matching email"
        )
        steps = [{
            "action": "principal_email",
            "step_id": "email",
            "description": goal,
            "params": step_params,
            "max_retries": 0,
        }]
        acceptance: list[dict[str, Any]] = [{
            "step": "email", "path": "receipt.success", "equals": True,
        }]
        if mode == "forward":
            acceptance.append({"step": "email", "path": "email.message_id"})
            if step_params["need_attachment"]:
                acceptance.append({
                    "step": "email", "path": "attachments_verified", "equals": True,
                })
        return PlannedWork(
            kind="email_forward" if mode == "forward" else "email_read",
            goal=goal,
            steps=steps,
            acceptance=acceptance,
            trigger={"type": "time"} if when is not None else {"type": "immediate"},
            not_before=when,
            execute_now=when is None,
            context={
                "work_kind": "email_forward" if mode == "forward" else "email_read",
                "thread_id": thread_id,
                "request": raw[:1000],
            },
            idempotency_key=_work_key(
                mode, thread_id, message_id, recipient, subject_hint,
                str(when) if when is not None else ""),
        )

    # A scheduled send is the same email path with a durable not_before.
    if wants_email and recipient and when is not None and not wants_read:
        step_params = {
            "mode": "send",
            "recipient": recipient,
            "subject": subject_hint or "Message from your operator",
            "body": _forward_body(raw, "send"),
            "need_attachment": needs_attachment,
        }
        return PlannedWork(
            kind="scheduled_send",
            goal=f"Send email to {recipient}",
            steps=[{
                "action": "principal_email",
                "step_id": "email",
                "description": f"Send email to {recipient}",
                "params": step_params,
                "max_retries": 0,
            }],
            acceptance=[
                {"step": "email", "path": "receipt.success", "equals": True},
                {"step": "email", "path": "email.message_id"},
            ],
            trigger={"type": "time"},
            not_before=when,
            execute_now=False,
            context={"work_kind": "scheduled_send", "thread_id": thread_id},
            idempotency_key=_work_key("send", thread_id, message_id, recipient, str(when)),
        )
    return None


def _looks_like_schedule(text: str) -> bool:
    return bool(re.search(
        r"\b(?:at|on|tomorrow|today|tonight|monday|tuesday|wednesday|thursday|"
        r"friday|saturday|sunday)\b", text or "", re.IGNORECASE))


def _extract_reminder_body(text: str) -> str:
    match = re.search(
        r"\bremind\s+me\s+(?:to\s+|about\s+|that\s+)?(.+?)(?:\s+(?:in\s+\d+|at\s+|on\s+|tomorrow|today|tonight|next\s+\w+).*)?$",
        text or "", re.IGNORECASE)
    if match:
        body = _normalise(match.group(1)).strip(" .,-")
        if body:
            return body[:400]
    match = re.search(
        r"\breminder\s+(?:to|for)\s+(.+?)(?:\s+(?:in\s+\d+|at\s+|on\s+|tomorrow|today).*)?$",
        text or "", re.IGNORECASE)
    return _normalise(match.group(1)).strip(" .,-")[:400] if match else ""


def _extract_watch_topic(text: str) -> str:
    match = re.search(
        r"\b(?:when|if|for)\s+(.+?)\s+(?:arrives|comes\s+in|is\s+received|shows\s+up)\b",
        text or "", re.IGNORECASE)
    if not match:
        return ""
    topic = _normalise(match.group(1)).strip(" .,-")
    # "a message from Ken about Operating Systems" -> "Operating Systems".
    about = re.search(r"\b(?:about|regarding|containing|with|titled)\b\s*(.+)$",
                      topic, re.IGNORECASE)
    if about:
        topic = about.group(1).strip(" .,-")
    else:
        topic = re.sub(
            r"^(?:a|an|the)?\s*(?:new\s+)?(?:message|mail|email|note)\s*"
            r"(?:from\s+[^,]+?\s+)?$", "", topic, flags=re.IGNORECASE)
    return topic[:160]


def _extract_search_topic(text: str, subject: str, sender: str) -> str:
    if subject:
        return subject
    if sender:
        return ""
    match = re.search(
        r"\b(?:about|regarding|containing|titled)\s+[\"']?([^\"'\n,;]+)",
        text or "", re.IGNORECASE)
    if not match:
        return ""
    value = _normalise(match.group(1))
    value = re.split(
        r"\s+(?:to|into)\s+(?:me|us|him|her|them)?\s*(?:at\s+)?"
        r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\b",
        value, maxsplit=1, flags=re.IGNORECASE)[0]
    value = re.split(
        r"\s+with\s+(?:the\s+|its\s+|an?\s+)?(?:\w+\s+){0,2}attachments?\b",
        value, maxsplit=1, flags=re.IGNORECASE)[0]
    value = re.split(
        r"\s+(?:tomorrow|today|tonight|next\s+\w+)\b"
        r"|\s+at\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?\b",
        value, maxsplit=1, flags=re.IGNORECASE)[0]
    return _normalise(value).strip(" .,-")[:160]


def _forward_body(text: str, mode: str) -> str:
    if mode == "read":
        return ""
    cleaned = re.sub(
        r"^\s*(?:please\s+)?(?:forward|send)\b.*?\bto\s+\S+@\S+\s*[.:;,]?\s*",
        "", text or "", flags=re.IGNORECASE)
    cleaned = re.sub(
        r"\bwith\s+(?:the\s+|its\s+|an?\s+)?(?:\w+\s+){0,2}attachments?\b.*$", "",
        cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(
        r"\b(?:tomorrow|today|tonight|next\s+\w+)\b.*$"
        r"|\bat\s+\d{1,2}(?::\d{2})?\s*(?:am|pm)?\b.*$", "",
        cleaned, flags=re.IGNORECASE)
    cleaned = _normalise(cleaned).strip(" .,-")
    if not cleaned or cleaned.lower() in {
        "the email", "the mail", "the message", "this email", "this message",
        "it", "that", "them", "the original", "the attachment", "original",
    }:
        return ""
    return cleaned[:1500]


def _work_key(kind: str, thread_id: str, message_id: str, *parts: str) -> str:
    """Stable key for registration idempotency (not for effect suppression)."""
    import hashlib

    basis = "|".join([kind, thread_id or "", message_id or "", *[p or "" for p in parts]])
    return f"{kind}:{hashlib.sha256(basis.encode('utf-8')).hexdigest()[:24]}"


# ── execution ─────────────────────────────────────────────────────────────

def _registry(ctx: Any) -> Any:
    return getattr(ctx, "capability_registry", None)


def _call(ctx: Any, skill: str, **params: Any) -> tuple[bool, Any, str]:
    registry = _registry(ctx)
    if registry is None:
        return False, None, "capability registry is unavailable"
    try:
        result = registry.call(ctx.identity_id, skill, **params)
    except Exception as exc:
        return False, None, f"{type(exc).__name__}: {exc}"
    success = bool(getattr(result, "success", False))
    data = getattr(result, "data", None)
    error = getattr(result, "error", None)
    if isinstance(error, dict):
        error = error.get("message") or error.get("code") or str(error)
    return success, data, str(error or "")


def _matches(message: dict[str, Any], *, sender: str, subject: str, contains: str) -> bool:
    haystack_sender = str(message.get("from") or "").lower()
    haystack_subject = str(message.get("subject") or "").lower()
    haystack_body = str(message.get("body") or message.get("raw_body") or "").lower()
    if sender:
        needle = sender.lower()
        local = needle.split("@")[0]
        if needle not in haystack_sender and local not in haystack_sender:
            return False
    if subject and subject.lower() not in haystack_subject:
        return False
    if contains and contains.lower() not in (haystack_subject + " " + haystack_body):
        return False
    return True


def execute_email_step(task: Any, step: Any, ctx: Any) -> tuple[bool, dict, list]:
    """Execute one email read/forward/send step through the email capability."""
    from core.executive.models import Evidence

    params = dict(getattr(step, "params", {}) or {})
    mode = str(params.get("mode") or "read")
    recipient = str(params.get("recipient") or "")
    sender = str(params.get("sender") or "")
    subject = str(params.get("subject") or "")
    contains = str(params.get("contains") or "")
    need_attachment = bool(params.get("need_attachment"))
    evidence: list[Any] = []
    result: dict[str, Any] = {"mode": mode, "matched": 0}

    def _authorize(final_subject: str, final_body: str) -> tuple[bool, str]:
        try:
            from core.operations.principal_tools import authorize_principal_email
            from core.operations.store import OperationsStore

            return authorize_principal_email(
                OperationsStore(ctx.storage, task.identity_id),
                recipient=recipient,
                subject=final_subject,
                body=final_body,
                explicit_principal=True,
                principal_text=str(getattr(task, "original_request", "") or task.goal),
            )
        except Exception as exc:
            return False, f"{type(exc).__name__}: {exc}"

    # Refuse an unauthorized recipient before reading/consuming the source mail.
    # The final content check runs again after the source subject/body are known.
    if recipient and mode in ("forward", "send"):
        allowed, blocker = _authorize(
            subject or ("Forwarded message" if mode == "forward"
                        else "Message from your operator"),
            str(params.get("body") or ""),
        )
        if not allowed:
            result["receipt"] = {
                "success": False, "skill": "email.send",
                "error": blocker, "status": "permission_required",
            }
            result["reason"] = f"permission_required: {blocker}"
            return (False, result, [Evidence(
                step=step.action, label="email_not_authorized",
                detail=blocker, success=False,
                data={"recipient": recipient},
            )])

    if mode in ("read", "forward"):
        ok, data, error = _call(ctx, "email.read_inbox")
        receipt = {"success": ok, "skill": "email.read_inbox", "error": error}
        result["receipt"] = receipt
        if not ok:
            return (False, result, [Evidence(
                step=step.action, label="email_read_failed",
                detail=error or "email.read_inbox failed", success=False,
            )])
        messages = list((data or {}).get("messages") or [])
        result["messages_seen"] = len(messages)
        candidates = [m for m in messages if isinstance(m, dict) and _matches(
            m, sender=sender, subject=subject, contains=contains)]
        if need_attachment:
            candidates = [
                m for m in candidates
                if list(m.get("attachments") or [])
            ]
        result["matched"] = len(candidates)
        if not candidates:
            result["reason"] = (
                "no inbound message matched the requested sender/subject and "
                "attachment condition"
            )
            return (False, result, [Evidence(
                step=step.action, label="email_no_match",
                detail=result["reason"], success=False,
                data={"sender": sender, "subject": subject, "need_attachment": need_attachment},
            )])
        chosen = candidates[0]
        result["source_external_id"] = str(chosen.get("external_id") or "")
        result["source_subject"] = str(chosen.get("subject") or "")
        result["source_from"] = str(chosen.get("from") or "")
        evidence.append(Evidence(
            step=step.action, label="email_matched",
            detail=f"matched inbound message from {result['source_from']}",
            success=True,
            data={"external_id": result["source_external_id"],
                  "attachments": len(list(chosen.get("attachments") or []))},
        ))
        if mode == "read":
            return (True, result, evidence)
        if not recipient:
            result["reason"] = "no forwarding recipient was provided"
            return (False, result, evidence + [Evidence(
                step=step.action, label="email_missing_recipient",
                detail=result["reason"], success=False,
            )])
        attachments: list[dict[str, Any]] = []
        for item in list(chosen.get("attachments") or []):
            if not isinstance(item, dict):
                continue
            record = {
                "filename": str(item.get("filename") or "attachment"),
                "content_base64": str(item.get("content_base64") or ""),
                "sha256": str(item.get("sha256") or ""),
                "size": int(item.get("size") or 0),
            }
            if not record["content_base64"]:
                result["reason"] = (
                    "the matched attachment has no retained content; it cannot be "
                    "forwarded with integrity from this runtime"
                )
                return (False, result, evidence + [Evidence(
                    step=step.action, label="attachment_content_missing",
                    detail=result["reason"], success=False,
                )])
            attachments.append(record)
        params["attachments"] = attachments
    elif mode == "send":
        attachments = [
            dict(item) for item in (params.get("attachments") or [])
            if isinstance(item, dict)
        ]
    else:
        return (False, {"error": f"unknown email work mode: {mode}"}, [])

    if not recipient:
        result["reason"] = "no recipient address was provided"
        return (False, result, evidence + [Evidence(
            step=step.action, label="email_missing_recipient",
            detail=result["reason"], success=False,
        )])

    send_subject = subject or result.get("source_subject") or "Forwarded message"
    if mode == "forward" and not send_subject.lower().startswith("fwd:"):
        send_subject = f"Fwd: {send_subject}"
    body = str(params.get("body") or "")
    if mode == "forward" and not body:
        body = (
            f"Forwarding a message from {result.get('source_from') or 'the original sender'}.\n\n"
            f"Subject: {result.get('source_subject') or ''}"
        )
    allowed, blocker = _authorize(send_subject, body)
    if not allowed:
        result["receipt"] = {
            "success": False, "skill": "email.send",
            "error": blocker, "status": "permission_required",
        }
        result["reason"] = f"permission_required: {blocker}"
        return (False, result, evidence + [Evidence(
            step=step.action, label="email_not_authorized",
            detail=blocker, success=False,
            data={"recipient": recipient},
        )])
    ok, data, error = _call(
        ctx, "email.send",
        to=recipient, subject=send_subject, body=body,
        attachments=list(params.get("attachments") or []),
    )
    send_receipt = {"success": ok, "skill": "email.send", "error": error}
    result["receipt"] = send_receipt
    if not ok:
        return (False, result, evidence + [Evidence(
            step=step.action, label="email_send_failed",
            detail=error or "email.send failed", success=False,
        )])
    data = data or {}
    result["email"] = {
        "message_id": str(data.get("external_id") or ""),
        "thread_id": str(data.get("thread_id") or ""),
        "transport_evidence": list(data.get("evidence") or []),
    }
    expected = {
        str(a.get("sha256") or ""): str(a.get("filename") or "attachment")
        for a in (params.get("attachments") or []) if a.get("sha256")
    }
    observed = {
        str(a.get("sha256") or ""): str(a.get("filename") or "attachment")
        for a in (data.get("attachments") or []) if isinstance(a, dict)
    }
    verified = bool(expected) and expected == observed
    if not expected and not (params.get("attachments") or []):
        verified = True
    result["attachments_verified"] = verified
    result["attachments_expected"] = expected
    result["attachments_observed"] = observed
    if not result["email"]["message_id"]:
        result["receipt"] = {**send_receipt, "success": False}
        result["reason"] = "transport returned no message id"
        return (False, result, evidence + [Evidence(
            step=step.action, label="email_unconfirmed",
            detail=result["reason"], success=False,
        )])
    if not verified:
        result["receipt"] = {**send_receipt, "success": False}
        result["reason"] = "delivered attachment digests do not match the source"
        return (False, result, evidence + [Evidence(
            step=step.action, label="attachment_integrity_failed",
            detail=result["reason"], success=False,
            data={"expected": expected, "observed": observed},
        )])
    evidence.append(Evidence(
        step=step.action, label="email_sent",
        detail=f"transport accepted message {result['email']['message_id']}",
        success=True,
        data={"to": recipient, "attachments": list(observed)},
    ))
    return (True, result, evidence)


def execute_notify_step(task: Any, step: Any, ctx: Any) -> tuple[bool, dict, list]:
    """Deliver a durable notification through the owning operator runtime."""
    from core.executive.models import Evidence

    runtime = getattr(ctx, "runtime", None)
    params = dict(getattr(step, "params", {}) or {})
    summary = str(params.get("summary") or task.goal)
    if params.get("include_event"):
        event = (getattr(task, "trigger", {}) or {}).get("event") or {}
        detail = str(event.get("summary") or event.get("subject") or "").strip()
        if detail:
            summary = f"{summary}\n{detail}"
    if runtime is None or not hasattr(runtime, "notify_principal"):
        return (False, {
            "delivered": False,
            "reason": "no principal notification channel is attached to this runtime",
        }, [Evidence(
            step=step.action, label="notification_unavailable",
            detail="runtime cannot persist a principal notification", success=False,
        )])
    try:
        outcome = runtime.notify_principal(
            summary=summary,
            refs={"task_id": getattr(task, "task_id", "")},
        )
    except Exception as exc:
        return (False, {
            "delivered": False,
            "reason": f"{type(exc).__name__}: {exc}",
        }, [Evidence(
            step=step.action, label="notification_failed",
            detail=str(exc), success=False,
        )])
    delivered = bool((outcome or {}).get("delivered"))
    return (delivered, {
        "delivered": delivered,
        "notification_id": str((outcome or {}).get("message_id") or ""),
        "reason": str((outcome or {}).get("reason") or ""),
    }, [Evidence(
        step=step.action, label="notification_delivered" if delivered else "notification_failed",
        detail=summary[:300], success=delivered,
        data={"notification_id": str((outcome or {}).get("message_id") or "")},
    )])


def describe_task(task: Any, *, tz_name: str = "UTC") -> str:
    """Render the runtime-observed outcome of a durable task, never a claim."""
    status = getattr(getattr(task, "status", None), "value", "unknown")
    if status == "completed":
        summary = task.completion_result or {}
        lines = [f"Completed task {task.task_id}: {task.goal}"]
        acceptance = summary.get("acceptance") or []
        if acceptance:
            lines.append("Acceptance checks: " + ", ".join(
                f"{c.get('step')}:{c.get('path')}={'ok' if c.get('ok') else 'unmet'}"
                for c in acceptance))
        for step in task.steps:
            if step.result.get("email"):
                email = step.result["email"]
                lines.append(f"Transport message id: {email.get('message_id')}")
                if step.result.get("attachments_observed"):
                    lines.append("Attachment digests: " + ", ".join(
                        f"{name}={digest[:16]}"
                        for digest, name in step.result["attachments_observed"].items()))
            if step.result.get("notification_id"):
                lines.append(f"Notification id: {step.result['notification_id']}")
        return "\n".join(lines)
    if status == "failed":
        reason = getattr(task, "error", "") or "unspecified failure"
        if "permission_required" in reason:
            clean = reason.split("permission_required", 1)[1].lstrip(": ").strip()
            return (
                f"Not executed — authorization is required: {clean} "
                "No message was sent and no success is claimed for this task."
            )
        return (
            f"The task did not complete ({task.task_id}): {reason}. "
            "No success is claimed for it."
        )
    if getattr(task, "not_before", None):
        moment = PlannedWork(kind="", goal="", not_before=task.not_before).summary_time(tz_name)
        return (
            f"Registered task {task.task_id}: {task.goal}. "
            f"It will run once at {moment}. This is a persisted trigger, not a claim that it already ran."
        )
    trigger = getattr(task, "trigger", {}) or {}
    if str(trigger.get("type") or "") not in ("", "time", "immediate"):
        return (
            f"Registered task {task.task_id}: {task.goal}. "
            f"It is waiting for a real '{trigger.get('type')}' event; it has not fired yet."
        )
    return f"Task {task.task_id} is {status}: {task.goal}"


def notification_message(summary: str, *, refs: Optional[dict[str, Any]] = None) -> dict[str, Any]:
    return {"summary": summary, "refs": dict(refs or {}), "at": time.time()}
