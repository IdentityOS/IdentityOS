"""
core/operations/store.py

Durable persistence for the Operations subsystem.

All operator state lives in the identity's storage backend under the
``operations.*`` namespace family.  There is no module-level state, so an
operator identity resumes exactly where it left off after a process restart:
the engine is constructed fresh and reloads every collection from storage.
"""

from __future__ import annotations

import re
import threading
from datetime import datetime, timezone
from typing import Any, Optional

from .models import (
    BudgetState,
    ControlState,
    EmailJob,
    Evaluation,
    FollowUp,
    FollowUpStatus,
    MailboxCursor,
    Message,
    MessageDirection,
    Need,
    NeedStatus,
    NotificationEntry,
    Opportunity,
    ProvenanceEntry,
    ProjectState,
    Relationship,
    RelationshipStatus,
    utcnow,
)


def _today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def _norm(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip().lower())


# Message mutations are whole-document writes. Two operator phases (or the
# control server and the operator) can otherwise save stale copies and erase a
# freshly persisted reply. Serialize locally and merge from durable state
# before every write. This fixes sequential stale-cache writes; it is not a
# cross-process transaction and simultaneous load/save windows can still race.
_MESSAGES_LOCK = threading.RLock()

_PROVENANCE_LOCK = threading.RLock()
# One segment is small enough to rewrite in well under a second, while the
# index stays tiny: 500 entries per segment means ~150 index records for a
# 75k-entry ledger instead of a 175 MB document rewritten on every event.
_PROVENANCE_SEGMENT_LIMIT = 500
# Small ledgers are cheap to keep in memory; large legacy ledgers are not.
_PROVENANCE_LEGACY_CACHE_LIMIT = 5_000


