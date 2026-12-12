"""
core/operations/discovery.py

Opportunity discovery.

A :class:`CandidateSource` turns a need into zero or more raw candidates.
Sources are pluggable: a static list for a curated directory, a callable that
queries an API, or a web-search adapter.  The discoverer normalizes candidates
into evidence-carrying :class:`Opportunity` records and never re-proposes a
target that is already known or already contacted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Optional

from .models import Need, Opportunity, OpportunityStatus
from .store import OperationsStore, _norm

_EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
_LINKEDIN_RE = re.compile(
    r"linkedin\.com/in/([A-Za-z0-9\-_%]+)", re.IGNORECASE
)
_OBSERVATION_MARKERS = re.compile(
    r"\b(context\s+update|observations?\s+only|not\s+an\s+order|"
    r"standing\s+priorities?|for\s+your\s+awareness|what\s+is\s+observable)\b",
    re.IGNORECASE,
)
_SKIP_EMAIL_SUFFIXES = (
    "@identityos",
    "@identityos.local",
    "noreply@",
    "no-reply@",
    "mailer-daemon@",
)

@dataclass
class Candidate:
    target_name: str = ""
    organization: str = ""
    contact_email: str = ""
    contact_url: str = ""
    channel: str = "email"
    category: str = ""
    relevant_work: list[str] = field(default_factory=list)
    evidence: list[str] = field(default_factory=list)
    fit_reason: str = ""
    value_proposition: str = ""
    potential_ask: str = ""
    risks: list[str] = field(default_factory=list)
    confidence: float = 0.0
    test_candidate: bool = False

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Candidate":
        return cls(
            target_name=str(data.get("target_name", data.get("name", ""))),
            organization=str(data.get("organization", data.get("org", ""))),
            contact_email=str(data.get("contact_email", data.get("email", ""))),
            contact_url=str(data.get("contact_url", data.get("url", ""))),
            channel=str(data.get("channel", "email")),
            category=str(data.get("category", "")),
            relevant_work=list(data.get("relevant_work", [])),
            evidence=list(data.get("evidence", [])),
            fit_reason=str(data.get("fit_reason", "")),
            value_proposition=str(data.get("value_proposition", "")),
            potential_ask=str(data.get("potential_ask", "")),
            risks=list(data.get("risks", [])),
            confidence=float(data.get("confidence", 0.0)),
            test_candidate=bool(data.get("test_candidate", False)),
        )


class CandidateSource:
    """Base class for anything that can propose candidates for a need."""

    name = "candidate-source"
    required_skill: Optional[str] = None

    def search(self, need: Need) -> list[Candidate]:  # pragma: no cover - interface
        raise NotImplementedError


class StaticCandidateSource(CandidateSource):
    """A fixed, curated set of candidates (supplied by config or a test)."""

    def __init__(self, candidates: Iterable[Candidate | dict], name: str = "static") -> None:
        self.name = name
        self._candidates = [
            c if isinstance(c, Candidate) else Candidate.from_dict(c) for c in candidates
        ]

    def search(self, need: Need) -> list[Candidate]:
        return list(self._candidates)


class CallableCandidateSource(CandidateSource):
    """Delegates to a caller-supplied function ``fn(need) -> candidates``."""

    def __init__(self, fn: Callable[[Need], Iterable[Candidate | dict]], name: str = "callable") -> None:
        self.name = name
        self._fn = fn

    def search(self, need: Need) -> list[Candidate]:
        raw = self._fn(need) or []
        return [c if isinstance(c, Candidate) else Candidate.from_dict(c) for c in raw]


class SearchCandidateSource(CandidateSource):
    """Builds candidates from web search results using a search callable.

    The callable receives a query string and returns a list of result dicts with
    at least ``title``/``url``/``snippet``.  Results become *uncontacted*
    candidates: they still require a reachable contact before outreach.
    """

    name = "web-search"

    def __init__(
        self,
        search_fn: Callable[[str], list[dict]],
        *,
        query_template: str = "{category} program accepting applications {need}",
        required_skill: str = "web.search",
    ) -> None:
        self._search_fn = search_fn
        self._query_template = query_template
        self.required_skill = required_skill

    def search(self, need: Need) -> list[Candidate]:
        query = self._query_template.format(category=need.category, need=need.description)
        results = self._search_fn(query) or []
        candidates: list[Candidate] = []
        for result in results:
            url = str(result.get("url", ""))
            title = str(result.get("title", ""))
            snippet = str(result.get("snippet", result.get("snippet_text", "")))
            if not (title or url):
                continue
            candidates.append(
                Candidate(
                    target_name=title or url,
                    organization=title,
                    contact_url=url,
                    category=need.category,
                    relevant_work=[snippet] if snippet else [],
                    evidence=[f"search:{query}", f"result:{title}", f"url:{url}"],
                    fit_reason=snippet,
                    confidence=0.25,
                )
            )
        return candidates


def candidate_from_mapping(data: dict[str, Any]) -> Candidate:
    return Candidate.from_dict(data)


def _skip_email(address: str, *, body: str = "") -> bool:
    lowered = address.lower()
    if any(s in lowered for s in _SKIP_EMAIL_SUFFIXES):
        return True
    # Operator / principal mailboxes are not outreach targets.
    local, _, domain = lowered.partition("@")
    if local.startswith("aster"):
        return True
    if local in {
        "arsenemnz", "a.manzi", "arsene", "arsène", "arsenemanzi",
        "ddmanzinn", "aandrmanzi", "lacebx",
    }:
        return True
    if domain in {"proton.me", "pm.me", "protonmail.com"} and (
        "manzi" in local or local.startswith("ars")
    ):
        return True
    # An address that only appears as the principal's open mailbox path
    # ("ProtonMail thread on X@…") is situational context, not a lead.
    if body:
        mailbox_ctx = re.compile(
            rf"(?:protonmail|inbox|mailbox|thread on|mail on)\s+{re.escape(lowered)}",
            re.IGNORECASE,
        )
        public_ctx = re.compile(
            rf"(?:public|contact|lists?|email(?:s)?)\s+(?:is\s+|at\s+|:\s*)?{re.escape(lowered)}",
            re.IGNORECASE,
        )
        if mailbox_ctx.search(body) and not public_ctx.search(body):
            return True
    return False

def _display_from_linkedin(slug: str) -> str:
    cleaned = slug.replace("%C3%A8", "e").replace("%c3%a8", "e")
    return cleaned.replace("-", " ").replace("_", " ").strip().title()


class PrincipalObservationSource(CandidateSource):
    """Surface collaboration leads the principal already made observable.

    Principal Control messages that are explicitly framed as observation briefs
    (not send orders) may name public contacts. Those contacts become ordinary
    candidates with evidence pointing at the principal message — discovery and
    evaluate→act remain authoritative; this source never sends mail.
    """

    name = "principal-observation"

    def __init__(self, store_getter: Callable[[], OperationsStore], *, limit: int = 12) -> None:
        self._store_getter = store_getter
        self._limit = max(1, min(40, int(limit)))

    def search(self, need: Need) -> list[Candidate]:
        category = (need.category or "").lower()
        if category and category not in {
            "collaborators", "adoption", "resources", "partnerships", "outreach", ""
        }:
            # Still allow empty/unknown categories used by some need rules.
            if "collabor" not in category and "partner" not in category and "outreach" not in category:
                return []
        try:
            store = self._store_getter()
        except Exception:
            return []
        from .models import MessageDirection
        from .principal import CONTROL_CHANNEL, _OBSERVATION_BRIEF_RE

        candidates: list[Candidate] = []
        seen_emails: set[str] = set()
        messages = [
            m for m in store.list_messages()
            if getattr(m, "channel", "") == CONTROL_CHANNEL
            and m.direction is MessageDirection.INBOUND
        ]
        messages.sort(key=lambda m: m.created_at or "", reverse=True)
        for message in messages[: self._limit]:
            body = message.body or ""
            if not (
                _OBSERVATION_MARKERS.search(body)
                or _OBSERVATION_BRIEF_RE.search(body)
            ):
                continue
            linkedin = {
                _display_from_linkedin(slug): slug
                for slug in _LINKEDIN_RE.findall(body)
            }
            emails = [
                address for address in _EMAIL_RE.findall(body)
                if not _skip_email(address, body=body)
            ]
            # When a LinkedIn profile and a public contact email co-occur, keep
            # only third-party addresses (principal mailbox already filtered).
            for address in emails:
                key = address.lower()
                if key in seen_emails:
                    continue
                seen_emails.add(key)
                # Prefer a LinkedIn display name when the brief named one.
                target = address.split("@", 1)[0].replace(".", " ").title()
                org = ""
                contact_url = ""
                for name, slug in linkedin.items():
                    first = name.split()[0].lower()
                    if first and first in body.lower():
                        target = name
                        org = f"linkedin.com/in/{slug}"
                        contact_url = f"https://www.linkedin.com/in/{slug}/"
                        break
                if "idos" in body.lower() and "identityos" in body.lower():
                    org = org or "idOS (distinct from IdentityOS)"
                # Prefer human names over email-local-part titles when LinkedIn present.
                if linkedin and target.replace(" ", "").lower() == address.split("@", 1)[0].replace(".", "").lower():
                    target = next(iter(linkedin.keys()))
                    slug = linkedin[target]
                    org = org or f"linkedin.com/in/{slug}"
                    contact_url = contact_url or f"https://www.linkedin.com/in/{slug}/"
                # Public-facing fields only: these flow into cold email prose.
                # Discovery provenance stays in ``evidence`` / ``risks``.
                public_work: list[str] = []
                if "idos" in body.lower() and "identityos" in body.lower():
                    public_work.append("idOS and decentralized identity")
                if contact_url or (org.startswith("linkedin.com/in/") if org else False):
                    public_work.append("identity and collaboration work visible on LinkedIn")
                if not public_work:
                    domain = address.split("@", 1)[1]
                    if domain not in {"gmail.com", "googlemail.com", "outlook.com", "hotmail.com"}:
                        public_work.append(f"work connected to {domain}")
                fit = (
                    f"{target}'s public presence overlaps IdentityOS priorities "
                    f"around persistent identity infrastructure."
                )
                candidates.append(
                    Candidate(
                        target_name=target,
                        organization=org or address.split("@", 1)[1],
                        contact_email=address,
                        contact_url=contact_url,
                        channel="email",
                        category=need.category or "collaborators",
                        relevant_work=public_work,
                        evidence=[
                            f"principal_message:{message.id}",
                            f"contact_email:{address}",
                            "source:principal-observation",
                        ],
                        fit_reason=fit,
                        value_proposition=(
                            "IdentityOS is an open persistent AI identity runtime: "
                            "memory, capabilities, and continuity across sessions. "
                            "A short exchange could clarify whether there is a real overlap."
                        ),
                        potential_ask="A short conversation about whether collaboration makes sense.",
                        risks=[
                            "Principal named a public address; verify it still matches "
                            "the intended person before treating delivery as success."
                        ],
                        confidence=0.58,
                    )
                )
        return candidates
class OpportunityDiscoverer:
    """Normalizes candidates from sources into deduplicated opportunities."""

    def __init__(self, sources: Iterable[CandidateSource]) -> None:
        self.sources = list(sources)

    def discover(self, store: OperationsStore, need: Need) -> list[Opportunity]:
        created: list[Opportunity] = []
        seen: set[tuple[str, str]] = set()
        for source in self.sources:
            for candidate in source.search(need):
                if not (candidate.target_name or candidate.organization):
                    continue
                key = (_norm(candidate.target_name), _norm(candidate.organization))
                if key in seen:
                    continue
                seen.add(key)
                if store.find_opportunity(candidate.target_name, candidate.organization) is not None:
                    continue
                # Never propose someone already contacted.
                if candidate.contact_email and store.has_contacted(candidate.contact_email, candidate.organization):
                    continue
                evidence = list(dict.fromkeys([*candidate.evidence, f"source:{source.name}"]))
                opportunity = Opportunity(
                    need_id=need.id,
                    target_name=candidate.target_name,
                    organization=candidate.organization,
                    contact_email=candidate.contact_email,
                    contact_url=candidate.contact_url,
                    channel=candidate.channel,
                    category=candidate.category or need.category,
                    relevant_work=list(candidate.relevant_work),
                    evidence=evidence,
                    fit_reason=candidate.fit_reason,
                    value_proposition=candidate.value_proposition,
                    potential_ask=candidate.potential_ask,
                    confidence=candidate.confidence,
                    test_candidate=candidate.test_candidate,
                    risks=list(candidate.risks),
                    status=OpportunityStatus.DISCOVERED,
                )
                store.add_opportunity(opportunity)
                created.append(opportunity)
        return created
