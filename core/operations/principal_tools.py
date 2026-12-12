"""Model-directed, runtime-authorized capability execution for principal chat.

A principal message may ask Aster to do real work: read a mailbox, fetch a
page, compare sources, or chain two tools.  The model proposes the tool call;
this module is the runtime boundary that decides whether it is allowed, runs
it, observes the result, and records a durable receipt.

Design rules:

* The catalog is derived from :meth:`CapabilityRegistry.tool_catalog`, which
  already filters by the identity's installed capabilities and permission
  grants.  A model can never name a skill the identity is not authorized for.
* Effects are bounded.  Read effects are offered directly.  A small explicit
  set of principal-safe write skills (currently ``email.send``) is offered
  behind a recipient allowlist and the existing authority policy.  Every other
  write/execute effect is refused before the capability is called, so a model
  cannot turn a conversational turn into an unreviewed irreversible action.
* Every call is keyed by ``(message, skill, canonical arguments)``.  A receipt
  is persisted on the inbound message *before* the next model round, so a
  deferred retry reuses the observed result instead of repeating a side
  effect.
* A reply that claims an external action with no successful receipt is
  replaced by an explicit non-execution statement.  The runtime, not the
  model, decides what happened.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from typing import Any, Optional

#: Capability families exposed to a principal message.  This is deliberately
#: narrower than "every installed read skill": browser and device surfaces
#: have ambient side effects even for read-labelled actions, and a phone turn
#: is not a licence to drive them.  Widening this set is a principal decision.
PRINCIPAL_CAPABILITY_FAMILIES = {"web", "text", "email", "engineering_help"}

#: Effects that may be offered without per-call human approval.
READ_EFFECTS = {"read"}

#: Write skills that are principal-safe when their own guards pass.
PRINCIPAL_WRITE_SKILLS = {"email.send"}

#: Bounds.  Schemas and tool output both count against provider limits. Six
#: relevance-ranked schemas plus the meta-tool stay inside an 8k-token/minute
#: free tier; the meta-tool still exposes every authorized skill by name.
NATIVE_TOOL_LIMIT = 6
MAX_RESULT_CHARS = 4000
META_SKILL = "identity__execute"

_RECIPIENT_ENV = "ASTER_PRINCIPAL_EMAIL_RECIPIENTS"
_EMAIL_SPLIT_RE = re.compile(r"[,;\s]+")
_EXTERNAL_CLAIM_RE = re.compile(
    r"\b(?:i|i've|i have|we|we've|we have)\s+"
    r"(sent|emailed|mailed|posted|published|uploaded|deleted|scheduled|"
    r"fetched|retrieved|downloaded|browsed|searched|read|checked)\b",
    re.IGNORECASE,
)
_CLAIM_SKILL_HINTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("sent|emailed|mailed", ("email.send",)),
    ("posted|published|uploaded|deleted|scheduled", ("email.send", "culture_commons", "public_content")),
    ("fetched|retrieved|downloaded", ("web.fetch", "web.extract", "browser", "native_browser")),
    ("browsed|searched", ("web.search", "browser", "native_browser")),
    ("read|checked", ("email.read_inbox", "email.read_inbox_cursor", "email.search_sent", "web.fetch")),
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(args: dict[str, Any]) -> str:
    return json.dumps(args, sort_keys=True, separators=(",", ":"), default=str)


def _bound(text: str, limit: int = MAX_RESULT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + "\n...[truncated by runtime]"


def email_recipient_allowlist() -> tuple[str, ...]:
    """Recipients a principal-directed ``email.send`` may target.

    Configured by ``ASTER_PRINCIPAL_EMAIL_RECIPIENTS``.  When unset, the
    single ``ASTER_TEST_RECIPIENT`` is the only authorized target.  An empty
    allowlist means principal-channel email is unavailable, not unrestricted.
    """
    raw = os.environ.get(_RECIPIENT_ENV, "")
    entries = [part.strip() for part in _EMAIL_SPLIT_RE.split(raw) if part.strip()]
    if not entries:
        test = os.environ.get("ASTER_TEST_RECIPIENT", "").strip()
        if test:
            entries = [test]
    return tuple(sorted({entry.lower() for entry in entries}))


def _recipient_allowed(recipient: str) -> bool:
    allow = email_recipient_allowlist()
    if not allow:
        return False
    target = (recipient or "").strip().lower()
    return target in allow


def authorize_principal_email(
    store: Any,
    *,
    recipient: str,
    subject: str = "",
    body: str = "",
    explicit_principal: bool = False,
    principal_text: str = "",
) -> tuple[bool, str]:
    """Decide whether a principal-channel send may proceed.

    Two distinct authorities can initiate a principal email:

    * a *model-chosen* recipient (tool path) — must appear in the configured
      allowlist; an empty allowlist denies, because the model could invent it;
    * an *explicit* recipient typed by the authenticated principal in durable
      work — is authorized by that text when no allowlist is configured. A
      configured allowlist still applies, because it is a control the
      principal set.

    Content is always evaluated by the authority policy. Nothing here sends;
    it only returns a decision and an exact blocker.
    """
    target = (recipient or "").strip()
    if not target:
        return False, "recipient address is required; no message was sent"
    allow = email_recipient_allowlist()
    normalized = target.lower()
    if allow:
        if normalized not in allow:
            return (
                False,
                "recipient is not in ASTER_PRINCIPAL_EMAIL_RECIPIENTS; "
                "no message was sent",
            )
    elif not (explicit_principal and normalized in (principal_text or "").lower()):
        return (
            False,
            "recipient is not explicitly authorized by the principal and no "
            "allowlist is configured; no message was sent",
        )
    try:
        from .policy import AuthorityPolicy

        decision = AuthorityPolicy(store.controls()).evaluate(
            f"principal-directed email to {target}",
            category="principal_email",
            content=f"{subject}\n{body}",
            mode="content",
        )
        if decision.requires_human:
            return False, decision.reason or "email content requires human authorization"
    except Exception:
        return False, "email policy could not be evaluated; nothing was sent"
    return True, ""


def _skill_family(skill_name: str) -> str:
    return (skill_name or "").split(".", 1)[0]


_EVIDENCE_REQUIRED_RE = re.compile(
    r"https?://"
    r"|\b(?:fetch|download|search\s+the\s+web|look\s+.{0,30}\s+up\s+on\s+the\s+web"
    r"|read\s+(?:my|the)\s+(?:unread\s+)?(?:mail|inbox|email)|check\s+(?:my|the)\s+(?:mail|inbox))\b",
    re.IGNORECASE,
)


def requires_runtime_evidence(text: str) -> bool:
    """True when the instruction explicitly requires an observed external read.

    Used to refuse a model answer that asserts external content without any
    capability receipt. It is intentionally narrow: conversational, state, and
    planning questions are not forced through a tool.
    """
    return bool(_EVIDENCE_REQUIRED_RE.search(text or ""))


@dataclass
class PrincipalToolSession:
    """One principal message's bounded tool catalog and observation ledger."""

    store: Any
    inbound: Any
    registry: Any
    identity_id: str
    provenance: Any = None
    definitions: list[dict[str, Any]] = field(default_factory=list)
    mapping: dict[str, str] = field(default_factory=dict)
    allowed_skills: dict[str, str] = field(default_factory=dict)
    receipts: list[dict[str, Any]] = field(default_factory=list)

    # ── construction ──────────────────────────────────────────────────

    @classmethod
    def build(
        cls,
        registry: Any,
        identity_id: str,
        inbound: Any,
        store: Any,
        provenance: Any = None,
        *,
        query: str = "",
    ) -> Optional["PrincipalToolSession"]:
        """Return a session, or ``None`` when the registry cannot list tools."""
        if registry is None or not hasattr(registry, "tool_catalog"):
            return None
        try:
            all_defs, all_map = registry.tool_catalog(identity_id)
        except Exception:
            return None
        if not all_map:
            return None

        allowed: dict[str, str] = {}
        skill_objs: dict[str, Any] = {}
        for safe_name, skill_name in all_map.items():
            if _skill_family(skill_name) not in PRINCIPAL_CAPABILITY_FAMILIES:
                continue
            skill = None
            getter = getattr(registry, "get_skill", None)
            if callable(getter):
                try:
                    skill = getter(identity_id, skill_name)
                except Exception:
                    skill = None
            effect = str(getattr(skill, "effect", "read") or "read")
            if effect in READ_EFFECTS or skill_name in PRINCIPAL_WRITE_SKILLS:
                allowed[skill_name] = safe_name
                if skill is not None:
                    skill_objs[skill_name] = skill
        if not allowed:
            return None

        # Native schemas for the most relevant tools, plus one meta-tool whose
        # enum is the complete authorized safe set.  The meta-tool keeps
        # discovery and authority aligned even when relevance ranking would
        # otherwise hide the exact skill the model needs.
        ranked: list[str] = []
        try:
            ranked_defs, ranked_map = registry.tool_catalog(
                identity_id, query=query, limit=NATIVE_TOOL_LIMIT)
            for safe_name in ranked_map:
                skill_name = ranked_map[safe_name]
                if skill_name in allowed:
                    ranked.append(safe_name)
        except Exception:
            ranked_defs = []

        definitions: list[dict[str, Any]] = []
        mapping: dict[str, str] = {}
        seen: set[str] = set()
        for definition in ranked_defs or []:
            safe_name = str((definition.get("function") or {}).get("name", ""))
            skill_name = all_map.get(safe_name, "")
            if skill_name not in allowed or safe_name in seen:
                continue
            definitions.append(definition)
            mapping[safe_name] = skill_name
            seen.add(safe_name)
        if not definitions:
            for skill_name, safe_name in allowed.items():
                skill = skill_objs.get(skill_name)
                if skill is None:
                    continue
                definitions.append(skill.tool_definition(name=safe_name))
                mapping[safe_name] = skill_name
                seen.add(safe_name)
                if len(definitions) >= NATIVE_TOOL_LIMIT:
                    break

        definitions.append({
            "type": "function",
            "function": {
                "name": META_SKILL,
                "description": (
                    "Execute exactly one authorized IdentityOS capability skill. "
                    "Use a dotted skill name from the enum and pass only that "
                    "skill's documented arguments. The runtime revalidates "
                    "authorization, arguments, and policy; read-only skills run, "
                    "irreversible skills are held for principal approval."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "skill": {"type": "string", "enum": sorted(allowed)},
                        "arguments": {"type": "object", "additionalProperties": True},
                    },
                    "required": ["skill"],
                    "additionalProperties": False,
                },
            },
        })

        generation = dict(getattr(inbound, "generation", None) or {})
        receipts = [
            dict(item) for item in (generation.get("capability_receipts") or [])
            if isinstance(item, dict)
        ]
        return cls(
            store=store,
            inbound=inbound,
            registry=registry,
            identity_id=identity_id,
            provenance=provenance,
            definitions=definitions,
            mapping=mapping,
            allowed_skills=allowed,
            receipts=receipts,
        )

    # ── observation ledger ────────────────────────────────────────────

    @property
    def has_tools(self) -> bool:
        return bool(self.definitions)

    def _persist(self) -> None:
        generation = dict(getattr(self.inbound, "generation", None) or {})
        generation["capability_receipts"] = list(self.receipts)
        generation["tool_calls"] = len(self.receipts)
        self.inbound.generation = generation
        try:
            self.store.update_message(self.inbound)
        except Exception:
            pass

    def _record(self, receipt: dict[str, Any]) -> None:
        self.receipts.append(receipt)
        self._persist()

    def _receipt_for(self, call_key: str) -> Optional[dict[str, Any]]:
        for receipt in self.receipts:
            if receipt.get("call_key") == call_key:
                return receipt
        return None

    @property
    def successful_skills(self) -> set[str]:
        return {
            str(item.get("skill", ""))
            for item in self.receipts
            if item.get("status") == "ok"
        }

    # ── execution gateway ─────────────────────────────────────────────

    def execute(self, name: str, args: Any) -> str:
        """Execute one model-proposed call and return bounded observed output."""
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except Exception:
                args = {}
        if not isinstance(args, dict):
            args = {}

        skill_name = ""
        params: dict[str, Any] = {}
        if name in (META_SKILL, "identity.execute", "identity__execute"):
            skill_name = str(args.get("skill", "") or "").strip()
            raw_params = args.get("arguments")
            params = dict(raw_params) if isinstance(raw_params, dict) else {}
        else:
            safe_name = str(name or "").replace(".", "__")
            skill_name = self.mapping.get(name) or self.mapping.get(safe_name) or ""
            params = dict(args)

        if skill_name not in self.allowed_skills:
            return json.dumps({
                "status": "denied",
                "error": f"skill '{skill_name or name}' is not in this message's authorized catalog",
                "executed": False,
            })

        call_key = _sha256(
            f"{getattr(self.inbound, 'id', '')}:{skill_name}:{_canonical(params)}"
        )[:24]
        prior = self._receipt_for(call_key)
        if prior is not None:
            return json.dumps({
                "status": prior.get("status"),
                "reused": True,
                "note": "This exact call was already executed for this message; its observed result is reused.",
                "receipt": self._compact(prior),
                "output": prior.get("output_excerpt", ""),
            })

        preflight = self._preflight(skill_name, params)
        if preflight is not None:
            self._record(preflight)
            return json.dumps({
                "status": preflight.get("status"),
                "executed": False,
                "error": preflight.get("error", ""),
                "receipt": self._compact(preflight),
            })

        result = self.registry.call(
            self.identity_id, skill_name, **params,
        )
        success = bool(getattr(result, "success", False))
        data = getattr(result, "data", None)
        error = getattr(result, "error", None)
        serialized = _bound(json.dumps(data, default=str) if data is not None else "")
        receipt = {
            "call_key": call_key,
            "skill": skill_name,
            "effect": "read" if skill_name not in PRINCIPAL_WRITE_SKILLS else "write",
            "status": "ok" if success else "failed",
            "args_sha256": _sha256(_canonical(params)),
            "output_sha256": _sha256(serialized),
            "output_chars": len(serialized),
            "output_excerpt": serialized,
            "at": _now(),
        }
        if error:
            receipt["error"] = _bound(str(error), 600)
        if isinstance(data, dict):
            for key in ("url", "status", "content_type", "sha256", "title", "count"):
                if key in data and key not in ("status",):
                    receipt[key] = data.get(key)
            if skill_name.startswith("web.") and data.get("status") is not None:
                receipt["http_status"] = data.get("status")
        self._record(receipt)
        self._provenance(receipt)
        payload: dict[str, Any] = {
            "status": receipt["status"],
            "executed": True,
            "receipt": self._compact(receipt),
            "output": serialized,
        }
        # A fetch returns text that often needs a deterministic transformation
        # in the same turn (keywords, statistics, pattern extraction). Point
        # at the authorized transform tools so the model calls the runtime
        # instead of computing the derived answer from its own reading.
        text_tools = sorted(
            name for name in self.allowed_skills
            if _skill_family(name) == "text"
        )
        if text_tools and _skill_family(skill_name) == "web":
            payload["next_step"] = (
                "If the instruction asks to transform this text (keywords, "
                "word/line statistics, pattern extraction), call the matching "
                f"text tool next ({', '.join(text_tools)}) with this exact text; "
                "do not compute the derived result yourself."
            )
        return json.dumps(payload)

    def _preflight(self, skill_name: str, params: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Refuse an unsafe call before any capability side effect."""
        skill = None
        getter = getattr(self.registry, "get_skill", None)
        if callable(getter):
            try:
                skill = getter(self.identity_id, skill_name)
            except Exception:
                skill = None
        effect = str(getattr(skill, "effect", "read") or "read")
        if effect not in READ_EFFECTS and skill_name not in PRINCIPAL_WRITE_SKILLS:
            return self._refusal(
                skill_name, params, "permission_required",
                f"{skill_name} has effect '{effect}' and requires explicit principal approval",
            )

        family = _skill_family(skill_name)
        if family == "web" and skill_name in ("web.fetch", "web.extract"):
            from .principal_fetch import host_allowed

            url = str(params.get("url", "") or "")
            host = ""
            try:
                from urllib.parse import urlparse

                host = (urlparse(url).hostname or "").lower()
            except Exception:
                host = ""
            if not url.lower().startswith(("http://", "https://")) or not host_allowed(host):
                return self._refusal(
                    skill_name, params, "permission_required",
                    f"{url or '(missing url)'} is outside the principal fetch allowlist",
                )

        if skill_name == "email.send":
            recipient = str(params.get("to", "") or "").strip()
            allowed, reason = authorize_principal_email(
                self.store,
                recipient=recipient,
                subject=str(params.get("subject", "") or ""),
                body=str(params.get("body", "") or ""),
            )
            if not allowed:
                return self._refusal(
                    skill_name, params, "permission_required", reason,
                )
        return None

    def _refusal(self, skill_name: str, params: dict[str, Any], status: str, reason: str) -> dict[str, Any]:
        return {
            "call_key": _sha256(
                f"{getattr(self.inbound, 'id', '')}:{skill_name}:{_canonical(params)}"
            )[:24],
            "skill": skill_name,
            "effect": "write",
            "status": status,
            "args_sha256": _sha256(_canonical(params)),
            "output_sha256": "",
            "output_chars": 0,
            "output_excerpt": "",
            "error": reason,
            "at": _now(),
        }

    def _provenance(self, receipt: dict[str, Any]) -> None:
        if self.provenance is None:
            return
        try:
            from .models import ProvenancePhase

            self.provenance(
                ProvenancePhase.OBSERVE,
                f"principal tool {receipt.get('skill')} {receipt.get('status')}",
                action=f"capability.{receipt.get('skill')}",
                result=(
                    f"status={receipt.get('status')} "
                    f"args_sha256={str(receipt.get('args_sha256', ''))[:16]} "
                    f"output_sha256={str(receipt.get('output_sha256', ''))[:16]}"
                ),
                refs={
                    "message_id": getattr(self.inbound, "id", ""),
                    "call_key": receipt.get("call_key", ""),
                },
            )
        except Exception:
            pass

    @staticmethod
    def _compact(receipt: dict[str, Any]) -> dict[str, Any]:
        return {
            key: receipt.get(key)
            for key in (
                "call_key", "skill", "effect", "status", "args_sha256",
                "output_sha256", "output_chars", "http_status", "url",
                "title", "sha256", "error", "at",
            )
            if receipt.get(key) not in (None, "")
        }

    # ── reply shaping ─────────────────────────────────────────────────

    def evidence_block(self) -> str:
        """Runtime-observed execution evidence for the model's next answer."""
        if not self.receipts:
            return ""
        lines = [
            "## Runtime tool execution ledger (observed, not generated)",
            "Only the calls below actually ran. Do not claim any other action.",
        ]
        for index, item in enumerate(self.receipts, 1):
            detail = f"{index}. {item.get('skill')} [{item.get('status')}]"
            if item.get("url"):
                detail += f" url={item.get('url')}"
            if item.get("http_status") is not None:
                detail += f" http={item.get('http_status')}"
            if item.get("error"):
                detail += f" error={item.get('error')}"
            if item.get("output_sha256"):
                detail += f" output_sha256={str(item.get('output_sha256'))[:16]}"
            lines.append(detail)
        return "\n".join(lines)

    def receipt_footer(self) -> str:
        """Deterministic footer appended to the principal-visible reply."""
        if not self.receipts:
            return ""
        lines = ["Runtime execution receipts (observed, not model-generated)"]
        for index, item in enumerate(self.receipts, 1):
            detail = f"{index}. {item.get('skill')} [{item.get('status')}]"
            if item.get("url"):
                detail += f" url={item.get('url')}"
            if item.get("http_status") is not None:
                detail += f" http={item.get('http_status')}"
            if item.get("output_sha256"):
                detail += f" output_sha256={item.get('output_sha256')}"
            if item.get("error"):
                detail += f" note={item.get('error')}"
            lines.append(detail)
        lines.append("source: runtime capability execution; not model-generated")
        return "\n".join(lines)

    def scrub_unbacked_claims(self, text: str) -> str:
        """Replace a claimed external action that has no successful receipt."""
        if not text:
            return text
        match = _EXTERNAL_CLAIM_RE.search(text)
        if not match:
            return text
        verb = match.group(1).lower()
        expected: tuple[str, ...] = ()
        for pattern, skills in _CLAIM_SKILL_HINTS:
            if re.fullmatch(pattern, verb):
                expected = skills
                break
        if not expected:
            return text
        successful = self.successful_skills
        if any(
            skill in successful
            or any(done.startswith(_skill_family(skill) + ".") for done in successful)
            for skill in expected
        ):
            return text
        return (
            "I did not complete that action. The runtime recorded no successful "
            "capability execution for this message, so I will not claim it "
            "happened. Nothing was sent, fetched, posted, or changed by me."
        )


def _now() -> str:
    from .models import utcnow

    return utcnow().isoformat()