class OperationsStore:
    """Loads and persists all operator state for a single identity."""

    PROJECT = "operations.project_state"
    NEEDS = "operations.needs"
    OPPORTUNITIES = "operations.opportunities"
    EVALUATIONS = "operations.evaluations"
    RELATIONSHIPS = "operations.relationships"
    MESSAGES = "operations.messages"
    PROVENANCE = "operations.provenance"
    PROVENANCE_INDEX = "operations.provenance.index"
    PROVENANCE_SEGMENT_PREFIX = "operations.provenance.segment."
    FOLLOW_UPS = "operations.followups"
    CONTROLS = "operations.controls"
    BUDGET = "operations.budget"
    NOTIFICATIONS = "operations.notifications"
    MAILBOX_CURSOR = "operations.mailbox_cursor"
    EMAIL_JOBS = "operations.email_jobs"

    def __init__(self, storage: Any, identity_id: str) -> None:
        self._storage = storage
        self.identity_id = identity_id
        self._project: Optional[ProjectState] = self._load_project()
        self._needs: dict[str, Need] = self._load_needs()
        self._opportunities: dict[str, Opportunity] = self._load_opportunities()
        self._evaluations: dict[str, Evaluation] = self._load_evaluations()
        self._relationships: dict[str, Relationship] = self._load_relationships()
        self._messages: list[Message] = self._load_messages()
        # Provenance is an append-only audit ledger that can hold hundreds of
        # thousands of entries. Rewriting one monolithic JSON blob per entry
        # made a single append cost seconds and hundreds of MB of memory. The
        # ledger is therefore split into bounded segments with a small index;
        # consumers that need history still see the complete ordered sequence.
        self._provenance_index_cache: Optional[dict[str, Any]] = None
        self._provenance_active_cache: Optional[tuple[str, list[ProvenanceEntry]]] = None
        self._provenance_legacy_cache: Optional[list[ProvenanceEntry]] = None
        self._follow_ups: list[FollowUp] = self._load_follow_ups()
        self._controls: ControlState = self._load_controls()
        self._budget: BudgetState = self._load_budget()
        self._notifications: list[NotificationEntry] = self._load_notifications()
        self._mailbox_cursor: MailboxCursor = self._load_mailbox_cursor()
        self._email_jobs: dict[str, EmailJob] = self._load_email_jobs()
        self._jobs_lock = threading.RLock()

    # ── load helpers ──────────────────────────────────────────────────

    def _load(self, namespace: str) -> Optional[dict]:
        return self._storage.load(self.identity_id, namespace)

    def _load_project(self) -> Optional[ProjectState]:
        raw = self._load(self.PROJECT)
        return ProjectState.from_dict(raw) if raw else None

    def _load_needs(self) -> dict[str, Need]:
        raw = self._load(self.NEEDS) or {}
        return {n["id"]: Need.from_dict(n) for n in raw.get("items", [])}

    def _load_opportunities(self) -> dict[str, Opportunity]:
        raw = self._load(self.OPPORTUNITIES) or {}
        return {o["id"]: Opportunity.from_dict(o) for o in raw.get("items", [])}

    def _load_evaluations(self) -> dict[str, Evaluation]:
        raw = self._load(self.EVALUATIONS) or {}
        return {e["opportunity_id"]: Evaluation.from_dict(e) for e in raw.get("items", [])}

    def _load_relationships(self) -> dict[str, Relationship]:
        raw = self._load(self.RELATIONSHIPS) or {}
        return {r["id"]: Relationship.from_dict(r) for r in raw.get("items", [])}

    def _load_messages(self) -> list[Message]:
        raw = self._load(self.MESSAGES) or {}
        return [Message.from_dict(m) for m in raw.get("items", [])]

    def _load_provenance(self) -> list[ProvenanceEntry]:
        """Load the immutable pre-segmentation ledger.

        New entries never rewrite this namespace. It remains readable so an
        existing identity keeps every historical event after the upgrade.
        """
        raw = self._load(self.PROVENANCE) or {}
        items = raw.get("items", []) if isinstance(raw, dict) else []
        entries: list[ProvenanceEntry] = []
        for item in items:
            try:
                entries.append(ProvenanceEntry.from_dict(item))
            except (ValueError, TypeError, AttributeError):
                continue
        return entries

    def _legacy_entries(self) -> list[ProvenanceEntry]:
        if self._provenance_legacy_cache is not None:
            return list(self._provenance_legacy_cache)
        entries = self._load_provenance()
        self._set_legacy_count(len(entries))
        if len(entries) <= _PROVENANCE_LEGACY_CACHE_LIMIT:
            self._provenance_legacy_cache = list(entries)
        return entries

    def _provenance_entries(self) -> list[ProvenanceEntry]:
        """Return the complete ledger in chronological order.

        This is deliberately the expensive path; hot append and recent-read
        paths use the segmented helpers below.
        """
        return self.list_provenance()

    def _provenance_index(self) -> dict[str, Any]:
        if self._provenance_index_cache is not None:
            return self._provenance_index_cache
        raw = self._load(self.PROVENANCE_INDEX)
        if isinstance(raw, dict) and isinstance(raw.get("segments"), list):
            index = dict(raw)
            index["segments"] = [
                dict(meta) for meta in index.get("segments", [])
                if isinstance(meta, dict) and isinstance(meta.get("name"), str)
            ]
            index.setdefault("version", 1)
            index.setdefault("next_seq", len(index["segments"]))
            index.setdefault("active", None)
        else:
            # Do not deserialize the legacy ledger merely to write the index.
            # Appends are the hot path; the count is filled on first full read.
            index = {
                "version": 1,
                "legacy_count": None,
                "segments": [],
                "next_seq": 0,
                "active": None,
            }
            self._save(self.PROVENANCE_INDEX, index)
        self._provenance_index_cache = index
        return index

    def _save_provenance_index(self) -> None:
        self._save(self.PROVENANCE_INDEX, self._provenance_index())

    def _set_legacy_count(self, count: int) -> None:
        index = self._provenance_index()
        if index.get("legacy_count") != count:
            index["legacy_count"] = count
            self._save_provenance_index()

    def _legacy_count(self) -> int:
        index = self._provenance_index()
        count = index.get("legacy_count")
        if isinstance(count, int):
            return count
        return len(self._legacy_entries())

    def _segment_entries(self, name: str) -> list[ProvenanceEntry]:
        raw = self._load(name) or {}
        items = raw.get("items", []) if isinstance(raw, dict) else []
        entries: list[ProvenanceEntry] = []
        for item in items:
            try:
                entries.append(ProvenanceEntry.from_dict(item))
            except (ValueError, TypeError, AttributeError):
                continue
        return entries

    def _write_segment(self, name: str, entries: list[ProvenanceEntry]) -> None:
        self._save(name, {"items": [entry.to_dict() for entry in entries]})

    @staticmethod
    def _segment_meta(index: dict[str, Any], name: str) -> Optional[dict[str, Any]]:
        return next(
            (meta for meta in index.get("segments", [])
             if isinstance(meta, dict) and meta.get("name") == name),
            None,
        )

    def _new_provenance_segment(self, index: dict[str, Any]) -> str:
        seq = int(index.get("next_seq", 0))
        index["next_seq"] = seq + 1
        name = f"{self.PROVENANCE_SEGMENT_PREFIX}{seq:08d}"
        index.setdefault("segments", []).append({"name": name, "count": 0})
        index["active"] = name
        return name

    def _load_follow_ups(self) -> list[FollowUp]:
        raw = self._load(self.FOLLOW_UPS) or {}
        return [FollowUp.from_dict(f) for f in raw.get("items", [])]

    def _load_controls(self) -> ControlState:
        raw = self._load(self.CONTROLS)
        return ControlState.from_dict(raw) if raw else ControlState()

    def _load_budget(self) -> BudgetState:
        raw = self._load(self.BUDGET)
        budget = BudgetState.from_dict(raw) if raw else BudgetState()
        if budget.day != _today():
            budget = BudgetState(day=_today())
            self._save_budget(budget)
        return budget

    def _load_notifications(self) -> list[NotificationEntry]:
        raw = self._load(self.NOTIFICATIONS) or {}
        return [NotificationEntry.from_dict(n) for n in raw.get("items", [])]

    def _load_email_jobs(self) -> dict[str, EmailJob]:
        raw = self._load(self.EMAIL_JOBS) or {}
        jobs: dict[str, EmailJob] = {}
        for item in raw.get("items", []):
            try:
                job = EmailJob.from_dict(item)
            except (ValueError, TypeError, AttributeError):
                continue
            jobs[job.id] = job
        return jobs

    def _load_mailbox_cursor(self) -> MailboxCursor:
        raw = self._load(self.MAILBOX_CURSOR)
        return MailboxCursor.from_dict(raw) if raw else MailboxCursor()

    # ── save helpers ──────────────────────────────────────────────────

    def _save(self, namespace: str, data: dict) -> None:
        self._storage.save(self.identity_id, namespace, data)

    def _save_project(self) -> None:
        if self._project is not None:
            self._save(self.PROJECT, self._project.to_dict())

    def _save_needs(self) -> None:
        self._save(self.NEEDS, {"items": [n.to_dict() for n in self._needs.values()]})

    def _save_opportunities(self) -> None:
        self._save(self.OPPORTUNITIES, {"items": [o.to_dict() for o in self._opportunities.values()]})

    def _save_evaluations(self) -> None:
        self._save(self.EVALUATIONS, {"items": [e.to_dict() for e in self._evaluations.values()]})

    def _save_relationships(self) -> None:
        self._save(self.RELATIONSHIPS, {"items": [r.to_dict() for r in self._relationships.values()]})

    def _save_messages(self) -> None:
        self._save(self.MESSAGES, {"items": [m.to_dict() for m in self._messages]})

    def _save_follow_ups(self) -> None:
        self._save(self.FOLLOW_UPS, {"items": [f.to_dict() for f in self._follow_ups]})

    def _save_controls(self) -> None:
        self._save(self.CONTROLS, self._controls.to_dict())

    def _save_budget(self, budget: Optional[BudgetState] = None) -> None:
        self._save(self.BUDGET, (budget or self._budget).to_dict())

    def _save_notifications(self) -> None:
        self._save(self.NOTIFICATIONS, {"items": [n.to_dict() for n in self._notifications]})

    def _save_email_jobs(self) -> None:
        self._save(self.EMAIL_JOBS, {"items": [j.to_dict() for j in self._email_jobs.values()]})

    def _save_mailbox_cursor(self) -> None:
        self._save(self.MAILBOX_CURSOR, self._mailbox_cursor.to_dict())

    # ── project state ─────────────────────────────────────────────────

    def project_state(self) -> Optional[ProjectState]:
        return self._project

    def set_project_state(self, state: ProjectState) -> None:
        self._project = state
        self._save_project()

    # ── mailbox cursor ─────────────────────────────────────────────────

    def mailbox_cursor(self) -> MailboxCursor:
        return self._mailbox_cursor

    def set_mailbox_cursor(self, cursor: MailboxCursor | dict[str, Any]) -> None:
        cursor = cursor if isinstance(cursor, MailboxCursor) else MailboxCursor.from_dict(cursor)
        cursor.updated_at = utcnow().isoformat()
        self._mailbox_cursor = cursor
        self._save_mailbox_cursor()

    # ── needs ─────────────────────────────────────────────────────────

    def list_needs(self, *, status: Optional[NeedStatus] = None) -> list[Need]:
        items = list(self._needs.values())
        if status is not None:
            items = [n for n in items if n.status is status]
        return sorted(items, key=lambda n: n.priority, reverse=True)

    def get_need(self, need_id: str) -> Optional[Need]:
        return self._needs.get(need_id)

    def find_need(self, category: str, description: str) -> Optional[Need]:
        target = (_norm(category), _norm(description))
        for need in self._needs.values():
            if (_norm(need.category), _norm(need.description)) == target:
                return need
        return None

    def add_need(self, need: Need) -> Need:
        self._needs[need.id] = need
        self._save_needs()
        return need

    def update_need(self, need: Need) -> None:
        need.updated_at = utcnow().isoformat()
        self._needs[need.id] = need
        self._save_needs()

    # ── opportunities ─────────────────────────────────────────────────

    def list_opportunities(self, *, status: Optional[OpportunityStatus] = None) -> list[Opportunity]:
        items = list(self._opportunities.values())
        if status is not None:
            items = [o for o in items if o.status is status]
        return items

    def get_opportunity(self, opp_id: str) -> Optional[Opportunity]:
        return self._opportunities.get(opp_id)

    def add_opportunity(self, opp: Opportunity) -> Opportunity:
        self._opportunities[opp.id] = opp
        self._save_opportunities()
        return opp

    def update_opportunity(self, opp: Opportunity) -> None:
        opp.updated_at = utcnow().isoformat()
        self._opportunities[opp.id] = opp
        self._save_opportunities()

    def find_opportunity(self, target_name: str, organization: str = "") -> Optional[Opportunity]:
        target = (_norm(target_name), _norm(organization))
        for opp in self._opportunities.values():
            if (_norm(opp.target_name), _norm(opp.organization)) == target:
                return opp
        return None

    # ── evaluations ───────────────────────────────────────────────────

    def get_evaluation(self, opp_id: str) -> Optional[Evaluation]:
        return self._evaluations.get(opp_id)

    def save_evaluation(self, evaluation: Evaluation) -> None:
        self._evaluations[evaluation.opportunity_id] = evaluation
        self._save_evaluations()

    # ── relationships ─────────────────────────────────────────────────

    def list_relationships(self, *, status: Optional[RelationshipStatus] = None) -> list[Relationship]:
        items = list(self._relationships.values())
        if status is not None:
            items = [r for r in items if r.status is status]
        return items

    def get_relationship(self, rel_id: str) -> Optional[Relationship]:
        return self._relationships.get(rel_id)

    def find_relationship_by_email(self, email: str) -> Optional[Relationship]:
        target = _norm(email)
        if not target:
            return None
        for rel in self._relationships.values():
            if _norm(rel.email) == target:
                return rel
        return None

    def find_relationship_by_thread(self, thread_id: str) -> Optional[Relationship]:
        if not thread_id:
            return None
        for rel in self._relationships.values():
            if thread_id in rel.thread_ids:
                return rel
        return None

    def add_relationship(self, rel: Relationship) -> Relationship:
        self._relationships[rel.id] = rel
        self._save_relationships()
        return rel

    def update_relationship(self, rel: Relationship) -> None:
        rel.touch()
        self._relationships[rel.id] = rel
        self._save_relationships()

    def has_contacted(self, email: str, organization: str = "") -> bool:
        target_email = _norm(email)
        target_org = _norm(organization)
        for rel in self._relationships.values():
            if target_email and _norm(rel.email) == target_email:
                return True
            if target_org and target_email == "" and _norm(rel.organization) == target_org:
                return True
        return False

    # ── messages ──────────────────────────────────────────────────────

    def list_messages(self, *, relationship_id: Optional[str] = None) -> list[Message]:
        items = list(self._messages)
        if relationship_id is not None:
            items = [m for m in items if m.relationship_id == relationship_id]
        return items

    def get_message(self, message_id: str) -> Optional[Message]:
        return next((m for m in self._messages if m.id == message_id), None)

    def find_message_by_external_id(self, external_id: str) -> Optional[Message]:
        """Find any message by its transport-level id (dedupe/adopt lookups)."""
        if not external_id:
            return None
        return next((m for m in self._messages if m.external_id == external_id), None)

    def append_message(self, message: Message) -> Message:
        with _MESSAGES_LOCK:
            # Merge with durable state first: another phase or process may have
            # appended a message since this store last loaded the ledger.
            self._messages = self._load_messages()
            for existing in self._messages:
                if existing.id == message.id:
                    return existing
                if (
                    message.channel == "aster-control"
                    and message.direction is MessageDirection.OUTBOUND
                    and message.in_reply_to
                    and existing.channel == message.channel
                    and existing.in_reply_to == message.in_reply_to
                    and existing.direction is MessageDirection.OUTBOUND
                ):
                    # Return the durable response, never an unpersisted ID.
                    # Email follow-ups may legitimately share a parent.
                    return existing
            self._messages.append(message)
            self._save_messages()
        return message

    def update_message(self, message: Message) -> None:
        with _MESSAGES_LOCK:
            self._messages = self._load_messages()
            for idx, existing in enumerate(self._messages):
                if existing.id == message.id:
                    self._messages[idx] = message
                    break
            self._save_messages()

    def refresh_messages(self) -> None:
        """Reload messages from the backend, discarding the cached collection.

        Required for long-lived operator processes: principal messages (and
        any other records) written by a different process — e.g. the control
        server persisting an inbound phone message — are invisible until the
        cache is refreshed. Without this, cross-process writes would sit
        unprocessed until restart.
        """
        self._messages = self._load_messages()

    def refresh_relationships(self) -> None:
        """Reload relationships from the backend (same cross-process reason)."""
        self._relationships = self._load_relationships()

    def refresh_needs(self) -> None:
        """Reload needs from the backend.

        Principal-directed control actions (force-retry on a stalled
        instruction's blocker) are written through a different store instance;
        without a reload the long-lived operator's cached needs never see them
        and a released hold stays stuck forever.
        """
        self._needs = self._load_needs()

    def refresh_email_jobs(self) -> None:
        """Reload the email job ledger from the backend.

        Required now that ingest can run in two processes: the operator loop
        and the Gmail push drain each hold their own store, and a job created
        by one is invisible to the other's cache until it is reloaded. Without
        this, a message ingested by the push worker would look permanently
        unprocessed to the operator — the exact "silently unanswered" failure
        this ledger exists to make impossible.
        """
        with self._jobs_lock:
            self._email_jobs = self._load_email_jobs()

    # ── provenance ────────────────────────────────────────────────────

    def append_provenance(self, entry: ProvenanceEntry) -> ProvenanceEntry:
        return self.append_provenance_bulk([entry])[0]

    def append_provenance_bulk(self, entries: Iterable[ProvenanceEntry]) -> list[ProvenanceEntry]:
        """Append ledger entries without rewriting the whole audit history.

        The pre-segmentation ledger is one document that reached ~175 MB, so a
        single event cost seconds and ~1 GB RSS to serialise. Appends now touch
        one bounded segment plus a small index. The legacy document is never
        rewritten, so historical evidence is preserved verbatim.
        """
        items = list(entries)
        if not items:
            return []
        with _PROVENANCE_LOCK:
            index = self._provenance_index()
            active = index.get("active")
            if active and self._provenance_active_cache is not None \
                    and self._provenance_active_cache[0] == active:
                active_items = list(self._provenance_active_cache[1])
            elif active:
                active_items = self._segment_entries(str(active))
            else:
                active_items = []
            if not active:
                active = self._new_provenance_segment(index)
            elif len(active_items) >= _PROVENANCE_SEGMENT_LIMIT:
                active = self._new_provenance_segment(index)
                active_items = []
            active_items.extend(items)
            while len(active_items) > _PROVENANCE_SEGMENT_LIMIT:
                chunk = active_items[:_PROVENANCE_SEGMENT_LIMIT]
                remainder = active_items[_PROVENANCE_SEGMENT_LIMIT:]
                self._write_segment(str(active), chunk)
                meta = self._segment_meta(index, str(active))
                if meta is not None:
                    meta["count"] = len(chunk)
                active = self._new_provenance_segment(index)
                active_items = remainder
            self._write_segment(str(active), active_items)
            meta = self._segment_meta(index, str(active))
            if meta is not None:
                meta["count"] = len(active_items)
            self._save_provenance_index()
            self._provenance_active_cache = (str(active), active_items)
        return items

    def list_provenance(self, *, limit: Optional[int] = None) -> list[ProvenanceEntry]:
        with _PROVENANCE_LOCK:
            index = self._provenance_index()
            if limit is None:
                items = self._legacy_entries()
                for meta in index.get("segments", []):
                    items.extend(self._segment_entries(str(meta["name"])))
                return items
            if limit <= 0:
                return []
            collected: list[ProvenanceEntry] = []
            for meta in reversed(index.get("segments", [])):
                collected = self._segment_entries(str(meta["name"])) + collected
                if len(collected) >= limit:
                    break
            if len(collected) < limit:
                collected = self._legacy_entries() + collected
            return collected[-limit:]

    def provenance_count(self) -> int:
        """Return the number of ledger entries without loading them all."""
        with _PROVENANCE_LOCK:
            index = self._provenance_index()
            return self._legacy_count() + sum(
                int(meta.get("count") or 0) for meta in index.get("segments", [])
            )

    def list_provenance_since(self, start: int) -> list[ProvenanceEntry]:
        """Return entries at or after a global index (hot cycle path)."""
        with _PROVENANCE_LOCK:
            index = self._provenance_index()
            start = max(0, int(start or 0))
            legacy_count = self._legacy_count()
            items: list[ProvenanceEntry] = []
            if start < legacy_count:
                items.extend(self._legacy_entries()[start:])
            offset = legacy_count
            for meta in index.get("segments", []):
                count = int(meta.get("count") or 0)
                if offset + count <= start:
                    offset += count
                    continue
                entries = self._segment_entries(str(meta["name"]))
                local_start = max(0, start - offset)
                items.extend(entries[local_start:])
                offset += count
            return items

    def find_provenance(self, *, action: str, limit: int = 10) -> list[ProvenanceEntry]:
        """Return the latest entries for one action, newest scan first."""
        if limit <= 0 or not action:
            return []
        with _PROVENANCE_LOCK:
            index = self._provenance_index()
            collected: list[ProvenanceEntry] = []
            for meta in reversed(index.get("segments", [])):
                for entry in reversed(self._segment_entries(str(meta["name"]))):
                    if entry.action == action:
                        collected.append(entry)
                        if len(collected) >= limit:
                            break
                if len(collected) >= limit:
                    break
            if len(collected) < limit:
                legacy = self._legacy_entries()
                for entry in reversed(legacy):
                    if entry.action == action:
                        collected.append(entry)
                        if len(collected) >= limit:
                            break
            collected.reverse()
            return collected

    # ── notifications ───────────────────────────────────────────────

    def append_notification(self, entry: NotificationEntry) -> NotificationEntry:
        self._notifications.append(entry)
        self._save_notifications()
        return entry

    def list_notifications(self, *, unread_only: bool = False) -> list[NotificationEntry]:
        items = list(self._notifications)
        if unread_only:
            items = [n for n in items if not n.read]
        return items

    def unread_notification_count(self) -> int:
        return sum(1 for n in self._notifications if not n.read)

    def mark_notifications_read(self, ids: Optional[list[str]] = None) -> int:
        marked = 0
        for entry in self._notifications:
            if ids is not None and entry.id not in ids:
                continue
            if not entry.read:
                entry.read = True
                marked += 1
        if marked:
            self._save_notifications()
        return marked

    # ── email jobs ────────────────────────────────────────────────────

    def list_email_jobs(self, *, status: Optional[str] = None) -> list[EmailJob]:
        with self._jobs_lock:
            items = list(self._email_jobs.values())
        if status is not None:
            items = [j for j in items if j.status.value == status]
        return sorted(items, key=lambda j: j.updated_at or "")

    def get_email_job(self, job_id: str) -> Optional[EmailJob]:
        with self._jobs_lock:
            return self._email_jobs.get(job_id)

    def find_email_job_by_inbound(self, inbound_message_id: str) -> Optional[EmailJob]:
        """Idempotency lookup: the job owning an inbound Gmail message ID."""
        if not inbound_message_id:
            return None
        with self._jobs_lock:
            return next(
                (j for j in self._email_jobs.values()
                 if j.inbound_message_id == inbound_message_id),
                None,
            )

    def save_email_job(self, job: EmailJob) -> EmailJob:
        """Upsert one job record (atomic write via the backend)."""
        from .models import utcnow as _utcnow

        with self._jobs_lock:
            job.updated_at = _utcnow().isoformat()
            self._email_jobs[job.id] = job
            self._save_email_jobs()
            return job

    # ── follow-ups ────────────────────────────────────────────────────

    def list_follow_ups(self, *, status: Optional[FollowUpStatus] = None) -> list[FollowUp]:
        items = list(self._follow_ups)
        if status is not None:
            items = [f for f in items if f.status is status]
        return items

    def get_follow_up(self, follow_up_id: str) -> Optional[FollowUp]:
        return next((f for f in self._follow_ups if f.id == follow_up_id), None)

    def add_follow_up(self, follow_up: FollowUp) -> FollowUp:
        self._follow_ups.append(follow_up)
        self._save_follow_ups()
        return follow_up

    def update_follow_up(self, follow_up: FollowUp) -> None:
        for idx, existing in enumerate(self._follow_ups):
            if existing.id == follow_up.id:
                self._follow_ups[idx] = follow_up
                break
        self._save_follow_ups()

    def due_follow_ups(self, now: Optional[datetime] = None) -> list[FollowUp]:
        now = now or datetime.now(timezone.utc)
        due: list[FollowUp] = []
        for follow_up in self._follow_ups:
            if follow_up.status is not FollowUpStatus.SCHEDULED:
                continue
            try:
                due_at = datetime.fromisoformat(follow_up.due_at)
            except ValueError:
                continue
            if due_at.tzinfo is None:
                due_at = due_at.replace(tzinfo=timezone.utc)
            if due_at <= now:
                due.append(follow_up)
        return due

    # ── controls ──────────────────────────────────────────────────────

    def refresh_controls(self) -> None:
        """Observe decisions persisted by the separate Control process."""
        self._controls = self._load_controls()

    def controls(self) -> ControlState:
        return self._controls

    def set_controls(self, controls: ControlState) -> None:
        controls.updated_at = utcnow().isoformat()
        self._controls = controls
        self._save_controls()

    # ── budget ────────────────────────────────────────────────────────

    def budget(self) -> BudgetState:
        if self._budget.day != _today():
            self._budget = BudgetState(day=_today())
            self._save_budget()
        return self._budget

    def record_usage(self, kind: str, amount: int = 1) -> int:
        budget = self.budget()
        if not hasattr(budget, kind):
            raise ValueError(f"Unknown budget kind: {kind}")
        setattr(budget, kind, getattr(budget, kind) + amount)
        self._save_budget(budget)
        return getattr(budget, kind)
