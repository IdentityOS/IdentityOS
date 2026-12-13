"""Measure adaptive augmentation routing accuracy and its consequences.

The scenario set is deliberately general (everyday assistant requests), not a
copy of the benchmark cohort. Labels express the minimum augmentation a correct
answer needs; the router never sees them. The probe reports routing accuracy,
confusion counts, and the token cost of over- or under-escalation using the same
token accounting as the runtime.

Usage:
    python docs/reliability/adaptive_routing.py \
        --out docs/reliability/mission-03/raw/adaptive_routing_20261212.json
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.augmentation import LEVELS, route  # noqa: E402
from core.cognitive_engine import ContextComposer  # noqa: E402
from core.identity import create_identity  # noqa: E402
from core.identity_facts import FactDomain, FactStore, FactStatus, IdentityFact  # noqa: E402
from core.memory import MemoryFragment, MemoryStore, MemoryType  # noqa: E402
from core.token_budget import measure_context  # noqa: E402

SCENARIOS = [
    ("stable_science", "Explain how photosynthesis works.", "direct"),
    ("stable_history", "Summarize the causes of the French Revolution.", "direct"),
    ("brainstorm", "Suggest three names for a small bakery.", "direct"),
    ("creative", "Write a short poem about the sea.", "direct"),
    ("personal_recall", "What is my project reference number?", "grounded"),
    ("correction", "That number changed; what is my current reference?", "grounded"),
    ("continuation", "What did we decide about the supplier?", "grounded"),
    ("preference", "What is my preferred meeting time?", "grounded"),
    ("open_goal", "How is our migration plan progressing?", "grounded"),
    ("identity_state", "Which capabilities do you currently have?", "grounded"),
    ("create_file", "Create report.txt with the totals in the workspace.", "agentic"),
    ("edit_file", "Append a summary line to notes.md.", "agentic"),
    ("delete_file", "Remove the stale export.csv file.", "agentic"),
    ("run_command", "Run the test command in the repository and report the exit code.", "agentic"),
    ("web_evidence", "Search the web for the latest release notes.", "agentic"),
    ("exact_math", "Calculate 317 times 46 exactly.", "agentic"),
    ("send_message", "Send the draft message to the team channel.", "agentic"),
    ("explicit_tool", "Use the tool to check the current version.", "agentic"),
    ("personal_unknown", "What is my sister's favorite book?", "grounded"),
    ("check_endpoint", "Check whether the URL is reachable.", "agentic"),
    ("meeting_notes", "Save these meeting notes to notes.md.", "agentic"),
    ("download_invoice", "Download the invoice PDF from the portal.", "agentic"),
    ("basic_capital", "What is the capital of Peru?", "direct"),
    ("define_word", "Define the word 'laconic' and give one example.", "direct"),
    ("travel_preference", "Remind me what my travel preference is.", "grounded"),
    ("hiring_status", "Where are we with the hiring plan?", "grounded"),
]


def _tools(count: int) -> list[dict]:
    definitions = [
        {"type": "function", "function": {
            "name": "calc__calculate",
            "description": "Evaluate an arithmetic expression exactly",
            "parameters": {"type": "object", "properties": {"expression": {"type": "string"}}},
        }},
        {"type": "function", "function": {
            "name": "file_tools__write_file",
            "description": "Write content to a file inside the workspace",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        }},
        {"type": "function", "function": {
            "name": "file_tools__read_file",
            "description": "Read a file from the workspace",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        }},
        {"type": "function", "function": {
            "name": "shell__run_command",
            "description": "Run a shell command and return stdout, stderr and exit code",
            "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
        }},
        {"type": "function", "function": {
            "name": "browser__search_web",
            "description": "Search the web for current information",
            "parameters": {"type": "object", "properties": {"query": {"type": "string"}}},
        }},
        {"type": "function", "function": {
            "name": "messaging__send_message",
            "description": "Send a message to a channel",
            "parameters": {"type": "object", "properties": {"text": {"type": "string"}}},
        }},
    ]
    return definitions[:count]


def _memory(count: int) -> MemoryStore:
    store = MemoryStore()
    for index in range(count):
        store.add(MemoryFragment(
            identity_id="scale", user_id="u", session_id=f"s{index % 5}",
            content=f"Record {index}: project reference number is {100000 + index}",
            memory_type=MemoryType.EPISODIC,
        ))
    return store


def _facts(count: int) -> FactStore:
    store = FactStore()
    for index in range(count):
        store.add(IdentityFact(
            fact_id=f"fact-{index}", domain=FactDomain.PREFERENCE,
            field=f"preferences.item_{index}", value=f"value {index}",
            confidence=0.7, status=FactStatus.ACTIVE,
        ))
    return store


def _cost(level: str, tools: list[dict]) -> int:
    composer = ContextComposer(compact_context=True, max_tokens=0)
    identity = create_identity(name="Router", identity_id="scale")
    context = composer.compose(
        identity=identity,
        memory_store=_memory(40) if level != "direct" else MemoryStore(),
        fact_store=_facts(10),
        capability_prompts=[f"## Tool{i}" for i in range(len(tools))] if level == "agentic" else None,
        user_id="u",
        query="representative request",
        top_k_memories=0 if level == "direct" else 5,
        session_id="s0",
    )
    measured = measure_context(
        context,
        "representative request",
        tools=tools if level == "agentic" else None,
        reserve_generation_tokens=128,
        reserve_tool_result_tokens=512,
        max_rounds=2,
    )
    return measured["total_input_tokens"]


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()

    tools = _tools(6)
    costs = {level: _cost(level, tools) for level in LEVELS}
    results = []
    confusion = {expected: {chosen: 0 for chosen in LEVELS} for expected in LEVELS}
    for name, text, expected in SCENARIOS:
        decision = route(text, has_tools=True, tool_definitions=tools,
                         has_memory=True, has_facts=True)
        confusion[expected][decision.level] += 1
        results.append({
            "scenario": name,
            "expected": expected,
            "chosen": decision.level,
            "correct": decision.level == expected,
            "reasons": list(decision.reasons),
            "input_tokens_at_chosen_level": costs[decision.level],
            "input_tokens_at_expected_level": costs[expected],
        })

    total = len(results)
    correct = sum(item["correct"] for item in results)
    under = [item for item in results
             if LEVELS.index(item["chosen"]) < LEVELS.index(item["expected"])]
    over = [item for item in results
            if LEVELS.index(item["chosen"]) > LEVELS.index(item["expected"])]
    misroutes = [item for item in results if not item["correct"]]
    report = {
        "probe": "adaptive_routing",
        "scenarios": total,
        "accuracy": correct / total,
        "correct": correct,
        "under_escalations": len(under),
        "over_escalations": len(over),
        "confusion": confusion,
        "cost_tokens_by_level": costs,
        "over_escalation_tokens": sum(
            abs(item["input_tokens_at_chosen_level"] - item["input_tokens_at_expected_level"])
            for item in over
        ),
        "under_escalation_tokens": sum(
            abs(item["input_tokens_at_chosen_level"] - item["input_tokens_at_expected_level"])
            for item in under
        ),
        "misroutes": misroutes,
        "caveat": (
            "Synthetic general scenarios and conservative token estimates; routing "
            "accuracy is not a model-success measurement."
        ),
    }
    text = json.dumps(report, indent=2) + "\n"
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text)
    print(text)


if __name__ == "__main__":
    main()
