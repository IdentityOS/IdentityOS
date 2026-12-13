"""
core/operations/networking.py

Durable, evidence-gated professional networking on top of the Operations
primitives.

This is deliberately *not* a second operator loop. It reuses the records the
engine already owns (Opportunity, Relationship, Message, FollowUp,
ProvenanceEntry) and adds only the small amount of campaign logic LinkedIn
needs:

    discovered -> qualified -> draft_prepared -> awaiting_approval
    -> approved -> externally_sent_with_evidence -> replied
    -> follow_up_due -> closed

Two rules are load-bearing:

1. Approval is not delivery. A human may approve a draft, but the operator
   never marks it SENT (and never schedules a follow-up) until it is given
   observable external evidence of the actual send.
2. Nothing here scrapes LinkedIn, automates connection requests or messages,
   or bypasses a bot wall. Prospects are seeded from public sources; drafts
   are approved and sent manually by the principal.

Company Page updates follow the same discipline: a draft is prepared and left
ready, but publication is never claimed without a verified remote URL.
"""

from __future__ import annotations

import functools
import hashlib
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from difflib import SequenceMatcher
from typing import Any, Iterable, Optional
from urllib.parse import urlparse

from .composition import OutreachBrief
from .models import (
    FollowUp,
    FollowUpStatus,
    Message,
    MessageDirection,
    MessageStatus,
    Need,
    Opportunity,
    OpportunityStatus,
    ProvenanceEntry,
    ProvenancePhase,
    Relationship,
    RelationshipStatus,
    utcnow,
)

#: Namespace for the small amount of campaign state that is not a first-class
#: Operations record (company-page drafts). Kept in the same identity store so
#: a restart resumes exactly where the previous process stopped.
COMPANY_UPDATES = "operations.company_updates"

#: Campaign decisions are also mirrored here. The shared JSON store has a
#: long-lived operator writer that flushes its own stale provenance snapshot;
#: a namespace it never opens keeps the campaign ledger durable across restarts.
NETWORKING_PROVENANCE = "operations.networking_provenance"

#: Authoritative campaign snapshot. The shared store's long-lived operator
#: writer can flush a stale Opportunities/Messages snapshot; this namespace is
#: never opened by that loop, so the campaign can be restored after a clobber.
CAMPAIGN_STATE = "operations.networking_campaign"

CAMPAIGN = "aster-linkedin-networking"
LINKEDIN_CHANNEL = "linkedin"
LINKEDIN_PAGE_CHANNEL = "linkedin_page"

#: Pipeline stages, in order. Stored in ``opportunity.metadata`` so the
#: existing Opportunity record remains the durable unit of work.
STAGES = (
    "discovered",
    "qualified",
    "draft_prepared",
    "awaiting_approval",
    "approved",
    "externally_sent_with_evidence",
    "replied",
    "follow_up_due",
    "closed",
)

_NEED_DESCRIPTION = (
    "Find collaborators and design partners working on persistent memory, "
    "context, and agent infrastructure"
)

_DEFAULT_FOLLOW_UP_HOURS = 72.0


