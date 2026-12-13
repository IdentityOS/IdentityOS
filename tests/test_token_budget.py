"""Token accounting and compact-context redundancy regressions."""

from __future__ import annotations

from core.cognitive_engine import ComposedContext, ContextComposer
from core.token_budget import count_text_tokens, measure_context
from core.action_protocol import render_action_protocol


def test_fallback_token_estimate_is_labelled_and_never_bytes_equals_tokens():
    tokens, accounting = count_text_tokens("hello world " * 100)
    assert accounting == "conservative_fallback_estimate"
    assert tokens > 0
    # The label is explicit; callers must not treat this as a provider receipt.
    tokens_ascii, _ = count_text_tokens("a" * 400)
    tokens_non_ascii, _ = count_text_tokens("é" * 400)
    assert tokens_non_ascii >= tokens_ascii


def test_category_breakdown_and_reserved_space():
    context = ComposedContext(
        runtime_directives_block="rules",
        identity_block="identity",
        memory_block="memory record",
        goals_block="goal",
        skills_block="skills",
        evidence_footer_block="tool result",
    )
    result = measure_context(
        context,
        "user input",
        tools=[{"type": "function", "function": {"name": "x", "parameters": {}}}],
        reserve_generation_tokens=256,
        reserve_tool_result_tokens=512,
        max_rounds=3,
        context_window_tokens=10_000,
    )
    breakdown = result["breakdown_tokens"]
    assert breakdown["directives"] > 0
    assert breakdown["identity"] > 0
    assert breakdown["memories"] > 0
    assert breakdown["goals"] > 0
    assert breakdown["skills"] > 0
    assert breakdown["tool_results"] > 0
    assert breakdown["tools"] > 0
    assert breakdown["provider_framing"] > 0
    assert result["total_interaction_tokens"] == (
        result["total_input_tokens"] + 256 + 512
    )
    assert result["worst_case_tokens"] > result["total_interaction_tokens"]
    assert result["fits_context"] is True
    assert result["accounting"] in {
        "provider_tokenizer", "conservative_fallback_estimate"
    }
    assert "bytes are never tokens" in result["note"]


def test_action_protocol_replaces_native_tool_schemas_in_the_measurement():
    context = ComposedContext(runtime_directives_block="rules")
    tools = [{"type": "function", "function": {
        "name": "filesystem__write_file",
        "description": "write a file",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                       "required": ["path"]},
    }}]
    protocol = render_action_protocol(tools)
    result = measure_context(
        context, "write", tools=tools, action_protocol_text=protocol,
    )
    assert result["breakdown_tokens"]["tools"] == 0
    assert result["breakdown_tokens"]["action_protocol"] > 0


def test_duplicate_lines_are_reported_without_double_counting():
    repeated = "This directive line is intentionally long enough to count."
    context = ComposedContext(
        runtime_directives_block=repeated,
        skills_block=repeated,
    )
    result = measure_context(context, "hello")
    assert result["repeats_tokens"] > 0
    # The repeated text is already inside the category totals.
    assert result["total_input_tokens"] >= result["repeats_tokens"]


def test_compact_mode_drops_duplicate_capability_prompts_but_keeps_inventory():
    from core.identity import create_identity

    prompts = ["## Browser Skills\n- browser.read: read a page"]
    identity = create_identity(name="I", identity_id="i")
    compact = ContextComposer(compact_context=True, include_identity=False,
                              include_identity_evolution=False)
    legacy = ContextComposer(compact_context=False, include_identity=False,
                             include_identity_evolution=False)
    compact_ctx = compact.compose(identity=identity, capability_prompts=prompts)
    legacy_ctx = legacy.compose(identity=identity, capability_prompts=prompts)
    assert compact_ctx.skills_block == ""
    assert "Browser" in compact_ctx.installed_capabilities_block
    assert "Browser Skills" in legacy_ctx.skills_block
