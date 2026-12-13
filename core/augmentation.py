"""Cheap, general augmentation routing (direct / grounded / agentic).

The runtime should not pay for memory retrieval and a tool catalog on every
turn, and it should not answer a side-effecting request from model memory
alone. This module classifies a request with deterministic lexical and runtime
signals only. It never calls a model, never calls a tool, and never inspects
benchmark identifiers.

Levels
------
``direct``
    Answer from model knowledge plus the mandatory runtime directives and
    canonical identity facts/goals. No retrieval, no tool catalog.
``grounded``
    Add retrieved memory, user profile, facts and available evidence. No tools.
``agentic``
    Add tools and allow multi-step execution.

Routing is conservative: ambiguity escalates (never de-escalates), an explicit
instruction to use a tool wins, and a side-effecting request without tools is
grounded rather than silently "answered" as if it had happened.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Optional

LEVELS = ("direct", "grounded", "agentic")

# Side effects the model must not simulate. These are general English verbs,
# not task names; the artifact-noun check below keeps ordinary prose ("write a
# poem") from being misread as a filesystem request.
_SIDE_EFFECT_VERBS = frozenset(
    {
        "append", "check", "commit", "copy", "create", "delete", "deploy",
        "download", "edit", "execute", "fetch", "install", "list", "mkdir",
        "modify", "move", "open", "patch", "push", "read", "remove", "rename",
        "run", "save", "search", "send", "upload", "verify", "write",
    }
)
_ARTIFACT_NOUNS = frozenset(
    {
        "api", "archive", "attachment", "branch", "browser", "calendar",
        "code", "command", "commit", "database", "dataset", "directory",
        "document", "documents", "email", "file", "files", "filesystem",
        "folder", "http", "https", "image", "message", "page", "path", "pdf",
        "photo", "repo", "repository", "script", "shell", "spreadsheet", "sql",
        "table", "terminal", "url", "web", "website", "workspace",
    }
)
_EXACTNESS_CUES = frozenset(
    {
        "calculate", "compute", "convert", "count", "divide", "multiply",
        "percentage", "percent", "sum", "total", "times",
    }
)
_PERSONAL_CUES = frozenset(
    {
        "earlier", "mine", "my", "our", "ours", "previous", "previously",
        "recall", "remember", "remembered", "remind", "us", "we",
    }
)
_HISTORY_PHRASES = (
    "last time", "we discussed", "as i said", "i told you",
    "do you remember", "did i", "about me", "about us", "you know me",
)
_EVIDENCE_CUES = frozenset(
    {
        "current", "currently", "latest", "live", "now", "today", "up-to-date",
        "version", "weather", "news", "price", "stock", "score",
    }
)
_CONTRACT_RE = re.compile(
    r"\b(?:use|invoke|call|run)\s+(?:the\s+)?(?:tool|capability|command|script)\b"
    r"|\b(?:tool|capability)\s+call\b",
    re.I,
)
_WORD_RE = re.compile(r"[a-z0-9_]+")
_FILE_EXT_RE = re.compile(
    r"\b[\w-]+\.(?:txt|csv|tsv|json|jsonl|md|py|js|ts|html|css|yaml|yml|toml|"
    r"ini|log|sh|sql|xml|pdf|png|jpg|jpeg|gif|zip|tar|gz)\b",
    re.I,
)
_STOPWORDS = frozenset(
    {
        "about", "after", "again", "also", "and", "any", "are", "because",
        "been", "before", "being", "but", "can", "could", "does", "each",
        "for", "from", "get", "had", "has", "have", "here", "how", "into",
        "its", "just", "like", "make", "many", "more", "most", "must", "not",
        "now", "off", "one", "only", "other", "our", "out", "over", "same",
        "should", "some", "such", "than", "that", "the", "their", "then",
        "there", "these", "they", "this", "those", "through", "too", "under",
        "use", "used", "using", "very", "want", "was", "way", "were", "what",
        "when", "where", "which", "while", "who", "why", "will", "with",
        "would", "you", "your",
    }
)


@dataclass(frozen=True)
class AugmentationDecision:
    """One routing outcome with inspectable evidence."""

    level: str
    reasons: tuple[str, ...] = ()
    signals: dict = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.level not in LEVELS:
            raise ValueError(f"unknown augmentation level: {self.level}")

    @property
    def tools_allowed(self) -> bool:
        return self.level == "agentic"

    @property
    def retrieval_allowed(self) -> bool:
        return self.level in ("grounded", "agentic")


def _tokens(text: str) -> list[str]:
    return _WORD_RE.findall((text or "").lower())


def tool_terms(tool_definitions: Iterable[dict]) -> set[str]:
    """Vocabulary contributed by offered tool *names*.

    Descriptions are intentionally excluded: a word like "current" in a
    browser tool's prose must not make every current-events question look like a
    tool request. Names are the stable, structured signal.
    """
    terms: set[str] = set()
    for definition in tool_definitions or ():
        function = definition.get("function", definition) if isinstance(definition, dict) else {}
        name = str(function.get("name", ""))
        for token in _tokens(name.replace("__", " ")):
            if len(token) >= 3 and token not in _STOPWORDS:
                terms.add(token)
    return terms


def _matches(tokens: set[str], vocabulary: Iterable[str]) -> set[str]:
    return tokens & set(vocabulary)


def route(
    user_input: str,
    *,
    has_tools: bool = False,
    tool_definitions: Iterable[dict] = (),
    has_memory: bool = False,
    has_facts: bool = False,
    has_open_goals: bool = False,
    continuation: bool = False,
    tools_already_offered: bool = False,
) -> AugmentationDecision:
    """Choose an augmentation level from cheap, general signals.

    ``has_*`` flags describe runtime state. ``tools_already_offered`` is a
    protocol-continuity guard: once a session has tool messages, omitting tools
    can make a provider reject the follow-up turn.
    """
    text = (user_input or "").strip()
    lowered = text.lower()
    tokens = set(_tokens(text))
    tool_vocabulary = tool_terms(tool_definitions) if has_tools else set()
    signals = {
        "tokens": sorted(tokens & (tool_vocabulary | _ARTIFACT_NOUNS | _SIDE_EFFECT_VERBS
                                   | _PERSONAL_CUES | _EXACTNESS_CUES | _EVIDENCE_CUES))
                       if tokens else [],
        "has_tools": bool(has_tools),
        "has_memory": bool(has_memory),
        "has_facts": bool(has_facts),
        "has_open_goals": bool(has_open_goals),
        "continuation": bool(continuation),
    }
    reasons: list[str] = []

    if not text:
        return AugmentationDecision("direct", ("empty_input",), signals)

    # 1. An explicit contract is authoritative: the user asked for a tool.
    if _CONTRACT_RE.search(text):
        level = "agentic" if has_tools else "grounded"
        return AugmentationDecision(
            level, ("explicit_tool_contract",) + (() if has_tools else ("no_tools",)), signals
        )

    if tools_already_offered and has_tools:
        return AugmentationDecision("agentic", ("session_tool_continuity",), signals)

    side_effect_verbs = _matches(tokens, _SIDE_EFFECT_VERBS)
    artifacts = _matches(tokens, _ARTIFACT_NOUNS)
    if _FILE_EXT_RE.search(text):
        artifacts.add("file_extension")
    exactness = _matches(tokens, _EXACTNESS_CUES)
    evidence = _matches(tokens, _EVIDENCE_CUES)
    personal = _matches(tokens, _PERSONAL_CUES)
    # Verbs in a tool description ("write a file") must not turn ordinary prose
    # ("write a poem") into a filesystem request.
    tool_overlap = (tokens & tool_vocabulary) - _SIDE_EFFECT_VERBS
    history = any(phrase in lowered for phrase in _HISTORY_PHRASES)

    # 2. A side effect with a concrete artifact (or an offered tool that names
    #    the operation) requires real execution, not a prose claim.
    if side_effect_verbs and (artifacts or tool_overlap):
        if has_tools:
            reasons.append("side_effect_with_artifact"
                           if artifacts else "side_effect_with_tool")
            return AugmentationDecision("agentic", tuple(reasons), signals)
        reasons.append("side_effect_without_tools")
        return AugmentationDecision("grounded", tuple(reasons), signals)

    # 3. Exact computation routes to a computation tool when one is offered.
    arithmetic_tool = any(
        stem in token
        for token in tool_vocabulary
        for stem in ("calc", "math", "convert", "compute", "arithmetic", "evaluate")
    )
    if exactness and has_tools and (tool_overlap or arithmetic_tool):
        return AugmentationDecision(
            "agentic", ("exactness_with_matching_tool",), signals
        )

    # 4. Current/external evidence with a matching offered tool.
    if evidence and has_tools and tool_overlap:
        return AugmentationDecision(
            "agentic", ("external_evidence_with_matching_tool",), signals
        )

    # 5. Personalized, historical or evidence-dependent work is grounded.
    if personal or history:
        reasons.append("personal_reference")
    if continuation:
        reasons.append("session_continuation")
    if has_open_goals:
        reasons.append("open_commitments")
    if evidence:
        reasons.append("current_evidence")
    if reasons:
        return AugmentationDecision("grounded", tuple(reasons), signals)

    # 6. Conservative escalation when only personal state could resolve it.
    if has_memory or has_facts:
        subjects = tokens - _STOPWORDS
        if subjects & {"favorite", "prefer", "preference", "sister", "brother",
                       "wife", "husband", "birthday", "name", "address",
                       "schedule", "plan", "project", "reference"}:
            return AugmentationDecision(
                "grounded", ("possible_personal_state",), signals
            )

    return AugmentationDecision("direct", ("no_augmentation_signal",), signals)
