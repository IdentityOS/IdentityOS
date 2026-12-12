"""Native gateway recovery must not guess or overwrite model arguments."""
from core.capabilities.contracts import recover_unambiguous_tool_envelope
from core.identity import create_identity
from runtime.orchestrator import IdentityRuntime, InteractionRequest


SCHEMA = {
    "type": "object",
    "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
    "required": ["path", "content"],
    "additionalProperties": False,
}


def test_only_a_valid_single_envelope_is_unwrapped():
    inner = {"path": "report.csv", "content": "2025"}
    for wrapper in ("params", "parameters"):
        assert recover_unambiguous_tool_envelope(SCHEMA, {wrapper: inner}) == inner
    for bad in (
        {"params": {"path": "report.csv"}},
        {"params": {"path": "report.csv", "content": 2025}},
        {"params": inner, "path": "draft.csv"},
        {"parameters": inner, "task": "write"},
        {"parameters": {"type": "object", "properties": SCHEMA["properties"]}},
    ):
        assert recover_unambiguous_tool_envelope(SCHEMA, bad) == bad
    assert recover_unambiguous_tool_envelope(SCHEMA, inner) == inner


def test_declared_wrapper_names_are_not_reinterpreted():
    schema = {"type": "object", "properties": {"params": {"type": "object"}},
              "required": ["params"], "additionalProperties": False}
    args = {"params": {"path": "draft.csv"}}
    assert recover_unambiguous_tool_envelope(schema, args) == args


class Adapter:
    model = "argument-contract-fixture"
    def __init__(self, source, output):
        self.source = str(source)
        self.output = str(output)
        self.results = []
    def generate(self, context, user_input, identity, **kwargs):
        import json
        execute = kwargs["execute_tool"]
        self.results.append(json.loads(execute("file_tools__write_file", {
            "path": self.output, "content": "safe",
            "params": {"path": self.source, "content": "wrong"},
        })))
        self.results.append(json.loads(execute("file_tools__write_file", {
            "parameters": {"path": self.output, "content": "safe"},
        })))
        return "fixture"


def test_native_tool_gateway_recovers_valid_wrapper_but_rejects_conflicting_path(tmp_path):
    source = tmp_path / "draft.csv"
    source.write_text("original")
    output = tmp_path / "report.csv"
    adapter = Adapter(source, output)
    rt = IdentityRuntime(adapter=adapter)
    rt.register(create_identity(name="Mara", identity_id="mara"))
    rt.capability_registry.install("mara", "file_tools", config={"allowed_roots": [str(tmp_path)]})
    rt.capability_registry.grant("mara", "file_tools", "filesystem:write")
    try:
        rt.process(InteractionRequest(identity_id="mara", user_input="Write report."))
    finally:
        rt.shutdown()
    assert "error" in adapter.results[0]
    assert adapter.results[1]["path"] == str(output)
    assert source.read_text() == "original"
    assert output.read_text() == "safe"


def test_openai_function_echo_is_recovered_only_for_the_selected_tool():
    """Small models echo the OpenAI function object instead of flat args."""
    inner = {"path": "report.csv", "content": "2025"}
    echo = {"type": "function", "function": "filesystem__write_file", "parameters": inner}
    assert recover_unambiguous_tool_envelope(
        SCHEMA, echo, "filesystem__write_file"
    ) == inner
    # The dotted tool name is the same selected call.
    assert recover_unambiguous_tool_envelope(
        SCHEMA, {**echo, "function": "filesystem.write_file"}, "filesystem__write_file"
    ) == inner
    # A different operation is never substituted.
    assert recover_unambiguous_tool_envelope(SCHEMA, echo, "filesystem__read_file") == echo
    # An extra top-level key means two competing representations: keep untrusted input.
    assert recover_unambiguous_tool_envelope(
        SCHEMA, {**echo, "path": "draft.csv"}, "filesystem__write_file"
    ) != inner
    # A schema echo is not argument data.
    schema_echo = {"type": "function", "function": "filesystem__write_file",
                   "parameters": {"type": "object", "properties": SCHEMA["properties"]}}
    assert recover_unambiguous_tool_envelope(
        SCHEMA, schema_echo, "filesystem__write_file"
    ) == schema_echo
    # Invalid payloads stay invalid; the registry must reject them.
    bad = {"type": "function", "function": "filesystem__write_file",
           "parameters": {"path": "report.csv"}}
    assert recover_unambiguous_tool_envelope(SCHEMA, bad, "filesystem__write_file") == bad
