"""Compact action protocol: validated alternative to native tool calls."""

from types import SimpleNamespace

import json

from adapters.openai_adapter import OpenAIAdapter
from core.action_protocol import action_catalog, parse_action, render_action_protocol

WRITE = {
    "type": "function",
    "function": {
        "name": "file_tools__write_file",
        "description": "Write a file",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
            "required": ["path", "content"],
            "additionalProperties": False,
        },
    },
}
READ = {
    "type": "function",
    "function": {
        "name": "filesystem__read_file",
        "description": "Read a file",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
            "additionalProperties": False,
        },
    },
}


def test_catalog_uses_short_stable_names_and_renders_a_tiny_protocol():
    catalog = action_catalog([READ, WRITE])
    assert [item["short"] for item in catalog] == ["read_file", "write_file"]
    text = render_action_protocol([READ, WRITE])
    assert "ACTION: <name> <json-object>" in text
    assert "- read_file {path:string}" in text
    assert "- write_file {path:string, content:string}" in text
    assert "DONE" in text
    # Full JSON schemas are not dumped into the prompt.
    assert '"additionalProperties"' not in text


def test_parse_accepts_one_action_line_and_validates_against_the_contract():
    parsed = parse_action('ACTION: read_file {"path": "draft.csv"}', [READ, WRITE])
    assert parsed.action is not None
    assert parsed.action.name == "filesystem__read_file"
    assert parsed.action.arguments == {"path": "draft.csv"}


def test_parse_never_guesses_missing_or_ambiguous_arguments():
    missing = parse_action("ACTION: write_file", [READ, WRITE])
    assert missing.action is None and missing.attempted
    assert "arguments" in missing.error

    wrong_type = parse_action('ACTION: write_file {"path": 3, "content": "x"}', [READ, WRITE])
    assert wrong_type.action is None and "invalid arguments" in wrong_type.error

    unknown = parse_action('ACTION: delete_everything {"path": "x"}', [READ, WRITE])
    assert unknown.action is None and "unknown action" in unknown.error

    not_an_action = parse_action("I will finish the report now.", [READ, WRITE])
    assert not_an_action.attempted is False and not_an_action.action is None


def test_parse_accepts_a_json_object_with_an_action_key():
    parsed = parse_action(
        json.dumps({"action": "write_file", "args": {"path": "out.csv", "content": "rows"}}),
        [READ, WRITE],
    )
    assert parsed.action.name == "file_tools__write_file"


class FakeCompletions:
    def __init__(self, contents):
        self.contents = list(contents)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        content = self.contents.pop(0)
        message = SimpleNamespace(content=content, tool_calls=None, reasoning_content=None)
        return SimpleNamespace(choices=[SimpleNamespace(message=message)])


def _adapter(contents):
    adapter = OpenAIAdapter(model="fixture", api_key="local")
    adapter.action_protocol = True
    completions = FakeCompletions(contents)
    adapter._client = SimpleNamespace(chat=SimpleNamespace(completions=completions))
    return adapter, completions


def test_adapter_executes_a_valid_action_through_the_gateway():
    executed = []

    def execute(name, args):
        executed.append((name, args))
        return json.dumps({"path": "/work/draft.csv", "bytes_written": 5})

    adapter, completions = _adapter([
        'ACTION: read_file {"path": "draft.csv"}',
        "DONE",
    ])
    output = adapter.generate(
        "system", "Finish the report.", SimpleNamespace(id="lab"),
        tools=[READ, WRITE], execute_tool=execute, max_tokens=32, retries=1,
    )

    assert output == "DONE"
    assert executed == [("filesystem__read_file", {"path": "draft.csv"})]
    # The first request carries the compact protocol and no native schemas.
    first = completions.calls[0]
    assert "ACTION: <name> <json-object>" in first["messages"][0]["content"]
    assert "tools" not in first
    # The model sees the observed result before its next decision.
    assert "TOOL RESULT" in completions.calls[1]["messages"][-1]["content"]


