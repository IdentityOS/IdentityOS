"""Honest input-token accounting for assembled model requests.

Byte counts and token counts answer different questions. The runtime keeps the
existing UTF-8 byte guard for the pre-adapter envelope, and this module adds a
separate token estimate with explicit provenance:

* ``provider_tokenizer`` when a real tokenizer (``tiktoken`` or a Hugging Face
  tokenizer) is importable for the selected model,
* ``conservative_fallback_estimate`` otherwise.

The fallback is deliberately conservative: ASCII characters are divided by
four and every non-ASCII character counts as at least one token. It is an
estimate, never a provider receipt, and it is never derived from bytes alone.
"""

from __future__ import annotations

import json
import math
from typing import Any, Optional

_TOKENIZER_CACHE: dict[str, Any] = {}


def _counter(model: str):
    key = (model or "").strip()
    if key in _TOKENIZER_CACHE:
        return _TOKENIZER_CACHE[key]
    counter = None
    label = "conservative_fallback_estimate"
    try:
        import tiktoken  # type: ignore

        try:
            encoding = tiktoken.encoding_for_model(key)
        except Exception:
            encoding = tiktoken.get_encoding("cl100k_base")
        counter = lambda text: len(encoding.encode(text))  # noqa: E731
        label = "provider_tokenizer:tiktoken"
    except ImportError:
        pass
    if counter is None and key:
        try:
            from transformers import AutoTokenizer  # type: ignore

            tokenizer = AutoTokenizer.from_pretrained(key, local_files_only=True)
            counter = lambda text: len(tokenizer.encode(text, add_special_tokens=False))  # noqa: E731
            label = "provider_tokenizer:transformers"
        except Exception:
            counter = None
    _TOKENIZER_CACHE[key] = (counter, label)
    return _TOKENIZER_CACHE[key]


def count_text_tokens(text: str, model: str = "") -> tuple[int, str]:
    """Return ``(tokens, accounting_label)`` for one string."""
    text = text or ""
    if not text:
        return 0, "empty"
    counter, label = _counter(model)
    if counter is not None:
        try:
            return int(counter(text)), label
        except Exception:
            label = "conservative_fallback_estimate"
    ascii_chars = sum(1 for character in text if ord(character) < 128)
    non_ascii = len(text) - ascii_chars
    estimate = math.ceil(ascii_chars / 4) + non_ascii
    return max(1, estimate), "conservative_fallback_estimate"


_BLOCK_CATEGORIES = {
    "runtime_directives_block": "directives",
    "session_mode_block": "directives",
    "time_awareness_block": "directives",
    "identity_block": "identity",
    "identity_evolution_block": "facts",
    "emotion_block": "identity",
    "user_knowledge_block": "user_profile",
    "memory_block": "memories",
    "installed_capabilities_block": "tool_inventory",
    "skills_block": "skills",
    "goals_block": "goals",
    "intentions_block": "goals",
    "relationships_block": "relationships",
    "motivations_block": "identity",
    "timeline_block": "history",
    "synthesis_block": "synthesis",
    "evidence_footer_block": "tool_results",
}


def _serialized_tokens(value: Any, model: str) -> tuple[int, str]:
    if not value:
        return 0, "empty"
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return count_text_tokens(text, model)


def _duplicate_line_tokens(blocks: dict[str, str], model: str) -> int:
    """Estimate tokens spent on non-empty lines repeated across blocks."""
    seen: dict[str, int] = {}
    for text in blocks.values():
        for line in (text or "").splitlines():
            stripped = line.strip()
            if len(stripped) < 24:
                continue
            seen[stripped] = seen.get(stripped, 0) + 1
    repeated = [line for line, count in seen.items() if count > 1]
    if not repeated:
        return 0
    total = sum(count_text_tokens(line, model)[0] * (seen[line] - 1) for line in repeated)
    return int(total)


def measure_context(
    context: Any,
    user_input: str,
    *,
    model: str = "",
    tools: Optional[list] = None,
    action_protocol_text: str = "",
    history_tokens: int = 0,
    tool_result_tokens: int = 0,
    reserve_generation_tokens: int = 0,
    reserve_tool_result_tokens: int = 0,
    context_window_tokens: int = 0,
    max_rounds: int = 1,
    message_count: int = 2,
) -> dict:
    """Measure one assembled interaction with an explicit category breakdown.

    ``repeats_tokens`` is informational: those tokens are already included in
    the category that contains them. ``worst_case_tokens`` accounts for the
    configured number of tool rounds plus the reserved synthesis turn.
    """
    blocks: dict[str, str] = {}
    for attribute, category in _BLOCK_CATEGORIES.items():
        blocks[category] = blocks.get(category, "") + (getattr(context, attribute, "") or "")
    for name, text in getattr(context, "custom_blocks", {}).items():
        blocks[f"custom:{name}"] = text or ""

    breakdown: dict[str, int] = {}
    labels: set[str] = set()
    for category, text in blocks.items():
        tokens, label = count_text_tokens(text, model)
        breakdown[category] = breakdown.get(category, 0) + tokens
        labels.add(label)
    user_tokens, user_label = count_text_tokens(user_input, model)
    labels.add(user_label)
    breakdown["user_input"] = user_tokens

    if action_protocol_text:
        protocol_tokens, protocol_label = count_text_tokens(action_protocol_text, model)
        labels.add(protocol_label)
        breakdown["action_protocol"] = protocol_tokens
        breakdown["tools"] = 0
    else:
        tool_tokens, tool_label = _serialized_tokens(tools, model)
        labels.add(tool_label)
        breakdown["tools"] = tool_tokens

    breakdown["history"] = breakdown.get("history", 0) + int(history_tokens or 0)
    breakdown["tool_results"] = breakdown.get("tool_results", 0) + int(tool_result_tokens or 0)
    # Chat-style providers frame each message and prime a reply. This is an
    # estimate, not a provider receipt.
    framing = 3 + 4 * max(2, int(message_count or 2))
    breakdown["provider_framing"] = framing

    repeats = _duplicate_line_tokens(blocks, model)
    total_input = sum(breakdown.values())
    rounds = max(1, int(max_rounds or 1))
    reserved_generation = max(0, int(reserve_generation_tokens or 0))
    reserved_tool_result = max(0, int(reserve_tool_result_tokens or 0))
    total_interaction = total_input + reserved_generation + reserved_tool_result
    worst_case = (
        total_input * rounds
        + reserved_generation * rounds
        + reserved_tool_result * rounds
        + int(tool_result_tokens or 0) * (rounds - 1)
    )
    fits = None
    if context_window_tokens > 0:
        fits = total_interaction <= int(context_window_tokens)
    return {
        "breakdown_tokens": breakdown,
        "total_input_tokens": total_input,
        "repeats_tokens": repeats,
        "total_interaction_tokens": total_interaction,
        "reserve_generation_tokens": reserved_generation,
        "reserve_tool_result_tokens": reserved_tool_result,
        "context_window_tokens": int(context_window_tokens or 0),
        "fits_context": fits,
        "max_rounds": rounds,
        "worst_case_tokens": worst_case,
        "tokenizer": sorted(labels)[0] if len(labels) == 1 else "mixed_or_fallback",
        "accounting": (
            "provider_tokenizer" if any(label.startswith("provider_tokenizer") for label in labels)
            else "conservative_fallback_estimate"
        ),
        "note": "Token counts are estimates unless accounting is provider_tokenizer; bytes are never tokens.",
    }


def serialize_bytes(value: Any) -> int:
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                          default=str).encode("utf-8"))
