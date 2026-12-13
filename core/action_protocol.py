"""A compact, validated alternative to native tool calls for small models.

Native OpenAI-style tool calling imposes two burdens on a small model: emit a
structured ``tool_calls`` object and reproduce a JSON Schema.  Weaker models
frequently echo the function object, send the schema as arguments, or invent a
different argument set.

This module defines a deliberately small text protocol:

    ACTION: read_file {"path": "draft.csv"}
    ...
    DONE

The model only has to name one action per turn and provide a flat JSON object.
The runtime still treats that text as untrusted input: the name must resolve to
an offered tool, the arguments are validated against the same contract used by
the native gateway, and authorization/execution stay in the capability
registry.  If the payload is ambiguous or invalid, the caller receives an
explicit correction; nothing is guessed or substituted.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Iterable

from core.capabilities.contracts import (
    CapabilityContractError,
    normalize_parameters,
    validate_parameters,
)

_ACTION_LINE = re.compile(r"(?im)^\s*action\s*:\s*(.+?)\s*$")
_DONE_LINE = re.compile(r"(?im)^\s*(done|task complete)\s*[.!]?\s*$")
_SHORT_SAFE = re.compile(r"[^a-z0-9_]+")
# A strict subset of JavaScript object literal syntax that small models emit:
# {path: "draft.csv", content: "a,b"} — identifier keys, scalar string/number/
# boolean/null values, no nesting and no code. It is converted to JSON and then
# validated by the same contract; nothing is inferred beyond the literal.
_RELAXED_PAIR = re.compile(
    r"""\s*([A-Za-z_][A-Za-z0-9_]*)\s*:\s*("(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|-?\d+(?:\.\d+)?|true|false|null)\s*(?:,|$)"""
)


@dataclass(frozen=True)
class Action:
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ActionParse:
    action: Action | None
    error: str | None
    attempted: bool


def _base_short(name: str) -> str:
    tail = name.split("__", 1)[-1] if "__" in name else name.rsplit(".", 1)[-1]
    short = _SHORT_SAFE.sub("_", tail.lower()).strip("_")
    return short or "action"