def _batched_provenance(method):
    """Persist all ledger entries written by one campaign operation at once."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._batch_provenance():
            return method(self, *args, **kwargs)

    return wrapper


def _campaign_operation(method):
    """Restore campaign records, run the operation, then snapshot the result."""

    @functools.wraps(method)
    def wrapper(self, *args, **kwargs):
        with self._batch_provenance():
            self._restore_snapshot()
            try:
                return method(self, *args, **kwargs)
            finally:
                self._save_snapshot()

    return wrapper


def _norm(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip().lower())


def _norm_text(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "").strip())


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _is_http(url: str) -> bool:
    try:
        parsed = urlparse(str(url or ""))
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


def _linkedin_slug(url: str) -> str:
    """Return the public profile slug from a LinkedIn /in/ URL, else ''."""
    try:
        parsed = urlparse(str(url or ""))
    except ValueError:
        return ""
    if "linkedin.com" not in parsed.netloc.lower():
        return ""
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) >= 2 and parts[0].lower() == "in":
        return parts[1].lower()
    return ""


def _as_utc(value: Optional[str]) -> Optional[datetime]:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except (ValueError, TypeError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass
class Prospect:
    """A publicly-sourced person who may be relevant to the campaign."""

    target_name: str
    organization: str = ""
    role: str = ""
    linkedin_url: str = ""
    linkedin_url_verified: bool = False
    github_url: str = ""
    website: str = ""
    relevant_work: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    fit_reason: str = ""
    value_proposition: str = ""
    potential_ask: str = ""
    source: str = "public"
    notes: list[str] = field(default_factory=list)
    #: Grounded networking-voice sentences for this recipient (opening,
    #: specific_detail, overlap, question). Research produces these; the
    #: composer only assembles and validates them.
    voice: dict[str, Any] = field(default_factory=dict)
    #: True when prior correspondence exists but could not be inspected through
    #: an authorized method, so a human must verify before any send.
    manual_verification_required: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Prospect":
        known = {f.name for f in cls.__dataclass_fields__.values()}  # type: ignore[attr-defined]
        return cls(**{k: v for k, v in data.items() if k in known})

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_name": self.target_name,
            "organization": self.organization,
            "role": self.role,
            "linkedin_url": self.linkedin_url,
            "linkedin_url_verified": bool(self.linkedin_url_verified),
            "github_url": self.github_url,
            "website": self.website,
            "relevant_work": list(self.relevant_work),
            "evidence": list(self.evidence),
            "fit_reason": self.fit_reason,
            "value_proposition": self.value_proposition,
            "potential_ask": self.potential_ask,
            "source": self.source,
            "notes": list(self.notes),
            "voice": dict(self.voice),
            "manual_verification_required": bool(self.manual_verification_required),
        }

    @property
    def public_profile_url(self) -> str:
        return self.linkedin_url or self.github_url or self.website


@dataclass
class CompanyUpdate:
    """A Company Page update prepared for, but not claiming, publication."""

    id: str
    organization: str = ""
    body: str = ""
    body_sha256: str = ""
    evidence: list[str] = field(default_factory=list)
    status: str = "draft_ready"  # draft_ready | published | superseded
    remote_url: str = ""
    created_at: str = field(default_factory=lambda: utcnow().isoformat())
    published_at: Optional[str] = None
    revision: int = 1
    supersedes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "organization": self.organization,
            "body": self.body,
            "body_sha256": self.body_sha256,
            "evidence": list(self.evidence),
            "status": self.status,
            "remote_url": self.remote_url,
            "created_at": self.created_at,
            "published_at": self.published_at,
            "revision": self.revision,
            "supersedes": self.supersedes,
        }


class NetworkingService:
    """Campaign operations bound to one existing OperationsEngine."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.store = engine.store
        self.storage = engine.storage
        self.identity_id = engine.config.identity_id
        self._pending_prov: Optional[list[ProvenanceEntry]] = None

    # ── provenance / notifications ────────────────────────────────────

    @contextmanager
    def _batch_provenance(self):
        outermost = self._pending_prov is None
        if outermost:
            self._pending_prov = []
        try:
            yield
        finally:
            if outermost:
                entries = self._pending_prov or []
                self._pending_prov = None
                if entries:
                    # Durable campaign ledger first: the main ledger can be
                    # replaced by a concurrent long-lived writer's snapshot.
                    self._append_campaign_provenance(entries)
                    self.store.append_provenance_bulk(entries)

    def _prov(
        self,
        phase: ProvenancePhase,
        summary: str,
        *,
        action: str,
        result: str = "",
        evidence: Optional[list[str]] = None,
        refs: Optional[dict[str, Any]] = None,
    ) -> ProvenanceEntry:
        scrub = None
        if getattr(self.engine, "_secret_store", None) is not None:
            scrub = getattr(self.engine, "_secret_scrub", None)
        if scrub is not None:
            summary = scrub(summary)
            result = scrub(result)
            action = scrub(action)
            evidence = [scrub(e) for e in (evidence or [])]
            if refs:
                refs = {
                    k: scrub(v) if isinstance(v, str)
                    else [scrub(i) for i in v] if isinstance(v, list)
                    else v
                    for k, v in refs.items()
                }
        entry = ProvenanceEntry(
            phase=phase,
            summary=summary,
            action=action,
            result=result,
            evidence=list(evidence or []),
            refs=dict(refs or {}),
        )
        if self._pending_prov is not None:
            self._pending_prov.append(entry)
            return entry
        self._append_campaign_provenance([entry])
        return self.store.append_provenance(entry)

    def _load_campaign_provenance(self) -> list[dict[str, Any]]:
        raw = self.storage.load(self.identity_id, NETWORKING_PROVENANCE) or {}
        return list(raw.get("items", []))

    def _append_campaign_provenance(self, entries: Iterable[ProvenanceEntry]) -> None:
        items = self._load_campaign_provenance()
        seen = {item.get("id") for item in items}
        added = False
        for entry in entries:
            data = entry.to_dict()
            if data["id"] in seen:
                continue
            items.append(data)
            seen.add(data["id"])
            added = True
        if added:
            self.storage.save(self.identity_id, NETWORKING_PROVENANCE,
                              {"items": items[-5000:]})

    def _load_snapshot(self) -> dict[str, Any]:
        return self.storage.load(self.identity_id, CAMPAIGN_STATE) or {}

    def _campaign_needs(self) -> list[Any]:
        return [n for n in self.store.list_needs()
                if (n.metadata or {}).get("campaign") == CAMPAIGN]

    def _save_snapshot(self) -> None:
        local = _local_campaign_models(self.store)
        local["needs"] = self._campaign_needs()
        existing = self._load_snapshot()
        merged: dict[str, Any] = {"campaign": CAMPAIGN}
        for key in ("opportunities", "relationships", "messages", "follow_ups", "needs"):
            by_id = {str(item.get("id")): item for item in existing.get(key, []) or []}
            for item in local[key]:
                by_id[item.id] = item.to_dict()
            merged[key] = list(by_id.values())
        opp_ids = {str(o.get("id")) for o in merged.get("opportunities", [])}
        merged["relationships"] = [
            r for r in merged.get("relationships", [])
            if str(r.get("opportunity_id", "")) in opp_ids
            or "LinkedIn networking" in str(r.get("purpose", ""))
        ]
        rel_ids = {str(r.get("id")) for r in merged["relationships"]}
        merged["messages"] = [
            m for m in merged.get("messages", [])
            if str(m.get("opportunity_id", "")) in opp_ids
        ]
        merged["follow_ups"] = [
            f for f in merged.get("follow_ups", [])
            if str(f.get("relationship_id", "")) in rel_ids
        ]
        merged["updated_at"] = utcnow().isoformat()
        self.storage.save(self.identity_id, CAMPAIGN_STATE, merged)

    def _restore_snapshot(self) -> None:
        snapshot = self._load_snapshot()
        if not snapshot:
            return
        for data in snapshot.get("relationships", []) or []:
            try:
                rel = Relationship.from_dict(data)
            except (TypeError, ValueError, AttributeError):
                continue
            existing = self.store.get_relationship(rel.id)
            if existing is None:
                self.store.add_relationship(rel)
            elif str(rel.updated_at or "") > str(existing.updated_at or ""):
                self.store.update_relationship(rel)
        for data in snapshot.get("opportunities", []) or []:
            try:
                opp = Opportunity.from_dict(data)
            except (TypeError, ValueError, AttributeError):
                continue
            existing = self.store.get_opportunity(opp.id)
            if existing is None:
                self.store.add_opportunity(opp)
            elif (len((opp.metadata or {}).get("stage_history") or [])
                  > len((existing.metadata or {}).get("stage_history") or [])):
                self.store.update_opportunity(opp)
        for data in snapshot.get("messages", []) or []:
            try:
                message = Message.from_dict(data)
            except (TypeError, ValueError, AttributeError):
                continue
            if self.store.get_message(message.id) is None:
                self.store.append_message(message)
        for data in snapshot.get("follow_ups", []) or []:
            try:
                follow_up = FollowUp.from_dict(data)
            except (TypeError, ValueError, AttributeError):
                continue
            if self.store.get_follow_up(follow_up.id) is None:
                self.store.add_follow_up(follow_up)
        for data in snapshot.get("needs", []) or []:
            try:
                need = Need.from_dict(data)
            except (TypeError, ValueError, AttributeError):
                continue
            if self.store.get_need(need.id) is None:
                self.store.add_need(need)

    def campaign_models(self) -> dict[str, list[Any]]:
        return _campaign_models(self.store, self.storage)

    def campaign_provenance(self, limit: int = 50) -> list[dict[str, Any]]:
        return self._load_campaign_provenance()[-max(1, int(limit)):]

    def sync_provenance_ledger(self) -> dict[str, Any]:
        """Backfill the campaign ledger from durable stage history.

        Used once after an operation whose main-ledger write was replaced by a
        concurrent writer. Every entry is derived from persisted state, never
        invented.
        """
        phase_for = {
            "discovered": ProvenancePhase.DISCOVER,
            "qualified": ProvenancePhase.EVALUATE,
            "draft_prepared": ProvenancePhase.PLAN,
            "awaiting_approval": ProvenancePhase.ESCALATE,
            "approved": ProvenancePhase.AUTHORIZE,
            "externally_sent_with_evidence": ProvenancePhase.ACT,
            "replied": ProvenancePhase.MONITOR,
            "follow_up_due": ProvenancePhase.FOLLOW_UP,
            "closed": ProvenancePhase.CONTROL,
        }
        entries: list[ProvenanceEntry] = []
        for opp in self.campaign_models()["opportunities"]:
            for index, step in enumerate((opp.metadata or {}).get("stage_history") or []):
                key = f"{opp.id}:{index}:{step.get('stage')}:{step.get('at')}"
                stage = str(step.get("stage", "discovered"))
                entries.append(ProvenanceEntry(
                    id=f"netprov_{_hash(key)[:20]}",
                    at=str(step.get("at") or utcnow().isoformat()),
                    phase=phase_for.get(stage, ProvenancePhase.PLAN),
                    summary=f"LinkedIn networking stage {step.get('from') or '?'} -> {stage}",
                    action=f"stage_{stage}",
                    result=str(step.get("reason", "")),
                    evidence=list(opp.evidence),
                    refs={"opportunity_id": opp.id, "stage": stage,
                          "previous_stage": step.get("from") or ""},
                ))
        for update in self.company_updates():
            digest = str(update.get("body_sha256", ""))
            entries.append(ProvenanceEntry(
                id=f"netprov_{_hash('company:' + digest)[:20]}",
                at=str(update.get("created_at") or utcnow().isoformat()),
                phase=ProvenancePhase.PLAN,
                summary="prepared LinkedIn Company Page update draft (not published)",
                action="prepare_company_update",
                result=str(update.get("status", "draft_ready")),
                evidence=list(update.get("evidence", [])),
                refs={"update_id": update.get("id", ""), "body_sha256": digest,
                      "published": update.get("status") == "published"},
            ))
        before = len(self._load_campaign_provenance())
        self._append_campaign_provenance(entries)
        after = len(self._load_campaign_provenance())
        return {"added": max(0, after - before), "total": after}

    def _notify(self, summary: str, refs: dict[str, Any]) -> None:
        self.engine._notify(kind="authorization", summary=summary, refs=refs)

    # ── need + stage helpers ──────────────────────────────────────────

    def ensure_need(self) -> Need:
        for need in self.store.list_needs():
            if (need.metadata or {}).get("campaign") == CAMPAIGN:
                return need
        need = Need(
            category="collaborators",
            description=_NEED_DESCRIPTION,
            evidence=[
                "campaign:aster-linkedin-networking",
                "IdentityOS needs design partners and collaborators around durable memory and identity",
            ],
            urgency=0.6,
            impact=0.7,
            metadata={"campaign": CAMPAIGN, "source": "principal-directed campaign"},
        )
        return self.store.add_need(need)

    def _stage(self, opp: Opportunity) -> str:
        return str((opp.metadata or {}).get("networking_stage") or "discovered")

    def _set_stage(self, opp: Opportunity, stage: str, reason: str, *, action: str = "stage") -> None:
        if stage not in STAGES:
            raise ValueError(f"unknown networking stage: {stage}")
        opp.metadata = dict(opp.metadata or {})
        previous = opp.metadata.get("networking_stage", "discovered")
        opp.metadata["networking_stage"] = stage
        history = list(opp.metadata.get("stage_history") or [])
        history.append({"from": previous, "stage": stage, "at": utcnow().isoformat(), "reason": reason})
        opp.metadata["stage_history"] = history[-40:]
        if stage in ("discovered",):
            opp.status = OpportunityStatus.DISCOVERED
        elif stage in ("qualified", "draft_prepared", "awaiting_approval", "approved"):
            opp.status = OpportunityStatus.QUALIFIED
        elif stage in ("externally_sent_with_evidence", "follow_up_due"):
            opp.status = OpportunityStatus.CONTACTED
        elif stage == "replied":
            opp.status = OpportunityStatus.ENGAGED
        elif stage == "closed":
            opp.status = OpportunityStatus.CLOSED
        self.store.update_opportunity(opp)
        self._prov(
            ProvenancePhase.PLAN,
            f"LinkedIn networking stage {previous} -> {stage}",
            action=action,
            result=reason,
            refs={"opportunity_id": opp.id, "stage": stage, "previous_stage": previous},
        )

    def _relationship_for(self, opp: Opportunity) -> Optional[Relationship]:
        rel_id = (opp.metadata or {}).get("relationship_id", "")
        rel = self.store.get_relationship(rel_id) if rel_id else None
        if rel is not None:
            return rel
        for candidate in self.store.list_relationships():
            if candidate.opportunity_id == opp.id:
                return candidate
        return None

    # ── discovery / seed ──────────────────────────────────────────────

    def _dedupe_index(self) -> dict[str, set[str]]:
        names: set[str] = set()
        slugs: set[str] = set()
        urls: set[str] = set()
        emails: set[str] = set()
        for rel in self.store.list_relationships():
            names.add(_norm(rel.display_name))
            for alias in rel.aliases:
                names.add(_norm(alias))
            if rel.email:
                emails.add(_norm(rel.email))
            for link in rel.contact_links or []:
                url = str(link.get("url", ""))
                if url:
                    urls.add(_norm(url))
                    slug = _linkedin_slug(url)
                    if slug:
                        slugs.add(slug)
        for opp in self.store.list_opportunities():
            names.add(_norm(opp.target_name))
            if opp.contact_email:
                emails.add(_norm(opp.contact_email))
            if opp.contact_url:
                urls.add(_norm(opp.contact_url))
                slug = _linkedin_slug(opp.contact_url)
                if slug:
                    slugs.add(slug)
            meta = opp.metadata or {}
            slug = _linkedin_slug(str(meta.get("linkedin_url", "")))
            if slug:
                slugs.add(slug)
        return {"names": names, "slugs": slugs, "urls": urls, "emails": emails}

    @staticmethod
    def _confidence(prospect: Prospect) -> float:
        score = 0.30
        score += min(0.25, 0.06 * len([e for e in prospect.evidence if e]))
        score += min(0.20, 0.05 * len([w for w in prospect.relevant_work if w]))
        if prospect.linkedin_url and prospect.linkedin_url_verified:
            score += 0.15
        if prospect.github_url:
            score += 0.05
        if prospect.website:
            score += 0.03
        return round(min(1.0, score), 2)

    @_campaign_operation
    def seed_prospects(self, prospects: Iterable[Prospect | dict[str, Any]]) -> dict[str, Any]:
        """Idempotently add publicly-sourced prospects.

        Deduplicates against every existing relationship and opportunity by
        public profile slug, URL, email, and normalized name. Re-running the
        same seed never creates a second record.
        """
        need = self.ensure_need()
        index = self._dedupe_index()
        created: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []

        for raw in prospects:
            prospect = raw if isinstance(raw, Prospect) else Prospect.from_dict(raw)
            name = (prospect.target_name or "").strip()
            if not name:
                skipped.append({"reason": "missing_name", "prospect": prospect.to_dict()})
                continue
            slug = _linkedin_slug(prospect.linkedin_url)
            urls = [prospect.linkedin_url, prospect.github_url, prospect.website]
            duplicate = (
                (slug and slug in index["slugs"])
                or any(url and _norm(url) in index["urls"] for url in urls)
                or _norm(name) in index["names"]
            )
            if duplicate:
                skipped.append({"reason": "already_known", "target_name": name, "slug": slug})
                # Re-seeding refreshes research-derived voice data on the
                # existing record without touching identity or history.
                existing = next((o for o in self.store.list_opportunities()
                                 if _norm(o.target_name) == _norm(name)), None)
                if existing is not None and (prospect.voice or prospect.manual_verification_required):
                    existing.metadata = dict(existing.metadata or {})
                    if prospect.voice:
                        voice = dict(existing.metadata.get("voice") or {})
                        voice.update(dict(prospect.voice))
                        existing.metadata["voice"] = voice
                    if prospect.manual_verification_required:
                        existing.metadata["manual_verification_required"] = True
                    self.store.update_opportunity(existing)
                continue

            evidence = [e for e in prospect.evidence if e]
            work = [w for w in prospect.relevant_work if w]
            public = prospect.public_profile_url
            metadata = {
                "campaign": CAMPAIGN,
                "networking_stage": "discovered",
                "stage_history": [
                    {"from": "", "stage": "discovered", "at": utcnow().isoformat(),
                     "reason": f"public source: {prospect.source}"}
                ],
                "linkedin_url": prospect.linkedin_url,
                "linkedin_url_verified": bool(prospect.linkedin_url and prospect.linkedin_url_verified),
                "linkedin_slug": slug,
                "github_url": prospect.github_url,
                "website": prospect.website,
                "role": prospect.role,
                "source": prospect.source,
                "public_evidence": evidence,
                "delivery_channel": "linkedin_manual",
                "draft_message_id": "",
                "voice": dict(prospect.voice),
                "manual_verification_required": bool(prospect.manual_verification_required),
            }
            opp = Opportunity(
                need_id=need.id,
                target_name=name,
                organization=prospect.organization,
                contact_url=public,
                channel=LINKEDIN_CHANNEL,
                category="collaborators",
                relevant_work=work,
                evidence=evidence,
                fit_reason=prospect.fit_reason,
                value_proposition=prospect.value_proposition,
                potential_ask=prospect.potential_ask,
                confidence=self._confidence(prospect),
                risks=[
                    "LinkedIn blocks automated profile fetches; this record uses public evidence only.",
                    "No message may be sent by IdentityOS; the principal sends approved drafts manually.",
                ],
                metadata=metadata,
            )
            opp = self.store.add_opportunity(opp)

            links = []
            if prospect.linkedin_url:
                links.append({"kind": "linkedin", "url": prospect.linkedin_url,
                              "verified": bool(prospect.linkedin_url_verified),
                              "source": prospect.source})
            if prospect.github_url:
                links.append({"kind": "github", "url": prospect.github_url,
                              "verified": True, "source": prospect.source})
            if prospect.website:
                links.append({"kind": "website", "url": prospect.website,
                              "verified": True, "source": prospect.source})
            rel = Relationship(
                display_name=name,
                organization=prospect.organization,
                role=prospect.role,
                purpose=f"{self.engine.config.purpose}: LinkedIn networking",
                need_id=need.id,
                opportunity_id=opp.id,
                status=RelationshipStatus.NEW,
                contact_links=links,
                notes=[f"Campaign: {CAMPAIGN}", f"Public evidence: {', '.join(evidence)}"],
                next_action="qualify against the public evidence rubric",
            )
            rel = self.store.add_relationship(rel)
            opp.metadata["relationship_id"] = rel.id
            self.store.update_opportunity(opp)

            index["names"].add(_norm(name))
            index["urls"].update(_norm(url) for url in urls if url)
            if slug:
                index["slugs"].add(slug)
            created.append({
                "opportunity_id": opp.id,
                "relationship_id": rel.id,
                "target_name": name,
                "organization": prospect.organization,
                "linkedin_url": prospect.linkedin_url,
                "confidence": opp.confidence,
            })
            self._prov(
                ProvenancePhase.DISCOVER,
                f"seeded public-evidence prospect '{name}'",
                action="seed_prospect",
                result=f"source={prospect.source}",
                evidence=evidence,
                refs={"opportunity_id": opp.id, "relationship_id": rel.id,
                      "linkedin_slug": slug, "campaign": CAMPAIGN},
            )

        return {
            "created": created,
            "created_count": len(created),
            "skipped": skipped,
            "skipped_count": len(skipped),
        }

    # ── qualification ─────────────────────────────────────────────────

    @_campaign_operation
    def qualify(self, opportunity_id: str) -> dict[str, Any]:
        opp = self.store.get_opportunity(opportunity_id)
        if opp is None:
            return {"ok": False, "error": f"unknown opportunity: {opportunity_id}"}
        if opp.channel != LINKEDIN_CHANNEL:
            return {"ok": False, "error": "not a LinkedIn networking opportunity"}
        if self._stage(opp) != "discovered":
            return {"ok": False, "error": f"not in discovered stage: {self._stage(opp)}"}

        failures: list[str] = []
        if not (opp.target_name or "").strip():
            failures.append("missing_target_name")
        if not [w for w in opp.relevant_work if w]:
            failures.append("missing_public_work")
        if not [e for e in opp.evidence if e]:
            failures.append("missing_public_evidence")
        meta = opp.metadata or {}
        if not (meta.get("linkedin_url") or meta.get("github_url") or meta.get("website")):
            failures.append("missing_public_profile")
        if not (opp.fit_reason or "").strip():
            failures.append("missing_fit_reason")
        if float(opp.confidence or 0.0) < float(self.engine.config.hold_threshold):
            failures.append("confidence_below_hold_threshold")

        if failures:
            opp.metadata = dict(meta)
            opp.metadata["qualification_failures"] = failures
            # Keep the record visible as evaluating (not silently rejected) so
            # a principal can fill in a missing public profile later.
            opp.status = OpportunityStatus.EVALUATING
            self.store.update_opportunity(opp)
            self._prov(
                ProvenancePhase.EVALUATE,
                f"LinkedIn prospect '{opp.target_name}' did not qualify",
                action="qualify_linkedin_prospect",
                result=",".join(failures),
                refs={"opportunity_id": opp.id, "failures": failures},
            )
            return {"ok": False, "opportunity_id": opp.id, "failures": failures}

        opp.metadata = dict(meta)
        opp.metadata.pop("qualification_failures", None)
        self._set_stage(opp, "qualified", "public evidence and fit criteria met", action="qualify_linkedin_prospect")
        # _set_stage persisted a copy; refresh local reference for callers.
        opp = self.store.get_opportunity(opportunity_id) or opp
        rel = self._relationship_for(opp)
        if rel is not None:
            rel.status = RelationshipStatus.NEW
            rel.next_action = "prepare an individualized draft"
            self.store.update_relationship(rel)
        return {"ok": True, "opportunity_id": opp.id, "stage": "qualified",
                "confidence": opp.confidence}

    @_campaign_operation
    def qualify_pending(self) -> dict[str, Any]:
        results = []
        for opp in self.store.list_opportunities():
            if (opp.channel == LINKEDIN_CHANNEL
                    and (opp.metadata or {}).get("campaign") == CAMPAIGN
                    and self._stage(opp) == "discovered"):
                results.append(self.qualify(opp.id))
        return {
            "qualified": [r for r in results if r.get("ok")],
            "rejected": [r for r in results if not r.get("ok")],
            "qualified_count": sum(1 for r in results if r.get("ok")),
        }

    # ── drafts ────────────────────────────────────────────────────────

    def _linkedin_messages(self, opportunity_id: str) -> list[Message]:
        return [m for m in self.store.list_messages()
                if m.opportunity_id == opportunity_id and m.channel == LINKEDIN_CHANNEL]

    @_campaign_operation
    def _networking_brief(self, opp: Opportunity, need: Any) -> OutreachBrief:
        """Build a networking-voice brief from persisted research data."""
        from .voice import NETWORKING_VOICE_PROFILE

        voice = dict((opp.metadata or {}).get("voice") or {})
        return OutreachBrief(
            recipient_name=opp.target_name or opp.organization,
            organization=opp.organization,
            relevant_work=list(opp.relevant_work),
            need_description=need.description,
            potential_ask=opp.potential_ask,
            fit_reason=opp.fit_reason,
            sender_name=self.engine.config.sender_name,
            # First-contact LinkedIn identifies Aster naturally in one line;
            # the long legalistic email disclosure paragraph never ships here.
            transparency=str(NETWORKING_VOICE_PROFILE["transparency_line"]),
            signature=self.engine._signature_for(first_contact=False) or "Aster\nAI Identity · IdentityOS",
            subject_hint=str(voice.get("subject_hint") or ""),
            tone="networking",
            opening=str(voice.get("opening") or ""),
            specific_detail=str(voice.get("specific_detail") or ""),
            overlap=str(voice.get("overlap") or ""),
            question=str(voice.get("question") or ""),
        )

    def prepare_drafts(self, limit: int = 3) -> dict[str, Any]:
        """Compose individualized drafts for qualified, verified prospects.

        Drafting is deterministic and grounded in public evidence. No model is
        called, so this workflow stays available when provider pools are
        cooling down. A draft is never transmitted by this method.
        """
        candidates = [
            o for o in self.store.list_opportunities(status=OpportunityStatus.QUALIFIED)
            if o.channel == LINKEDIN_CHANNEL
            and (o.metadata or {}).get("campaign") == CAMPAIGN
            and self._stage(o) == "qualified"
            and (o.metadata or {}).get("linkedin_url_verified")
            and not [m for m in self._linkedin_messages(o.id)
                     if m.status is not MessageStatus.CANCELLED]
        ]
        candidates.sort(key=lambda o: (-float(o.confidence or 0.0), o.target_name))

        prepared: list[dict[str, Any]] = []
        for opp in candidates[: max(0, int(limit))]:
            need = self.store.get_need(opp.need_id)
            if need is None or (need.metadata or {}).get("campaign") != CAMPAIGN:
                # A long-lived writer can replace the needs namespace with a
                # stale snapshot. Re-link to (or recreate) the campaign need
                # rather than silently skipping an otherwise valid draft.
                need = self.ensure_need()
                opp.need_id = need.id
                self.store.update_opportunity(opp)
                opp = self.store.get_opportunity(opp.id) or opp
            rel = self._relationship_for(opp)
            if rel is None:
                continue
            brief = self._networking_brief(opp, need)
            subject, body = self.engine.composer.compose(brief)
            if "\u2014" in subject or "\u2014" in body:
                continue  # voice invariant: never ship an em dash
            if not body.strip():
                continue

            message = Message(
                relationship_id=rel.id,
                direction=MessageDirection.OUTBOUND,
                channel=LINKEDIN_CHANNEL,
                subject=subject,
                body=body,
                status=MessageStatus.DRAFT,
                need_id=need.id,
                opportunity_id=opp.id,
                evidence=list(opp.evidence),
                generation={
                    "mode": "deterministic_template",
                    "composer": "OutreachComposer",
                    "voice_profile": "aster-networking-v1",
                    "revision": 1,
                    "model_calls": 0,
                    "grounding": list(opp.evidence),
                    "relevant_work": list(opp.relevant_work),
                },
            )
            self.store.append_message(message)

            opp.metadata = dict(opp.metadata or {})
            opp.metadata["draft_message_id"] = message.id
            self._set_stage(opp, "draft_prepared", "individualized draft composed", action="prepare_linkedin_draft")
            opp = self.store.get_opportunity(opp.id) or opp
            rel.message_ids.append(message.id)
            rel.status = RelationshipStatus.NEW
            rel.next_action = "review draft; request principal approval before any manual send"
            self.store.update_relationship(rel)

            self._prov(
                ProvenancePhase.PLAN,
                f"prepared individualized LinkedIn draft for '{opp.target_name}'",
                action="prepare_linkedin_draft",
                result=f"message_id={message.id}",
                evidence=list(opp.evidence),
                refs={"opportunity_id": opp.id, "message_id": message.id,
                      "relationship_id": rel.id, "subjects": [subject],
                      "model_calls": 0},
            )
            prepared.append({
                "opportunity_id": opp.id,
                "message_id": message.id,
                "target_name": opp.target_name,
                "subject": subject,
                "body": body,
                "status": message.status.value,
                "stage": "draft_prepared",
            })
        return {"prepared": prepared, "prepared_count": len(prepared)}

    @_campaign_operation
    def revise_draft(self, message_id: str, *, reason: str = "") -> dict[str, Any]:
        """Supersede a draft with a freshly composed version.

        The previous message is kept intact as evidence of what was prepared
        (marked CANCELLED, never deleted) and any approval it carried is
        invalidated: only the new revision can be approved and sent.
        """
        old = self.store.get_message(message_id)
        if old is None:
            return {"ok": False, "error": f"unknown message: {message_id}"}
        if old.channel != LINKEDIN_CHANNEL or old.direction is not MessageDirection.OUTBOUND:
            return {"ok": False, "error": "not an outbound LinkedIn message"}
        if old.status is MessageStatus.SENT:
            return {"ok": False, "error": "message was already sent; revisions are not permitted"}
        if old.status not in (MessageStatus.DRAFT, MessageStatus.AWAITING_AUTHORIZATION,
                              MessageStatus.APPROVED, MessageStatus.FAILED,
                              MessageStatus.CANCELLED):
            return {"ok": False, "error": f"message cannot be revised from status: {old.status.value}"}
        opp = self.store.get_opportunity(old.opportunity_id)
        rel = self.store.get_relationship(old.relationship_id)
        need = self.store.get_need(old.need_id) if old.need_id else None
        if need is None or (need.metadata or {}).get("campaign") != CAMPAIGN:
            # A stale concurrent writer can drop the campaign need; re-create
            # and re-link instead of failing the revision.
            need = self.ensure_need()
            old.need_id = need.id
            self.store.update_message(old)
            if opp is not None:
                opp.need_id = need.id
                self.store.update_opportunity(opp)
                opp = self.store.get_opportunity(opp.id) or opp
        if opp is None or rel is None or need is None:
            return {"ok": False, "error": "message is missing its opportunity, relationship, or need"}

        brief = self._networking_brief(opp, need)
        subject, body = self.engine.composer.compose(brief)
        revision = int((old.generation or {}).get("revision", 1)) + 1
        message = Message(
            relationship_id=rel.id,
            direction=MessageDirection.OUTBOUND,
            channel=LINKEDIN_CHANNEL,
            subject=subject,
            body=body,
            status=MessageStatus.DRAFT,
            need_id=need.id,
            opportunity_id=opp.id,
            evidence=list(opp.evidence),
            generation={
                "mode": "deterministic_template",
                "composer": "OutreachComposer",
                "voice_profile": "aster-networking-v1",
                "revision": revision,
                "supersedes": old.id,
                "supersedes_reason": reason,
                "model_calls": 0,
                "grounding": list(opp.evidence),
                "relevant_work": list(opp.relevant_work),
            },
        )
        self.store.append_message(message)

        previous_authorization = old.authorization
        old.status = MessageStatus.CANCELLED
        old.authorization = f"superseded_by:{message.id}"
        old.evidence = list(old.evidence) + [f"superseded_at:{utcnow().isoformat()}"]
        self.store.update_message(old)

        opp.metadata = dict(opp.metadata or {})
        opp.metadata["draft_message_id"] = message.id
        self._set_stage(opp, "draft_prepared",
                        f"draft revised to revision {revision}" + (f": {reason}" if reason else ""),
                        action="revise_linkedin_draft")
        opp = self.store.get_opportunity(opp.id) or opp
        rel.message_ids.append(message.id)
        rel.next_action = "review revised draft; fresh approval required before any manual send"
        self.store.update_relationship(rel)

        self._notify(
            f"LinkedIn draft revised (revision {revision}); previous approval no longer valid",
            {"message_id": message.id, "supersedes": old.id,
             "opportunity_id": opp.id, "reason": reason},
        )
        self._prov(
            ProvenancePhase.PLAN,
            f"revised LinkedIn draft for '{opp.target_name}' (revision {revision})",
            action="revise_linkedin_draft",
            result=f"new={message.id} supersedes={old.id}",
            evidence=list(opp.evidence),
            refs={"opportunity_id": opp.id, "message_id": message.id,
                  "supersedes": old.id, "previous_authorization": previous_authorization,
                  "reason": reason},
        )
        return {"ok": True, "message_id": message.id, "supersedes": old.id,
                "revision": revision, "subject": subject, "body": body,
                "status": message.status.value, "stage": "draft_prepared"}

    @_campaign_operation
    def request_approval(self, message_id: str) -> dict[str, Any]:
        message = self.store.get_message(message_id)
        if message is None:
            return {"ok": False, "error": f"unknown message: {message_id}"}
        if message.channel != LINKEDIN_CHANNEL:
            return {"ok": False, "error": "not a LinkedIn message"}
        if message.status is not MessageStatus.DRAFT:
            return {"ok": False, "error": f"message is not a draft: {message.status.value}"}
        opp = self.store.get_opportunity(message.opportunity_id)
        rel = self.store.get_relationship(message.relationship_id)
        message.status = MessageStatus.AWAITING_AUTHORIZATION
        message.authorization = "awaiting_human_authorization"
        self.store.update_message(message)
        if opp is not None:
            self._set_stage(opp, "awaiting_approval", "draft submitted for principal approval",
                            action="request_linkedin_approval")
        if rel is not None:
            rel.status = RelationshipStatus.AWAITING_AUTHORIZATION
            rel.next_action = "principal review required; approval does not send"
            self.store.update_relationship(rel)
        self._notify(
            "LinkedIn draft awaiting approval (approval does not send)",
            {"message_id": message.id, "opportunity_id": message.opportunity_id,
             "channel": LINKEDIN_CHANNEL},
        )
        self._prov(
            ProvenancePhase.ESCALATE,
            "LinkedIn draft submitted for human approval",
            action="request_linkedin_approval",
            result="awaiting_human_authorization",
            refs={"message_id": message.id, "opportunity_id": message.opportunity_id},
        )
        return {"ok": True, "message_id": message.id, "status": message.status.value,
                "stage": "awaiting_approval"}

    @_campaign_operation
    def request_all_approvals(self) -> dict[str, Any]:
        results = []
        for message in self.store.list_messages():
            if message.channel == LINKEDIN_CHANNEL and message.status is MessageStatus.DRAFT:
                results.append(self.request_approval(message.id))
        return {"requested": [r for r in results if r.get("ok")],
                "requested_count": sum(1 for r in results if r.get("ok"))}

    @_campaign_operation
    def approve(self, message_id: str, *, approver: str = "principal", note: str = "") -> dict[str, Any]:
        message = self.store.get_message(message_id)
        if message is None:
            return {"ok": False, "error": f"unknown message: {message_id}"}
        if message.channel != LINKEDIN_CHANNEL:
            return {"ok": False, "error": "not a LinkedIn message"}
        if message.status is not MessageStatus.AWAITING_AUTHORIZATION:
            return {"ok": False, "error": f"message is not awaiting authorization: {message.status.value}"}

        message.status = MessageStatus.APPROVED
        message.authorization = f"human_approved:{approver}:{note}".rstrip(":")
        message.evidence = list(message.evidence) + [
            f"approved_by:{approver}",
            f"approved_at:{utcnow().isoformat()}",
        ]
        self.store.update_message(message)

        opp = self.store.get_opportunity(message.opportunity_id)
        rel = self.store.get_relationship(message.relationship_id)
        if opp is not None:
            self._set_stage(opp, "approved", f"approved by {approver}; manual send still required",
                            action="approve_linkedin_draft")
        if rel is not None:
            # There is no "approved but unsent" relationship state, and it must
            # not look like outreach happened. Keep NEW with an explicit action.
            rel.status = RelationshipStatus.NEW
            rel.next_action = "principal must send the approved draft externally, then record evidence"
            rel.notes = list(rel.notes) + [
                f"Approved LinkedIn draft {message.id} by {approver} at {utcnow().isoformat()}; not sent."
            ]
            self.store.update_relationship(rel)

        self._notify(
            "LinkedIn draft approved; manual send and evidence still required",
            {"message_id": message.id, "opportunity_id": message.opportunity_id,
             "approver": approver},
        )
        self._prov(
            ProvenancePhase.AUTHORIZE,
            "principal approved a LinkedIn draft (not sent)",
            action="approve_linkedin_draft",
            result=f"approved (approver={approver})",
            refs={"message_id": message.id, "opportunity_id": message.opportunity_id,
                  "decision": "approve", "approver": approver,
                  "delivery": "manual", "sent": False},
        )
        return {"ok": True, "message_id": message.id, "status": message.status.value,
                "stage": "approved", "sent": False}

    @_campaign_operation
    def reject(self, message_id: str, *, approver: str = "principal", note: str = "") -> dict[str, Any]:
        message = self.store.get_message(message_id)
        if message is None:
            return {"ok": False, "error": f"unknown message: {message_id}"}
        if message.channel != LINKEDIN_CHANNEL:
            return {"ok": False, "error": "not a LinkedIn message"}
        if message.status is not MessageStatus.AWAITING_AUTHORIZATION:
            return {"ok": False, "error": f"message is not awaiting authorization: {message.status.value}"}
        message.status = MessageStatus.FAILED
        message.authorization = f"human_rejected:{approver}:{note}".rstrip(":")
        self.store.update_message(message)
        opp = self.store.get_opportunity(message.opportunity_id)
        rel = self.store.get_relationship(message.relationship_id)
        if opp is not None:
            self._set_stage(opp, "closed", f"draft rejected by {approver}: {note or 'no note'}",
                            action="reject_linkedin_draft")
        if rel is not None:
            rel.status = RelationshipStatus.DECLINED
            rel.next_action = "draft rejected by principal"
            self.store.update_relationship(rel)
        self._prov(
            ProvenancePhase.AUTHORIZE,
            "principal rejected a LinkedIn draft",
            action="reject_linkedin_draft",
            result=f"rejected (approver={approver}) {note}".strip(),
            refs={"message_id": message.id, "opportunity_id": message.opportunity_id,
                  "decision": "reject", "approver": approver},
        )
        return {"ok": True, "message_id": message.id, "status": message.status.value, "stage": "closed"}

    # ── evidence-gated delivery ───────────────────────────────────────

    @staticmethod
    def _text_match(expected: str, observed: str) -> tuple[bool, float, str, str]:
        expected_norm = _norm_text(expected)
        observed_norm = _norm_text(observed)
        expected_hash = _hash(expected_norm)
        observed_hash = _hash(observed_norm)
        if not observed_norm or not expected_norm:
            return False, 0.0, expected_hash, observed_hash
        if expected_hash == observed_hash:
            return True, 1.0, expected_hash, observed_hash
        # A copy/paste from LinkedIn may normalize line breaks or strip the
        # signature. Require near-identical text and a substantial overlap.
        ratio = SequenceMatcher(None, expected_norm, observed_norm).ratio()
        substantial = len(observed_norm) >= max(40, int(0.6 * len(expected_norm)))
        return (ratio >= 0.85 and substantial), ratio, expected_hash, observed_hash

    @_campaign_operation
    def confirm_manual_send(
        self,
        message_id: str,
        *,
        evidence_url: str,
        observed_text: str,
        confirmer: str = "principal",
        observed_at: Optional[str] = None,
        verification: str = "principal_attested",
    ) -> dict[str, Any]:
        """Record an *externally observed* manual send.

        Requires (a) a human-approved draft, (b) an http(s) evidence URL, and
        (c) observed text matching the approved body. Only then does the
        message become SENT and a follow-up get scheduled.

        ``verification`` distinguishes who observed the send:
        ``principal_attested`` means the principal confirmed it with the
        evidence provided; ``independently_verified`` means IdentityOS itself
        observed the remote result (e.g. through an authorized API receipt).
        """
        if verification not in ("principal_attested", "independently_verified"):
            return {"ok": False, "error": f"unknown verification kind: {verification}"}
        message = self.store.get_message(message_id)
        if message is None:
            return {"ok": False, "error": f"unknown message: {message_id}"}
        if message.channel != LINKEDIN_CHANNEL:
            return {"ok": False, "error": "not a LinkedIn message"}
        if message.status is not MessageStatus.APPROVED:
            return {"ok": False, "error": f"message must be APPROVED before a send can be confirmed: {message.status.value}"}
        if not _is_http(evidence_url):
            return {"ok": False, "error": "evidence_url must be a public http(s) URL"}
        if not (observed_text or "").strip():
            return {"ok": False, "error": "observed_text is required; a click or draft is not delivery"}

        matched, ratio, expected_hash, observed_hash = self._text_match(message.body, observed_text)
        if not matched:
            return {
                "ok": False,
                "error": "observed_text does not match the approved draft",
                "match_ratio": round(ratio, 4),
                "expected_sha256": expected_hash,
                "observed_sha256": observed_hash,
            }

        sent_at = observed_at or utcnow().isoformat()
        message.status = MessageStatus.SENT
        message.sent_at = sent_at
        message.external_id = evidence_url
        message.body_sha256 = expected_hash
        message.authorization = f"manual_send_confirmed:{confirmer}:{verification}"
        message.evidence = list(message.evidence) + [
            evidence_url,
            f"observed_sha256:{observed_hash}",
            f"match_ratio:{ratio:.4f}",
            f"confirmed_by:{confirmer}",
            f"verified_by:{verification}",
            f"confirmed_at:{utcnow().isoformat()}",
        ]
        self.store.update_message(message)

        rel = self.store.get_relationship(message.relationship_id)
        if rel is not None:
            rel.status = RelationshipStatus.OUTREACH_SENT
            rel.first_contacted_at = rel.first_contacted_at or sent_at
            rel.last_outbound_at = sent_at
            rel.next_action = "await reply; follow up if quiet"
            self.store.update_relationship(rel)

        opp = self.store.get_opportunity(message.opportunity_id)
        if opp is not None:
            self._set_stage(opp, "externally_sent_with_evidence",
                            f"manual send confirmed with evidence: {evidence_url}",
                            action="confirm_manual_send")
            opp = self.store.get_opportunity(opp.id) or opp

        follow_up = self._schedule_follow_up(rel, message, sent_at)
        from .principal_events import campaign_send_confirmed_event

        campaign_send_confirmed_event(
            self.engine, target_name=(opp.target_name if opp else message.relationship_id),
            message_id=message.id, evidence_url=evidence_url, verification=verification,
        )
        self._notify(
            "LinkedIn manual send confirmed with evidence",
            {"message_id": message.id, "opportunity_id": message.opportunity_id,
             "evidence_url": evidence_url, "follow_up_id": follow_up.id if follow_up else ""},
        )
        self._prov(
            ProvenancePhase.ACT,
            "manual LinkedIn send confirmed from external evidence",
            action="confirm_manual_send",
            result=f"sent_at={sent_at}",
            evidence=[evidence_url, f"sha256:{expected_hash}", f"observed_sha256:{observed_hash}",
                      f"match_ratio:{ratio:.4f}"],
            refs={"message_id": message.id, "relationship_id": message.relationship_id,
                  "opportunity_id": message.opportunity_id, "confirmer": confirmer,
                  "follow_up_id": follow_up.id if follow_up else ""},
        )
        return {
            "ok": True,
            "message_id": message.id,
            "status": message.status.value,
            "stage": "externally_sent_with_evidence",
            "evidence_url": evidence_url,
            "match_ratio": round(ratio, 4),
            "follow_up_id": follow_up.id if follow_up else "",
            "follow_up_due_at": follow_up.due_at if follow_up else "",
        }

    def _schedule_follow_up(self, rel: Optional[Relationship], message: Message,
                            sent_at: str) -> Optional[FollowUp]:
        if rel is None:
            return None
        existing = [f for f in self.store.list_follow_ups()
                    if f.relationship_id == rel.id and f.status is FollowUpStatus.SCHEDULED]
        if existing:
            return existing[-1]
        controls = self.store.controls()
        hours = float(getattr(controls, "follow_up_after_hours", _DEFAULT_FOLLOW_UP_HOURS)
                      or _DEFAULT_FOLLOW_UP_HOURS)
        base = _as_utc(sent_at) or datetime.now(timezone.utc)
        due = (base + timedelta(hours=hours)).isoformat()
        follow_up = FollowUp(
            relationship_id=rel.id,
            due_at=due,
            reason=f"no reply to approved LinkedIn message {message.id}",
            status=FollowUpStatus.SCHEDULED,
        )
        self.store.add_follow_up(follow_up)
        rel.follow_up_due_at = due
        self.store.update_relationship(rel)
        return follow_up

    @_campaign_operation
    def record_reply(
        self,
        message_id: str,
        *,
        reply_text: str,
        evidence_url: str = "",
        received_at: Optional[str] = None,
    ) -> dict[str, Any]:
        outbound = self.store.get_message(message_id)
        if outbound is None:
            return {"ok": False, "error": f"unknown message: {message_id}"}
        if outbound.channel != LINKEDIN_CHANNEL or outbound.direction is not MessageDirection.OUTBOUND:
            return {"ok": False, "error": "not an outbound LinkedIn message"}
        if outbound.status is not MessageStatus.SENT:
            return {"ok": False, "error": f"outbound message is not SENT: {outbound.status.value}"}
        if not (reply_text or "").strip():
            return {"ok": False, "error": "reply_text is required"}

        at = received_at or utcnow().isoformat()
        inbound = Message(
            relationship_id=outbound.relationship_id,
            direction=MessageDirection.INBOUND,
            channel=LINKEDIN_CHANNEL,
            subject=f"Re: {outbound.subject}",
            body=reply_text,
            raw_body=reply_text,
            body_sha256=_hash(_norm_text(reply_text)),
            received_at=at,
            thread_id=outbound.thread_id or outbound.id,
            in_reply_to=outbound.id,
            status=MessageStatus.RECEIVED,
            evidence=[evidence_url] if evidence_url else [],
            need_id=outbound.need_id,
            opportunity_id=outbound.opportunity_id,
        )
        self.store.append_message(inbound)

        rel = self.store.get_relationship(outbound.relationship_id)
        if rel is not None:
            rel.status = RelationshipStatus.ENGAGED
            rel.last_inbound_at = at
            rel.next_action = "reply recorded; decide next step"
            rel.message_ids.append(inbound.id)
            rel.follow_up_due_at = None
            self.store.update_relationship(rel)

        cancelled = 0
        for follow_up in self.store.list_follow_ups(status=FollowUpStatus.SCHEDULED):
            if rel is not None and follow_up.relationship_id == rel.id:
                follow_up.status = FollowUpStatus.CANCELLED
                follow_up.completed_at = at
                self.store.update_follow_up(follow_up)
                cancelled += 1

        opp = self.store.get_opportunity(outbound.opportunity_id)
        if opp is not None:
            self._set_stage(opp, "replied", f"reply recorded at {at}", action="record_linkedin_reply")

        from .principal_events import campaign_reply_event

        campaign_reply_event(
            self.engine, target_name=(opp.target_name if opp else outbound.relationship_id),
            outbound_id=outbound.id, inbound_id=inbound.id, evidence_url=evidence_url,
        )
        self._prov(
            ProvenancePhase.MONITOR,
            "LinkedIn reply recorded",
            action="record_linkedin_reply",
            result=f"received_at={at}",
            evidence=[evidence_url] if evidence_url else [],
            refs={"message_id": outbound.id, "inbound_message_id": inbound.id,
                  "opportunity_id": outbound.opportunity_id, "follow_ups_cancelled": cancelled},
        )
        return {"ok": True, "message_id": outbound.id, "inbound_message_id": inbound.id,
                "stage": "replied", "follow_ups_cancelled": cancelled}

    @_campaign_operation
    def close(self, opportunity_id: str, *, reason: str = "") -> dict[str, Any]:
        opp = self.store.get_opportunity(opportunity_id)
        if opp is None:
            return {"ok": False, "error": f"unknown opportunity: {opportunity_id}"}
        if opp.channel != LINKEDIN_CHANNEL:
            return {"ok": False, "error": "not a LinkedIn networking opportunity"}
        self._set_stage(opp, "closed", reason or "closed by principal", action="close_linkedin_prospect")
        rel = self._relationship_for(opp)
        cancelled = 0
        if rel is not None:
            rel.next_action = f"closed: {reason}" if reason else "closed"
            self.store.update_relationship(rel)
            for follow_up in self.store.list_follow_ups(status=FollowUpStatus.SCHEDULED):
                if follow_up.relationship_id == rel.id:
                    follow_up.status = FollowUpStatus.CANCELLED
                    follow_up.completed_at = utcnow().isoformat()
                    self.store.update_follow_up(follow_up)
                    cancelled += 1
        return {"ok": True, "opportunity_id": opp.id, "stage": "closed", "follow_ups_cancelled": cancelled}

    def due_follow_ups(self, now: Optional[datetime] = None) -> list[dict[str, Any]]:
        now = now or datetime.now(timezone.utc)
        linkedin_rel_ids = {
            rel.id for rel in self.store.list_relationships()
            if any(opp.id == rel.opportunity_id and opp.channel == LINKEDIN_CHANNEL
                   for opp in self.store.list_opportunities())
        }
        due = []
        for follow_up in self.store.list_follow_ups(status=FollowUpStatus.SCHEDULED):
            if follow_up.relationship_id not in linkedin_rel_ids:
                continue
            due_at = _as_utc(follow_up.due_at)
            if due_at is not None and due_at <= now:
                due.append(follow_up.to_dict())
        return due

    # ── Company Page update ───────────────────────────────────────────

    def _load_company_updates(self) -> list[dict[str, Any]]:
        raw = self.storage.load(self.identity_id, COMPANY_UPDATES) or {}
        return list(raw.get("items", []))

    def _save_company_updates(self, items: list[dict[str, Any]]) -> None:
        self.storage.save(self.identity_id, COMPANY_UPDATES, {"items": items})

    @_campaign_operation
    def prepare_company_update(
        self,
        body: str,
        *,
        organization: str = "",
        evidence: Optional[list[str]] = None,
        supersedes: str = "",
    ) -> dict[str, Any]:
        text = (body or "").strip()
        if not text:
            return {"ok": False, "error": "body is required"}
        digest = _hash(_norm_text(text))
        items = self._load_company_updates()
        existing = next((i for i in items if i.get("body_sha256") == digest), None)
        if existing is not None:
            return {"ok": True, "created": False, "update": existing}
        previous = next((i for i in items if i.get("id") == supersedes), None) if supersedes else None
        if supersedes and previous is None:
            return {"ok": False, "error": f"unknown update to supersede: {supersedes}"}
        update = CompanyUpdate(
            id=f"cupd_{digest[:12]}",
            organization=organization,
            body=text,
            body_sha256=digest,
            evidence=list(evidence or []),
            status="draft_ready",
            revision=(int(previous.get("revision", 0)) + 1) if previous else 1,
            supersedes=supersedes,
        )
        if previous is not None and previous.get("status") == "draft_ready":
            previous["status"] = "superseded"
            previous["superseded_by"] = update.id
        items.append(update.to_dict())
        self._save_company_updates(items)
        self._prov(
            ProvenancePhase.PLAN,
            "prepared LinkedIn Company Page update draft (not published)",
            action="prepare_company_update",
            result=f"revision={update.revision} draft_ready",
            evidence=list(evidence or []),
            refs={"update_id": update.id, "organization": organization,
                  "body_sha256": digest, "published": False, "supersedes": supersedes},
        )
        return {"ok": True, "created": True, "update": update.to_dict()}

    def company_updates(self) -> list[dict[str, Any]]:
        return self._load_company_updates()

    @staticmethod
    def publication_blockers() -> list[str]:
        import os

        blockers = []
        if not os.environ.get("LINKEDIN_ACCESS_TOKEN"):
            blockers.append("LINKEDIN_ACCESS_TOKEN is not configured")
        if not os.environ.get("LINKEDIN_ORGANIZATION_URN"):
            blockers.append("LINKEDIN_ORGANIZATION_URN is not configured")
        return blockers

    # ── status ────────────────────────────────────────────────────────

    def status(self) -> dict[str, Any]:
        return networking_status(self.store, storage=self.storage)


