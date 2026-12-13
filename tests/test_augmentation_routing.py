"""Deterministic adaptive augmentation routing and its runtime wiring."""

from __future__ import annotations

from core.augmentation import route, tool_terms
from core.identity import create_identity
from core.memory import MemoryFragment, MemoryType
from runtime.orchestrator import IdentityRuntime, InteractionRequest
from runtime.persistence import JSONFileBackend

FILE_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "file_tools__write_file",
            "description": "Write content to a file inside the workspace",
            "parameters": {"type": "object", "properties": {"path": {"type": "string"}}},
        },
    }
]
CALC_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "calc__calculate",
            "description": "Evaluate an arithmetic expression exactly",
            "parameters": {"type": "object", "properties": {"expression": {"type": "string"}}},
        },
    }
]


def test_stable_knowledge_routes_direct():
    decision = route("Explain photosynthesis in one sentence.", has_tools=True,
                     tool_definitions=FILE_TOOLS + CALC_TOOLS)
    assert decision.level == "direct"
    assert not decision.tools_allowed
    assert not decision.retrieval_allowed


def test_personal_reference_routes_grounded():
    decision = route("What is my project reference number?", has_tools=True,
                     tool_definitions=FILE_TOOLS, has_memory=True)
    assert decision.level == "grounded"
    assert decision.retrieval_allowed
    assert not decision.tools_allowed


def test_side_effect_with_artifact_routes_agentic():
    decision = route("Create a new file called report.txt with the total.",
                     has_tools=True, tool_definitions=FILE_TOOLS)
    assert decision.level == "agentic"
    assert "side_effect_with_artifact" in decision.reasons


def test_side_effect_without_tools_escalates_to_grounded_not_silence():
    decision = route("Delete the old report file.", has_tools=False)
    assert decision.level == "grounded"
    assert "side_effect_without_tools" in decision.reasons


def test_exact_computation_uses_matching_tool():
    decision = route("Calculate 317 times 46. Reply with the integer only.",
                     has_tools=True, tool_definitions=CALC_TOOLS)
    assert decision.level == "agentic"
    assert "exactness_with_matching_tool" in decision.reasons


def test_creative_prose_is_not_a_filesystem_request():
    decision = route("Write a short poem about the sea.", has_tools=True,
                     tool_definitions=FILE_TOOLS)
    assert decision.level == "direct"


def test_explicit_tool_contract_wins():
    decision = route("Please use the tool to check the current time.",
                     has_tools=True, tool_definitions=CALC_TOOLS)
    assert decision.level == "agentic"
    assert "explicit_tool_contract" in decision.reasons


def test_session_tool_continuity_keeps_tools_offered():
    decision = route("Thanks, and the second half?", has_tools=True,
                     tool_definitions=FILE_TOOLS, tools_already_offered=True)
    assert decision.level == "agentic"
    assert "session_tool_continuity" in decision.reasons


class RecordingAdapter:
    model = "routing-test"

    def __init__(self):
        self.contexts: list[str] = []
        self.tools: list = []

    def generate(self, context, user_input, identity, **kwargs):
        self.contexts.append(context)
        self.tools.append(kwargs.get("tools"))
        return "ok"


def _runtime(tmp_path, adapter):
    runtime = IdentityRuntime(adapter=adapter,
                              storage=JSONFileBackend(root_dir=str(tmp_path / "store")),
                              augmentation="adaptive")
    identity = create_identity("Router", identity_id="router")
    runtime.register(identity)
    return runtime, identity


def test_direct_turn_keeps_safety_directives_but_skips_retrieval(tmp_path):
    adapter = RecordingAdapter()
    runtime, identity = _runtime(tmp_path, adapter)
    runtime.memory_store.add(MemoryFragment(
        identity_id=identity.id, user_id="u", session_id="old",
        content="private historical detail", memory_type=MemoryType.EPISODIC,
    ))
    response = runtime.process(InteractionRequest(
        identity_id=identity.id, user_id="u",
        user_input="Explain the water cycle.", session_id="s1",
    ))
    assert response.metadata["generation_provenance"]["augmentation"]["level"] == "direct"
    assert "RULES OF ENGAGEMENT" in adapter.contexts[-1]
    assert "private historical detail" not in adapter.contexts[-1]
    assert not adapter.tools[-1]


def test_grounded_turn_retrieves_memory_without_tools(tmp_path):
    adapter = RecordingAdapter()
    runtime, identity = _runtime(tmp_path, adapter)
    runtime.memory_store.add(MemoryFragment(
        identity_id=identity.id, user_id="u", session_id="old",
        content="my project reference number is 445566", memory_type=MemoryType.EPISODIC,
    ))
    response = runtime.process(InteractionRequest(
        identity_id=identity.id, user_id="u",
        user_input="What is my project reference number?", session_id="s2",
    ))
    assert response.metadata["generation_provenance"]["augmentation"]["level"] == "grounded"
    assert "445566" in adapter.contexts[-1]
    assert not adapter.tools[-1]


def test_agentic_turn_offers_tools(tmp_path):
    adapter = RecordingAdapter()
    runtime, identity = _runtime(tmp_path, adapter)
    runtime.capability_registry.install(identity.id, "file_tools",
                                        config={"allowed_roots": [str(tmp_path)]})
    runtime.capability_registry.grant(identity.id, "file_tools", "filesystem:write")
    response = runtime.process(InteractionRequest(
        identity_id=identity.id, user_id="u",
        user_input="Create a new file called notes.txt in the workspace.",
        session_id="s3",
    ))
    assert response.metadata["generation_provenance"]["augmentation"]["level"] == "agentic"
    offered = adapter.tools[-1] or []
    assert any("file" in item["function"]["name"] for item in offered)