def action_catalog(tool_defs: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Return stable short ids for the offered tools (first definition wins)."""
    catalog: list[dict[str, Any]] = []
    used: set[str] = set()
    for definition in tool_defs or []:
        function = definition.get("function", definition)
        full = function.get("name", "")
        if not full:
            continue
        short = _base_short(full)
        candidate = short
        suffix = 2
        while candidate in used:
            candidate = f"{short}_{suffix}"
            suffix += 1
        used.add(candidate)
        catalog.append({
            "short": candidate,
            "name": full,
            "description": (function.get("description") or "").strip(),
            "schema": function.get("parameters") or {"type": "object", "properties": {}},
        })
    return catalog


def _type_hint(schema: dict[str, Any]) -> str:
    kind = schema.get("type", "any")
    if kind == "array":
        return "array"
    if kind == "object":
        return "object"
    return kind


def _render_schema(schema: dict[str, Any]) -> str:
    properties = schema.get("properties") or {}
    required = set(schema.get("required") or [])
    parts = []
    for name, spec in properties.items():
        hint = _type_hint(spec if isinstance(spec, dict) else {})
        parts.append(f"{name}:{hint}" + ("" if name in required else "?"))
    return "{" + ", ".join(parts) + "}"


def render_action_protocol(tool_defs: Iterable[dict[str, Any]]) -> str:
    """Render a compact protocol using only offered, authorized tools.

    ``DONE`` is a control marker, not an answer. The wording makes that
    explicit because a small model asked for a specific value (for example
    ``UNKNOWN``) otherwise treats the protocol's completion word as the reply.
    """
    catalog = action_catalog(tool_defs)
    lines = [
        "Use at most one action per turn, and only when you need a tool. Reply with one line:",
        'ACTION: <name> <json-object>',
        "You will receive TOOL RESULT. Use DONE only after an action has run and the task is complete.",
        "DONE is not an answer. If the user asked for a value or format (a number, a name, UNKNOWN, one word),",
        "reply with that value; never reply DONE instead of the requested answer.",
        "Do not paste file contents into chat. Do not invent actions or arguments.",
        "Actions:",
    ]
    show_descriptions = len(catalog) <= 12
    for item in catalog:
        line = f'- {item["short"]} {_render_schema(item["schema"])}'
        if show_descriptions and item["description"]:
            summary = " ".join(item["description"].split())
            if len(summary) > 60:
                summary = summary[:57].rstrip() + "..."
            line += f" — {summary}"
        lines.append(line)
    return "\n".join(lines)


def _balanced_object(text: str) -> str | None:
    """Return the first balanced JSON object in text, ignoring braces in strings."""
    start = text.find("{")
    if start < 0:
        return None
    depth = 0
    in_string = False
    escape = False
    for index in range(start, len(text)):
        char = text[index]
        if in_string:
            if escape:
                escape = False
            elif char == "\\":
                escape = True
            elif char == '"':
                in_string = False
            continue
        if char == '"':
            in_string = True
        elif char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[start:index + 1]
    return None


def _resolve(name: str, catalog: list[dict[str, Any]]) -> dict[str, Any] | None:
    token = name.strip().strip("`'\"")
    lowered = token.lower()
    for item in catalog:
        if lowered == item["short"] or token == item["name"]:
            return item
    normalized = lowered.replace("__", ".").replace("/", ".")
    for item in catalog:
        if normalized == item["name"].lower().replace("__", "."):
            return item
    return None


def _relaxed_object(raw: str) -> dict[str, Any] | None:
    body = raw.strip()
    if not (body.startswith("{") and body.endswith("}")):
        return None
    inner = body[1:-1]
    pairs: dict[str, Any] = {}
    position = 0
    while position < len(inner):
        match = _RELAXED_PAIR.match(inner, position)
        if match is None:
            return None
        name, literal = match.group(1), match.group(2)
        if name in pairs:
            return None
        if literal.startswith("'"):
            literal = '"' + literal[1:-1].replace('"', '\\"') + '"'
        try:
            pairs[name] = json.loads(literal)
        except json.JSONDecodeError:
            return None
        position = match.end()
    return pairs or None


def _payload(raw: str) -> Any:
    raw = raw.strip()
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        body = _balanced_object(raw)
        if body is None:
            raise
        try:
            return json.loads(body)
        except json.JSONDecodeError:
            relaxed = _relaxed_object(body)
            if relaxed is None:
                raise
            return relaxed


def parse_action(text: str, tool_defs: Iterable[dict[str, Any]]) -> ActionParse:
    """Parse one action from model text; never guess missing arguments."""
    catalog = action_catalog(tool_defs)
    if not catalog:
        return ActionParse(None, "no tools are offered", False)

    match = _ACTION_LINE.search(text or "")
    if match is None:
        # Also accept a single JSON object with an "action" key.
        body = _balanced_object(text or "")
        if body:
            try:
                candidate = json.loads(body)
            except json.JSONDecodeError:
                candidate = None
            if isinstance(candidate, dict) and "action" in candidate:
                token = str(candidate.get("action") or "")
                args = candidate.get("args", candidate.get("arguments", candidate.get("parameters")))
                if not isinstance(args, dict):
                    return ActionParse(None, "action JSON requires an args object", True)
                return _validated(token, args, catalog)
            if isinstance(candidate, dict) and "name" in candidate:
                # Some small models emit the tool object itself instead of an
                # ACTION line: {"name": "<tool>", "parameters": {...}}. Accept
                # only that exact shape, and only when the name resolves and
                # the arguments validate against the offered contract. No
                # competing argument source is merged.
                token = str(candidate.get("name") or "")
                args = candidate.get("parameters", candidate.get("arguments"))
                if isinstance(args, dict) and set(candidate) <= {"name", "parameters", "arguments"}:
                    return _validated(token, args, catalog)
                return ActionParse(None, "tool JSON requires name and a parameters object", True)
        return ActionParse(None, None, False)

    remainder = match.group(1).strip()
    token, _, rest = remainder.partition(" ")
    item = _resolve(token, catalog)
    if item is None:
        names = ", ".join(entry["short"] for entry in catalog)
        return ActionParse(None, f"unknown action {token!r}; choose one of: {names}", True)
    if not rest.strip():
        return ActionParse(
            None,
            f"invalid arguments for {item['short']}: missing arguments; "
            'reply with one JSON object, for example '
            'ACTION: read_file {"path": "draft.csv"}',
            True,
        )
    try:
        args = _payload(rest)
    except json.JSONDecodeError:
        # A single required string may be passed bare: `ACTION: read_file draft.csv`.
        # This is deterministic only when the contract has exactly one required
        # string property; anything else remains invalid rather than guessed.
        schema = item["schema"]
        required = [name for name in (schema.get("required") or [])]
        properties = schema.get("properties") or {}
        bare = rest.strip().strip("`'\"")
        if (len(required) == 1 and properties.get(required[0], {}).get("type") == "string"
                and bare and all(ch not in bare for ch in "{}[]")):
            args = {required[0]: bare}
        else:
            return ActionParse(
                None,
                "arguments must be one JSON object, for example "
                'ACTION: read_file {"path": "draft.csv"}',
                True,
            )
    if not isinstance(args, dict):
        return ActionParse(
            None,
            "arguments must be a JSON object with the listed fields",
            True,
        )
    return _validated(token, args, catalog)


def _validated(
    token: str, args: dict[str, Any], catalog: list[dict[str, Any]]
) -> ActionParse:
    item = _resolve(token, catalog)
    if item is None:
        names = ", ".join(entry["short"] for entry in catalog)
        return ActionParse(None, f"unknown action {token!r}; choose one of: {names}", True)
    schema = item["schema"]
    try:
        params = normalize_parameters(schema, args)
        validate_parameters(schema, params)
    except CapabilityContractError as exc:
        return ActionParse(None, f"invalid arguments for {item['short']}: {exc}", True)
    return ActionParse(Action(item["name"], params), None, True)


def is_done(text: str) -> bool:
    return bool(_DONE_LINE.search(text or ""))