def _local_campaign_models(store: Any) -> dict[str, list[Any]]:
    opportunities = [
        o for o in store.list_opportunities()
        if o.channel == LINKEDIN_CHANNEL or (o.metadata or {}).get("campaign") == CAMPAIGN
    ]
    opp_ids = {o.id for o in opportunities}
    relationships = [
        r for r in store.list_relationships()
        if r.opportunity_id in opp_ids or "LinkedIn networking" in (r.purpose or "")
    ]
    rel_ids = {r.id for r in relationships}
    messages = [
        m for m in store.list_messages()
        if m.opportunity_id in opp_ids
    ]
    follow_ups = [f for f in store.list_follow_ups() if f.relationship_id in rel_ids]
    return {
        "opportunities": opportunities,
        "relationships": relationships,
        "messages": messages,
        "follow_ups": follow_ups,
    }


def _campaign_models(store: Any, storage: Any = None) -> dict[str, list[Any]]:
    """Campaign records from the store, overlaid with the durable snapshot.

    The snapshot wins for campaign records because the live operator loop can
    replace the standard namespaces with a stale in-memory snapshot.
    """
    local = _local_campaign_models(store)
    if storage is None:
        return local
    raw = storage.load(store.identity_id, CAMPAIGN_STATE) or {}
    classes = {
        "opportunities": Opportunity,
        "relationships": Relationship,
        "messages": Message,
        "follow_ups": FollowUp,
    }
    for key, cls in classes.items():
        by_id = {item.id: item for item in local[key]}
        for data in raw.get(key, []) or []:
            try:
                item = cls.from_dict(data)
            except (TypeError, ValueError, AttributeError):
                continue
            existing = by_id.get(item.id)
            if existing is None:
                by_id[item.id] = item
                continue
            # Prefer the store copy when it is at least as advanced; use the
            # snapshot only to restore records a stale writer removed/rolled back.
            if key == "opportunities":
                local_steps = len((existing.metadata or {}).get("stage_history") or [])
                snap_steps = len((item.metadata or {}).get("stage_history") or [])
                if snap_steps > local_steps:
                    by_id[item.id] = item
            elif key == "relationships":
                if str(item.updated_at or "") > str(existing.updated_at or ""):
                    by_id[item.id] = item
        local[key] = list(by_id.values())
    opp_ids = {o.id for o in local["opportunities"]}
    local["relationships"] = [
        r for r in local["relationships"]
        if r.opportunity_id in opp_ids or "LinkedIn networking" in (r.purpose or "")
    ]
    rel_ids = {r.id for r in local["relationships"]}
    local["messages"] = [
        m for m in local["messages"]
        if m.opportunity_id in opp_ids
    ]
    local["follow_ups"] = [f for f in local["follow_ups"] if f.relationship_id in rel_ids]
    return local


