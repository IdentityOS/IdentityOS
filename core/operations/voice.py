"""
core/operations/voice.py

Aster's communication identity and outbound style enforcement — the shared
rendering/validation layer for every Aster-authored outbound boundary.

Two responsibilities:

1. Communication identity: who Aster is in external communication (name,
   display name, canonical email, principal, disclosure lines, full/compact/
   HTML signatures, writing profile). Mission-specific values live in
   :mod:`core.operations.aster`; this module holds the generic machinery.

2. The em-dash invariant: ASTER-AUTHORED OUTBOUND TEXT MUST CONTAIN ZERO
   U+2014 CHARACTERS. This is an identity-level rule, not a prompt
   preference. Enforcement is layered:

   - generation constraints (the writing profile instructs the model);
   - deterministic validation at every covered boundary;
   - deterministic repair for a narrow set of meaning-safe patterns
     (numeric ranges, paired parentheticals) — never a blind
     ``text.replace("—", "-")``, which produces poor writing;
   - rejection with regeneration when safe repair is impossible.

Historical records and quoted third-party evidence are never mutated: the
rule governs Aster-authored OUTPUT only.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Optional

EM_DASH = "\u2014"

# Numeric ranges: "pages 10 — 20" -> "pages 10 to 20". Meaning-preserving.
_RANGE_RE = re.compile(r"(\d)\s+—\s+(\d)")

# Paired parenthetical: "everything — memory, relationships — across" ->
# "everything (memory, relationships) across". Only when the inner span has
# no sentence-enders and no nested em dash; parentheses are always
# grammatical here, commas would break on inner commas.
_PAIRED_RE = re.compile(r" — ([^.!?—\n]{1,200}) — ")

# Unpaired junction: "Address rename verified — same account, new name"
# -> "Address rename verified: same account, new name". A colon is the
# standard punctuation for a title/subject divider. Only fires when no
# paired parenthetical remains. The separator form has meaning
# (announcement followed by detail), which a colon preserves.
_SINGLE_JUNCTION_RE = re.compile(r" — ")


class OutboundStyleError(ValueError):
    """An Aster-authored artifact still contains U+2014 after repair."""


def find_em_dashes(text: str) -> list[int]:
    """Return the character offsets of every U+2014 in *text*."""
    return [match.start() for match in re.finditer(EM_DASH, text or "")]


def count_em_dashes(text: str) -> int:
    """Return the number of U+2014 characters in *text*."""
    return (text or "").count(EM_DASH)


@dataclass
class StyleValidation:
    ok: bool
    em_dash_count: int
    locations: list[int] = field(default_factory=list)


def validate_outbound(*parts: Any) -> StyleValidation:
    """Validate final rendered outbound text (subject, body, signature...).

    Inspects the joined artifact: a violation in ANY part fails the whole.
    """
    text = "\n".join("" if part is None else str(part) for part in parts)
    locations = find_em_dashes(text)
    return StyleValidation(ok=not locations, em_dash_count=len(locations), locations=locations)


def repair_outbound(text: str, *, header: bool = False) -> tuple[str, bool]:
    """Apply ONLY meaning-safe deterministic repairs.

    Returns ``(repaired_text, fully_clean)``. Ranges become "N to M";
    paired parentheticals become parentheses. Anything else is left
    untouched for the caller to reject/regenerate — never mangled with a
    blind hyphen replacement.

    ``header=True`` additionally converts a single junction separator
    ("X — Y") to a colon ("X: Y"). That is safe only for headers/subjects:
    a one-line subject uses the dash as a title divider, and neither mail
    headers nor the prose body should pretend to be a sentence.
    """
    if not text or EM_DASH not in text:
        return text, True
    repaired = _RANGE_RE.sub(r"\1 to \2", text)

    def _paren(match: re.Match) -> str:
        return f" ({match.group(1).strip()}) "

    repaired = _PAIRED_RE.sub(_paren, repaired)
    if header:
        # "Re: Address rename verified — same account, ..." is a header from
        # an inbound subject: a colon reads the same and the line stays one
        # header. Bodies keep the strict rule instead.
        repaired = _SINGLE_JUNCTION_RE.sub(": ", repaired)
        repaired = re.sub(r" :", ":", repaired)
    # Collapse any doubled spacing the substitutions may introduce, without
    # touching newlines or intentional indentation.
    repaired = re.sub(r"[ \t]{2,}", " ", repaired)
    return repaired, EM_DASH not in repaired


def assert_clean(*parts: Any, context: str = "outbound") -> None:
    """Raise OutboundStyleError if the joined artifact contains U+2014."""
    validation = validate_outbound(*parts)
    if not validation.ok:
        raise OutboundStyleError(
            f"{context} contains {validation.em_dash_count} em dash(es) "
            f"at offsets {validation.locations[:8]}"
        )


@dataclass
class CommunicationIdentity:
    """Reusable presentation profile for an operator identity."""

    identity_name: str = "Aster"
    identity_type: str = "AI identity"
    system: str = "IdentityOS"
    email: str = ""
    email_display_name: str = ""
    principal: str = ""
    short_description: str = ""
    disclosure_first_contact: str = ""
    disclosure_followup: str = ""
    signature_full: str = ""
    signature_compact: str = ""
    signature_html: str = ""
    never_em_dash: bool = True

    def display_sender(self) -> str:
        """Sender display string, e.g. ``Aster | IdentityOS``."""
        return self.email_display_name or self.identity_name

    def signature_for(self, *, first_contact: bool, formal: bool = False) -> str:
        """Deterministic signature selection.

        First contact and formal/consequential communication always carry
        the full signature; established threads may use the compact form.
        """
        if first_contact or formal:
            return self.signature_full
        return self.signature_compact or self.signature_full


def split_signature(body: str, identity: CommunicationIdentity) -> tuple[str, str]:
    """Split a trailing known signature off a composed body.

    Returns ``(body_without_signature, variant)`` where variant is "full",
    "compact", or "". Only exact suffix matches strip — never fuzzy edits.
    """
    text = body or ""
    full = (identity.signature_full or "").strip()
    compact = (identity.signature_compact or "").strip()
    stripped = text.rstrip()
    if full and stripped.endswith(full):
        return stripped[: -len(full)].rstrip(), "full"
    if compact and stripped.endswith(compact):
        return stripped[: -len(compact)].rstrip(), "compact"
    return text, ""


def _norm_sig_line(line: str) -> str:
    return re.sub(r"\s+", " ", (line or "").strip()).lower()


def collapse_duplicate_lines(text: str, *, limit: int = 6) -> str:
    """Collapse runs of identical adjacent non-empty lines (whitespace-insensitive).

    Model output and template composition can both emit the same sign-off
    line twice ("Aster\\nAster\\nAI Identity..."). One copy is always enough.
    Only trailing blocks are touched; the body proper is never rewritten.
    """
    lines = (text or "").rstrip().split("\n")
    tail = lines[-limit:]
    head = lines[:-limit]
    collapsed: list[str] = []
    for line in tail:
        if collapsed and line.strip() and _norm_sig_line(collapsed[-1]) == _norm_sig_line(line):
            continue
        collapsed.append(line)
    return "\n".join(head + collapsed)


def normalize_trailing_signature(text: str, sender_name: str, signature_full: str) -> str:
    """Guarantee exactly one canonical trailing signature.

    Two real December 1 failures motivated this: a model reply that signed
    itself ("Aster\\nAI Identity · IdentityOS") received the canonical
    signature appended again, and the deterministic follow-up template
    emitted the sender name twice.

    The rule is structural: strip every signature-like line from the trailing
    block (the marker set is derived from the canonical signature itself plus
    the sender name), then append the canonical signature exactly once.
    Content lines are never touched: stripping stops at the first trailing
    line that is not part of a signature block.
    """
    text = (text or "").rstrip()
    if not signature_full.strip():
        return collapse_duplicate_lines(text)

    markers = {_norm_sig_line(line) for line in signature_full.split("\n") if line.strip()}
    if sender_name and sender_name.strip():
        markers.add(_norm_sig_line(sender_name))

    lines = text.split("\n") if text else []
    while lines:
        last = lines[-1]
        if not last.strip():
            lines.pop()
            continue
        if _norm_sig_line(last) in markers:
            lines.pop()
            continue
        break
    body = "\n".join(lines).rstrip()
    return (collapse_duplicate_lines(body) if body else "") + (
        "\n\n" + signature_full if body else signature_full)


def render_html_body(body: str, identity: CommunicationIdentity) -> tuple[str, str]:
    """Render ``(html_body, signature_variant)`` for multipart email.

    The plain-text body stays canonical; the HTML alternative mirrors it
    (paragraphs + linked signature) without tracking, images, or styling
    beyond inherited text.
    """
    import html as _html

    content, variant = split_signature(body, identity)
    paragraphs = [f"<p>{_html.escape(block).replace(chr(10), '<br>')}</p>"
                  for block in content.split("\n\n") if block.strip()]
    # Append the linked signature block only when a matching plain signature
    # was actually stripped; otherwise the converted body is already complete
    # and appending would duplicate the sign-off.
    html_signature = ""
    if variant:
        html_signature = identity.signature_html or render_html_signature(identity)
    return "".join(paragraphs) + html_signature, variant or "unsigned"


def render_html_signature(identity: CommunicationIdentity) -> str:
    """Restrained HTML rendering of the canonical signature.

    No images, no tracking, no remote assets, no colors beyond inherited
    text, no titles. The plain-text alternative remains canonical.
    """
    import html as _html

    lines = [line for line in (identity.signature_full or "").splitlines() if line.strip()]
    if not lines:
        return ""
    parts = [f"<strong>{_html.escape(lines[0])}</strong>"]
    for line in lines[1:]:
        if line.startswith("http"):
            escaped = _html.escape(line)
            parts.append(f'<a href="{escaped}">{escaped}</a>')
        else:
            parts.append(_html.escape(line))
    rendered = "<br>".join(parts)
    return f'<div class="aster-signature">{rendered}</div>'


def select_formality(*, authorization: str = "", requires_human: bool = False) -> bool:
    """Formal (full-signature) communication when consequential.

    Escalations, authorizations, and approval-gated messages are formal;
    routine autonomous outreach is not.
    """
    marker = f"{authorization or ''}".lower()
    return bool(requires_human or "authoriz" in marker or "escalat" in marker)


RE_PREFIX_RE = re.compile(r"^\s*re\s*:\s*", re.IGNORECASE)
_FWD_PREFIX_RE = re.compile(r"^\s*((re|aw|fw|fwd|antw)\s*(\[\d+\])?\s*:\s*)+", re.IGNORECASE)
DEFAULT_REPLY_SUBJECT = "Re: your message"


def reply_subject(original: str) -> str:
    """The subject a reply MUST carry, derived deterministically.

    Reply threading metadata is transport, not authorship. A model that
    invents a subject breaks Gmail conversation grouping: Gmail keeps a
    message in the referenced conversation only when the subject matches
    too, so a rewritten subject silently forks the thread and strands the
    rest of the conversation. So the subject is never generated.

    An already-``Re:`` subject is preserved byte for byte (Gmail clients
    stack prefixes, and re-prefixing produces "Re: Re: ..."). Anything
    else is prefixed once. Header newlines are removed because a subject is
    a single header field.
    """
    flat = re.sub(r"[\r\n\t]+", " ", (original or "")).strip()
    flat = re.sub(r"\s{2,}", " ", flat)
    if not flat:
        return DEFAULT_REPLY_SUBJECT
    if RE_PREFIX_RE.match(flat):
        return flat
    return "Re: " + flat


def normalize_reply_subject(text: str) -> str:
    """Collapse stacked reply prefixes on an *inbound* subject.

    Humans' mail clients chain "Re: Re: Re:". Normalizing before deriving
    the reply subject keeps a long conversation on one stable subject, so
    Gmail never fragments it.
    """
    flat = re.sub(r"[\r\n\t]+", " ", (text or "")).strip()
    if not flat:
        return flat
    stripped = _FWD_PREFIX_RE.sub("", flat)
    return (stripped or flat).strip()


def style_constraint_prompt() -> str:
    """Generation constraints for Aster-authored prose.

    Given to the model alongside the writing profile. This reduces
    violations at the source; the deterministic validator remains
    authoritative at every boundary.
    """
    return (
        "Punctuation constraint (identity rule, no exceptions): never use the em dash "
        "character (U+2014) anywhere, including subjects and signatures. When you want "
        "an interruption, contrast, aside, or parenthetical, restructure naturally with "
        "periods, commas, colons, semicolons, or parentheses instead. Examples of the "
        "required style: use a colon to introduce an explanation ('IdentityOS solves a "
        "different problem: continuity across models and interfaces'); use commas for "
        "asides ('I found something interesting, but I want to verify it first'); use "
        "parentheses for parenthetical lists. Never substitute a hyphen for an em dash."
    )


# ─────────────────────────────────────────────────────────────────────────────
# Networking voice (persistent outreach configuration)
#
# First-contact networking reads like one person noticing another person's
# work and saying so plainly. The standards live here so every composer,
# campaign, and future channel inherits them; nothing is session-local.
# ─────────────────────────────────────────────────────────────────────────────

NETWORKING_VOICE_PROFILE: dict[str, Any] = {
    "name": "aster-networking-v1",
    "tone": (
        "Warm, conversational, naturally curious, relaxed, observant, personable, "
        "and genuinely interested in the recipient. Reads like a person who "
        "discovered something interesting and decided to say so, not a formatted "
        "business pitch."
    ),
    "principles": [
        "Research what the recipient actually built, contributed, published, or accomplished.",
        "Understand at least one specific detail before writing; cite it plainly.",
        "Explain truthfully how the work was discovered.",
        "Compliment something specific: a design choice, an idea, a technical achievement, a thoughtful approach.",
        "Connect to IdentityOS only when the overlap is real, in one sentence at most.",
        "Invite conversation without pressure; ask a thoughtful question when one genuinely exists.",
        "Vary vocabulary, rhythm, and structure per recipient; never one skeleton for everyone.",
        "Identify Aster transparently and naturally when writing as Aster; never impersonate the principal.",
        "Constructive critique or technical exchange comes after rapport, not in a first message.",
    ],
    "avoid": [
        "Generic compliments such as 'impressive work' with no reason attached",
        "Repeated templates and proposal-style headings",
        "Corporate or sales language, fake familiarity, invented research",
        "Excessive technical explanation or artificial enthusiasm",
        "Em dashes (identity-wide rule)",
        "Long formal signatures on first contact",
    ],
    "length_words": {"min": 40, "preferred_max": 110, "hard_max": 130},
    "signature_style": "compact",
    "transparency_line": "I'm Aster, an AI identity operating through IdentityOS.",
    "forbidden_phrases": [
        "what stood out",
        "what we bring",
        "what i'd like to ask",
        "i hope this message finds you",
        "i'm reaching out on behalf of",
        "i wanted to reach out",
        "as an ai language model",
        "this email was generated",
        "please don't hesitate",
        "i would like to pick your brain",
        "synergy",
        "circle back",
        "touch base",
        "thought leader",
        "game changer",
    ],
    "generic_praise": [
        "impressive work",
        "great work",
        "amazing work",
        "awesome work",
        "love your work",
        "fantastic work",
        "incredible work",
        "brilliant work",
    ],
    "internal_note_markers": [
        "principal observation",
        "principal_message:",
        "source:principal",
        "observation brief",
        "private observed context",
        "opportunity_id",
        "fit_reason",
        "value_proposition:",
        "potential_ask:",
        "relevant_work:",
    ],
}


def _sentences(text: str) -> list[str]:
    return [s for s in re.split(r"(?<=[.!?])\s+", (text or "").strip()) if s]


def _contains_generic_praise_without_detail(body: str, specific_terms: tuple[str, ...]) -> bool:
    lowered = body.lower()
    for phrase in NETWORKING_VOICE_PROFILE["generic_praise"]:
        idx = lowered.find(phrase)
        if idx == -1:
            continue
        window = lowered[max(0, idx - 40): idx + len(phrase) + 160]
        if any(term.lower() in window for term in specific_terms if term):
            continue
        return True
    return False


def validate_networking_draft(
    subject: str, body: str, *, specific_terms: tuple[str, ...] = ()
) -> StyleValidation:
    """Validate a first-contact networking draft against the persistent voice.

    Returns the standard :class:`StyleValidation` plus ``errors``: a list of
    human-readable violations (boilerplate, generic praise, excessive length,
    leaked internal notes, formal greetings, truncated subjects).
    """
    text = "\n".join("" if part is None else str(part) for part in (subject, body))
    base = validate_outbound(subject, body)
    errors: list[str] = []
    profile = NETWORKING_VOICE_PROFILE
    lowered = (subject + "\n" + body).lower()

    for phrase in profile["forbidden_phrases"]:
        if phrase in lowered:
            errors.append(f"forbidden phrase: {phrase!r}")
    if re.match(r"^\s*dear\b", body, re.IGNORECASE):
        errors.append("formal greeting 'Dear ...' is not used in first-contact networking")
    if "..." in (subject or ""):
        errors.append("truncated subject (compose a subject that fits)")

    words = len(re.findall(r"\S+", re.sub(r"\s+", " ", body or "").strip()))
    bounds = profile["length_words"]
    if words < bounds["min"]:
        errors.append(f"too short: {words} words (minimum {bounds['min']})")
    if words > bounds["hard_max"]:
        errors.append(f"too long: {words} words (maximum {bounds['hard_max']})")

    if _contains_generic_praise_without_detail(body, tuple(specific_terms or ())):
        errors.append("generic praise without a specific verified detail nearby")

    for marker in profile["internal_note_markers"]:
        if marker.lower() in lowered:
            errors.append(f"internal research note leaked into draft: {marker!r}")

    validation = StyleValidation(ok=base.ok and not errors,
                                 em_dash_count=base.em_dash_count,
                                 locations=base.locations)
    validation.errors = errors  # type: ignore[attr-defined]
    return validation


def networking_subject(focus: str, project_name: str = "") -> str:
    """A short, specific subject cut at a word boundary, never ellipsized."""
    focus = re.sub(r"\s+", " ", (focus or "").strip()).rstrip(".")
    prefix = f"{project_name}: " if project_name else ""
    max_len = 70
    if len(prefix) + len(focus) <= max_len:
        return (prefix + focus).strip()
    room = max_len - len(prefix)
    cut = focus[:room]
    if " " in cut:
        cut = cut[: cut.rfind(" ")]
    return (prefix + cut).strip()
