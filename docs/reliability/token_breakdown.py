"""Token breakdown across short/long histories, large identities and catalogs.

This probe composes real context objects but makes no provider request. It
reports category estimates with explicit accounting provenance. When no
tokenizer is installed the counts are conservative estimates, never receipts.

Usage:
    python docs/reliability/token_breakdown.py --out docs/reliability/mission-03/raw/tokens.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.cognitive_engine import ContextComposer  # noqa: E402
from core.identity import create_identity  # noqa: E402
from core.identity_facts import FactDomain, FactStore, FactStatus, IdentityFact  # noqa: E402
from core.memory import MemoryFragment, MemoryStore, MemoryType  # noqa: E402
from core.token_budget import count_text_tokens, measure_context  # noqa: E402


def _tools(count: int) -> list[dict]:
    return [
        {
            "type": "function",
            "function": {
                "name": f"provider_{index}__action_{index}",
                "description": f"Capability {index} performs a bounded operation",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string"},
                        "content": {"type": "string"},
                        "timeout": {"type": ["integer", "null"]},
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
        }
        for index in range(count)
    ]


def _prompts(count: int) -> list[str]:
    return [f"## Provider{index} Skills\n- provider_{index}.run: run action {index}" for index in range(count)]


def _memory(count: int) -> MemoryStore:
    store = MemoryStore()
    for index in range(count):
        store.add(MemoryFragment(
            identity_id="scale", user_id="u", session_id=f"s{index % 10}",
            content=f"Record {index}: quarterly report planning note {index}",
            memory_type=MemoryType.EPISODIC,
            tags=["interaction"] if index % 3 == 0 else [],
        ))
    return store


def _facts(count: int) -> FactStore:
    store = FactStore()
    for index in range(count):
        store.add(IdentityFact(
            fact_id=f"fact-{index}",
            domain=FactDomain.PREFERENCE,
            field=f"preferences.topic_{index}",
            value=f"value {index}",
            confidence=0.8,
            status=FactStatus.ACTIVE,
        ))
    return store


def _history_tokens(messages: int) -> int:
    if messages <= 0:
        return 0
    return count_text_tokens(
        "\n".join(f"User: question {index}\nAssistant: answer {index}" for index in range(messages))
    )[0]


def measure_case(compact: bool, *, memories: int, facts: int, tools: int,
                 history_messages: int, action_protocol: bool) -> dict:
    composer = ContextComposer(compact_context=compact, max_tokens=0)
    identity = create_identity(name="Scale", identity_id="scale")
    store = _memory(memories)
    context = composer.compose(
        identity=identity,
        memory_store=store,
        fact_store=_facts(facts),
        capability_prompts=_prompts(tools),
        user_id="u",
        query="summarize the quarterly report",
        top_k_memories=5,
        session_id="s0",
    )
    tool_defs = _tools(tools)
    protocol = ""
    if action_protocol:
        from core.action_protocol import render_action_protocol
        protocol = render_action_protocol(tool_defs)
    result = measure_context(
        context,
        "summarize the quarterly report",
        tools=tool_defs,
        action_protocol_text=protocol,
        history_tokens=_history_tokens(history_messages),
        reserve_generation_tokens=512,
        reserve_tool_result_tokens=2048,
        max_rounds=4,
        message_count=2 + 2 * history_messages,
    )
    return {
        "profile": "compact" if compact else "standard",
        "memories": memories,
        "facts": facts,
        "tools": tools,
        "history_messages": history_messages,
        "action_protocol": action_protocol,
        "breakdown_tokens": result["breakdown_tokens"],
        "total_input_tokens": result["total_input_tokens"],
        "repeats_tokens": result["repeats_tokens"],
        "total_interaction_tokens": result["total_interaction_tokens"],
        "worst_case_tokens": result["worst_case_tokens"],
        "accounting": result["accounting"],
        "tokenizer": result["tokenizer"],
    }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    cases = []
    for profile in (False, True):
        for label, kwargs in [
            ("short_history", dict(memories=20, facts=10, tools=8, history_messages=0,
                                   action_protocol=False)),
            ("long_history", dict(memories=200, facts=10, tools=8, history_messages=40,
                                  action_protocol=False)),
            ("large_identity", dict(memories=200, facts=300, tools=8, history_messages=8,
                                    action_protocol=False)),
            ("large_catalog", dict(memories=200, facts=10, tools=64, history_messages=8,
                                   action_protocol=False)),
            ("large_catalog_action_protocol", dict(memories=200, facts=10, tools=64,
                                                   history_messages=8, action_protocol=True)),
            ("multi_step", dict(memories=200, facts=10, tools=16, history_messages=8,
                                action_protocol=False)),
        ]:
            entry = measure_case(profile, **kwargs)
            entry["case"] = label
            cases.append(entry)
    report = {
        "probe": "token_breakdown",
        "accounting": "provider tokenizer when importable; otherwise conservative estimate",
        "tokenizer_available": any(
            count_text_tokens("probe", model="gpt-4o")[1].startswith("provider_tokenizer")
            for _ in [0]
        ),
        "cases": cases,
    }
    text = json.dumps(report, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text)
    print(text)


if __name__ == "__main__":
    main()