def test_adapter_returns_a_correction_without_executing_invalid_actions():
    executed = []

    def execute(name, args):
        executed.append((name, args))
        return "{}"

    adapter, completions = _adapter([
        "ACTION: write_file {\"path\": \"out.csv\"}",  # missing content
        "DONE",
    ])
    output = adapter.generate(
        "system", "Finish the report.", SimpleNamespace(id="lab"),
        tools=[READ, WRITE], execute_tool=execute, max_tokens=32, retries=1,
    )

    assert output == "DONE"
    assert executed == []
    correction = completions.calls[1]["messages"][-1]["content"]
    assert "could not be executed" in correction
    assert "content" in correction


def test_adapter_does_not_treat_arbitrary_prose_as_an_action():
    executed = []
    adapter, _ = _adapter(["The report is complete."])
    output = adapter.generate(
        "system", "Finish the report.", SimpleNamespace(id="lab"),
        tools=[READ], execute_tool=lambda name, args: executed.append(name) or "{}",
        max_tokens=32, retries=1,
    )
    assert output == "The report is complete."
    assert executed == []


def test_runtime_option_executes_an_action_through_the_capability_gateway(tmp_path):
    from core.identity import create_identity
    from runtime.orchestrator import IdentityRuntime, InteractionRequest

    target = tmp_path / "out.csv"
    adapter, _ = _adapter([
        f'ACTION: write_file {{"path": "{target}", "content": "year,rows"}}',
        "DONE",
    ])
    runtime = IdentityRuntime(adapter=adapter, action_protocol=True)
    # Prometheus' pre-check can recursively re-plan the same request; disable it
    # so this test measures only the action gateway and its execution evidence.
    runtime.prometheus = None
    runtime.register(create_identity(name="Protocol", identity_id="proto"))
    runtime.capability_registry.install(
        "proto", "file_tools", config={"allowed_roots": [str(tmp_path)]}
    )
    runtime.capability_registry.grant("proto", "file_tools", "filesystem:write")
    try:
        response = runtime.process(
            InteractionRequest(identity_id="proto", user_input="Write the report.")
        )
    finally:
        runtime.shutdown()

    assert target.read_text() == "year,rows"
    results = response.metadata["capability_results"]
    assert results and results[0]["success"] is True
    assert results[0]["action"] == "file_tools.write_file"


def test_parse_accepts_a_single_tool_object_without_merging_argument_sources():
    parsed = parse_action(
        '## write_file\n```json\n{"name": "write_file", "parameters": {"path": "out.csv", "content": "x"}}\n```',
        [READ, WRITE],
    )
    assert parsed.action is not None
    assert parsed.action.name == "file_tools__write_file"
    assert parsed.action.arguments == {"path": "out.csv", "content": "x"}

    # Two competing representations are rejected, never merged.
    competing = parse_action(
        '{"name": "write_file", "parameters": {"path": "out.csv", "content": "x"}, "content": "y"}',
        [READ, WRITE],
    )
    assert competing.action is None and competing.attempted

    # The name must be offered; a foreign tool is not executed.
    foreign = parse_action(
        '{"name": "delete_everything", "parameters": {"path": "out.csv"}}', [READ, WRITE]
    )
    assert foreign.action is None and "unknown action" in foreign.error


def test_parse_recovers_strict_relaxed_object_and_bare_single_string():
    relaxed = parse_action('ACTION: write_file {path: "out.csv", content: "a,b"}', [READ, WRITE])
    assert relaxed.action is not None
    assert relaxed.action.arguments == {"path": "out.csv", "content": "a,b"}

    bare = parse_action("ACTION: read_file draft.csv", [READ, WRITE])
    assert bare.action is not None and bare.action.arguments == {"path": "draft.csv"}

    # Nested or multi-required shapes are never resolved by guessing.
    nested = parse_action('ACTION: write_file {path: "a", content: {x: 1}}', [READ, WRITE])
    assert nested.action is None
    missing = parse_action("ACTION: write_file out.csv", [READ, WRITE])
    assert missing.action is None and "arguments" in missing.error