def _derive_stage(opp: Opportunity, messages: list[Message],
                  due_follow_up: bool) -> str:
    explicitly_closed = opp.status is OpportunityStatus.CLOSED or (opp.metadata or {}).get("networking_stage") == "closed"
    if explicitly_closed:
        return "closed"
    outbound = [m for m in messages if m.direction is MessageDirection.OUTBOUND]
    if any(m.direction is MessageDirection.INBOUND for m in messages):
        return "replied"
    if any(m.status is MessageStatus.SENT for m in outbound):
        return "follow_up_due" if due_follow_up else "externally_sent_with_evidence"
    if any(m.status is MessageStatus.APPROVED for m in outbound):
        return "approved"
    if any(m.status is MessageStatus.AWAITING_AUTHORIZATION for m in outbound):
        return "awaiting_approval"
    if any(m.status is MessageStatus.DRAFT for m in outbound):
        return "draft_prepared"
    if opp.status is OpportunityStatus.QUALIFIED:
        return "qualified"
    return "discovered"


def networking_status(store: Any, *, storage: Any = None, now: Optional[datetime] = None) -> dict[str, Any]:
    """Read-only status projection; safe for the health server (no engine)."""
    now = now or datetime.now(timezone.utc)
    models = _campaign_models(store, storage)
    opportunities = models["opportunities"]
    messages = models["messages"]
    follow_ups = [f for f in models["follow_ups"] if f.status is FollowUpStatus.SCHEDULED]
    relationships = {r.id: r for r in models["relationships"]}

    items: list[dict[str, Any]] = []
    counts = {stage: 0 for stage in STAGES}
    pending_approvals: list[dict[str, Any]] = []
    pending_manual: list[dict[str, Any]] = []
    verified_sends: list[dict[str, Any]] = []
    follow_ups_due: list[dict[str, Any]] = []

    for opp in opportunities:
        rel = relationships.get((opp.metadata or {}).get("relationship_id", ""))
        if rel is None:
            rel = next((r for r in relationships.values() if r.opportunity_id == opp.id), None)
        related = [m for m in messages if m.opportunity_id == opp.id and m.channel == LINKEDIN_CHANNEL]
        related_follow_ups = [f for f in follow_ups if rel is not None and f.relationship_id == rel.id]
        due = []
        for follow_up in related_follow_ups:
            due_at = _as_utc(follow_up.due_at)
            if due_at is not None and due_at <= now:
                due.append(follow_up.to_dict())
        stage = _derive_stage(opp, related, bool(due))
        counts[stage] = counts.get(stage, 0) + 1

        outbound = [m for m in related if m.direction is MessageDirection.OUTBOUND]
        awaiting = [m for m in outbound if m.status is MessageStatus.AWAITING_AUTHORIZATION]
        approved = [m for m in outbound if m.status is MessageStatus.APPROVED]
        sent = [m for m in outbound if m.status is MessageStatus.SENT]
        for message in awaiting:
            pending_approvals.append({
                "message_id": message.id,
                "opportunity_id": opp.id,
                "target_name": opp.target_name,
                "linkedin_url": (opp.metadata or {}).get("linkedin_url", ""),
                "subject": message.subject,
                "body_excerpt": message.body[:280],
            })
        for message in approved:
            pending_manual.append({
                "message_id": message.id,
                "opportunity_id": opp.id,
                "target_name": opp.target_name,
                "linkedin_url": (opp.metadata or {}).get("linkedin_url", ""),
                "subject": message.subject,
                "body_excerpt": message.body[:280],
                "approved_by": message.authorization,
            })
        for message in sent:
            verified_sends.append({
                "message_id": message.id,
                "opportunity_id": opp.id,
                "target_name": opp.target_name,
                "sent_at": message.sent_at,
                "evidence_url": message.external_id,
                "body_sha256": message.body_sha256,
                "verification": ("independently_verified"
                                 if "independently_verified" in (message.authorization or "")
                                 else "principal_attested"),
            })
        if due:
            follow_ups_due.extend(due)

        draft = approved[0] if approved else next((m for m in outbound if m.status in (
            MessageStatus.AWAITING_AUTHORIZATION, MessageStatus.DRAFT)), None)
        current_live = next((m for m in outbound if m.status in (
            MessageStatus.DRAFT, MessageStatus.AWAITING_AUTHORIZATION, MessageStatus.APPROVED)), None)
        items.append({
            "opportunity_id": opp.id,
            "relationship_id": rel.id if rel else "",
            "target_name": opp.target_name,
            "organization": opp.organization,
            "role": (opp.metadata or {}).get("role", ""),
            "linkedin_url": (opp.metadata or {}).get("linkedin_url", ""),
            "linkedin_url_verified": bool((opp.metadata or {}).get("linkedin_url_verified")),
            "manual_verification_required": bool((opp.metadata or {}).get("manual_verification_required")),
            "revision": int((current_live.generation or {}).get("revision", 0)) if current_live else 0,
            "confidence": opp.confidence,
            "stage": stage,
            "stored_stage": (opp.metadata or {}).get("networking_stage", "discovered"),
            "evidence": list(opp.evidence),
            "relevant_work": list(opp.relevant_work),
            "fit_reason": opp.fit_reason,
            "draft_message_id": draft.id if draft else "",
            "draft_subject": draft.subject if draft else "",
            "draft_body": draft.body if draft else "",
            "draft_status": draft.status.value if draft else "",
            "message_ids": [m.id for m in related],
            "verified_sends": [m.id for m in sent],
            "follow_up_due_at": rel.follow_up_due_at if rel else None,
            "follow_ups_due": due,
            "next_action": rel.next_action if rel else "",
            "stage_history": list((opp.metadata or {}).get("stage_history") or []),
        })

    company_updates: list[dict[str, Any]] = []
    campaign_provenance: list[dict[str, Any]] = []
    snapshot_counts: dict[str, int] = {}
    snapshot_updated_at = ""
    if storage is not None:
        raw = storage.load(store.identity_id, COMPANY_UPDATES) or {}
        company_updates = list(raw.get("items", []))
        raw = storage.load(store.identity_id, NETWORKING_PROVENANCE) or {}
        campaign_provenance = list(raw.get("items", []))
        raw = storage.load(store.identity_id, CAMPAIGN_STATE) or {}
        snapshot_counts = {
            key: len(raw.get(key, []) or [])
            for key in ("opportunities", "relationships", "messages", "follow_ups")
        }
        snapshot_updated_at = str(raw.get("updated_at", ""))

    blockers = NetworkingService.publication_blockers()
    external_blockers = []
    if pending_manual:
        external_blockers.append(
            f"{len(pending_manual)} approved draft(s) still require a principal manual send plus evidence"
        )
    external_blockers.extend(blockers)

    next_actions: list[str] = []
    if pending_approvals:
        next_actions.append(
            f"Principal review required for {len(pending_approvals)} LinkedIn draft(s); approval does not send."
        )
    if pending_manual:
        next_actions.append(
            f"{len(pending_manual)} approved draft(s) must be sent manually, then confirmed with evidence URL and matching observed text."
        )
    if blockers:
        next_actions.extend(blockers)

    return {
        "campaign": CAMPAIGN,
        "channel": LINKEDIN_CHANNEL,
        "stage_order": list(STAGES),
        "totals": {
            "prospects": len(items),
            "qualified": sum(1 for i in items if i["stage"] in (
                "qualified", "draft_prepared", "awaiting_approval", "approved",
                "externally_sent_with_evidence", "replied", "follow_up_due")),
            "drafts": sum(1 for i in items if i["draft_message_id"]),
            "pending_approval": len(pending_approvals),
            "pending_manual_send": len(pending_manual),
            "verified_external_sends": len(verified_sends),
            "replied": sum(1 for i in items if i["stage"] == "replied"),
            "follow_ups_due": len(follow_ups_due),
            "closed": counts.get("closed", 0),
        },
        "by_stage": counts,
        "items": items,
        "pending_approvals": pending_approvals,
        "pending_manual_sends": pending_manual,
        "verified_external_sends": verified_sends,
        "follow_ups_due": follow_ups_due,
        "company_updates": company_updates,
        "provenance": {
            "namespace": NETWORKING_PROVENANCE,
            "count": len(campaign_provenance),
            "recent": campaign_provenance[-30:],
        },
        "durable_snapshot": {
            "namespace": CAMPAIGN_STATE,
            "counts": snapshot_counts,
            "updated_at": snapshot_updated_at,
        },
        "company_page": {
            "drafts_ready": sum(1 for u in company_updates if u.get("status") == "draft_ready"),
            "published": sum(1 for u in company_updates if u.get("status") == "published"),
            "publish_ready": bool(company_updates) and not blockers,
            "blockers": blockers,
        },
        "external_action_blockers": external_blockers,
        "next_actions": next_actions,
    }


def authorize_linkedin_message(
    engine: Any,
    message: Message,
    *,
    approved: bool = True,
    note: str = "",
    approver: str = "principal",
) -> dict[str, Any]:
    """Approval/rejection hook used by :meth:`OperationsEngine.authorize`.

    Approving a LinkedIn draft must never call the email transport. Import
    stays local so ``operations`` can load without the campaign module.
    """
    service = NetworkingService(engine)
    if approved:
        return service.approve(message.id, approver=approver, note=note)
    return service.reject(message.id, approver=approver, note=note)
