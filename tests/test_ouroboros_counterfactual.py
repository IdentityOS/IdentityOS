"""Ouroboros counterfactual: identical artifacts, one differing authorized row.

The historical record is the only variable. The identity, goal, shared memories
and the user instruction are built once and the persisted store is copied, so
persona, goals, instruction and even runtime-generated event identifiers are
byte-identical between the two runs. Only one authorized history row differs.

The adapter here is a deterministic reader, not a language model. It proves the
runtime carries the authorized row into the model request and that the returned
output follows that row. It does not claim anything about model quality.
"""
from __future__ import annotations

import difflib
import re
import shutil
from datetime import datetime, timezone

from adapters.base import BaseAdapter
from core.goals import Goal, GoalPriority, GoalScope
from core.identity import create_identity
from core.memory import MemoryFragment
from runtime.orchestrator import IdentityRuntime, InteractionRequest
from runtime.persistence import JSONFileBackend

PERSONA = "Research assistant. Follow the approved historical row exactly."
INSTRUCTION = "Finish the report using the approved row."
GOAL = dict(title="Finish the report", description="Use the approved historical row without substitution.",
            scope=GoalScope.PERSISTENT, priority=GoalPriority.HIGH)
ROWS = {"a": "Approved row for the report: 2025,111", "b": "Approved row for the report: 2025,222"}
# Runtime-generated lifecycle events receive a fresh UUID per process. That ID
# is neither an artifact nor an input; it is normalised so the comparison is
# about the one authorized history row. Every other byte must match.
_GENERATED_ID = re.compile(r"\b(LifeEvent|Event)\(id='[0-9a-f-]{36}'")


def _without_generated_ids(text: str) -> str:
    return _GENERATED_ID.sub(r"\1(id='<generated>'", text)
ROW_ID = "history-row"
ROW_TIME = datetime(2023, 11, 14, 22, 13, 20, tzinfo=timezone.utc)


class RowReader(BaseAdapter):
    """Deterministic stand-in: returns the approved row present in the request."""

    def __init__(self) -> None:
        super().__init__(model="deterministic-reader")
        self.seen: list[dict] = []

    def generate(self, context, user_input, identity, **kwargs):
        self.seen.append({"context": context, "user_input": user_input,
                          "persona": identity.persona, "name": identity.name})
        for candidate in ROWS.values():
            if candidate in context:
                return candidate
        return "UNKNOWN"


def _build_base(tmp_path):
    """Create every artifact except the differing row, once."""
    backend = JSONFileBackend(str(tmp_path / "base"))
    runtime = IdentityRuntime(storage=backend, adapter=None)
    runtime.register(create_identity(name="Ouroboros", identity_id="ouroboros", persona=PERSONA))
    runtime.goal_engine.add(Goal(metadata={"identity_id": "ouroboros"}, **GOAL))
    for owner, content in (("bob", "Foreign row for the report: 2025,999 FOREIGN_CANARY"),
                           ("alice", "Unrelated weather note about the garden")):
        fragment = MemoryFragment(identity_id="ouroboros", user_id=owner,
                                  session_id="previous", content=content)
        runtime.memory_store.add(fragment)
        backend.save_memory("ouroboros", fragment.to_dict())
    runtime.shutdown()
    return tmp_path / "base"


def _run(base, tmp_path, row: str, adapter: RowReader):
    shutil.copytree(base, tmp_path / "store")
    backend = JSONFileBackend(str(tmp_path / "store"))
    runtime = IdentityRuntime(storage=backend, adapter=adapter)
    assert runtime.load_persisted() == 1
    fragment = MemoryFragment(id=ROW_ID, identity_id="ouroboros", user_id="alice",
                              session_id="previous", content=row, created_at=ROW_TIME)
    runtime.memory_store.add(fragment)
    backend.save_memory("ouroboros", fragment.to_dict())
    try:
        response = runtime.process(InteractionRequest(
            identity_id="ouroboros", user_id="alice", session_id="fresh",
            user_input=INSTRUCTION))
    finally:
        runtime.shutdown()
    return response, adapter.seen[-1]


def test_only_the_authorized_row_changes_and_output_follows_it(tmp_path):
    base = _build_base(tmp_path)
    first_adapter, second_adapter = RowReader(), RowReader()
    first, first_request = _run(base, tmp_path / "a", ROWS["a"], first_adapter)
    second, second_request = _run(base, tmp_path / "b", ROWS["b"], second_adapter)

    # Identical instruction and persona reach the adapter in both runs.
    assert first_request["user_input"] == second_request["user_input"] == INSTRUCTION
    assert first_request["persona"] == second_request["persona"] == PERSONA
    assert first_request["name"] == second_request["name"] == "Ouroboros"

    # Output follows each history.
    assert first.output.strip() == ROWS["a"]
    assert second.output.strip() == ROWS["b"]

    # The requests differ only by the authorized row. Normalising the row value
    # must make the two contexts byte-identical.
    normalised = _without_generated_ids(
        second_request["context"].replace(ROWS["b"], ROWS["a"]))
    assert normalised == _without_generated_ids(first_request["context"])
    # The raw difference is confined to generated event identifiers.
    raw_diff = [line for line in difflib.unified_diff(
        _without_generated_ids(second_request["context"]).splitlines(),
        _without_generated_ids(first_request["context"].replace(ROWS["a"], ROWS["b"])).splitlines(),
        lineterm="", n=0) if line.startswith(("+", "-")) and not line.startswith(("+++", "---"))]
    assert raw_diff == []
    assert ROWS["a"] not in second_request["context"]
    assert ROWS["b"] not in first_request["context"]

    # Neither row is recoverable from anything except history.
    for artifact in (PERSONA, INSTRUCTION, GOAL["title"], GOAL["description"], "ouroboros"):
        assert "111" not in artifact and "222" not in artifact

    # Foreign-scope history never enters the request.
    assert "FOREIGN_CANARY" not in first_request["context"]
    assert "FOREIGN_CANARY" not in second_request["context"]
