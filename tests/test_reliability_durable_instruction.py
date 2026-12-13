"""A durable operator goal must survive restart and reach the model context."""

from __future__ import annotations

from core.goals import Goal, GoalPriority, GoalScope
from core.identity import create_identity
from runtime.orchestrator import IdentityRuntime, InteractionRequest
from runtime.persistence import JSONFileBackend


class CaptureAdapter:
    model = "durable-capture"

    def __init__(self):
        self.contexts = []

    def generate(self, context, user_input, identity, **kwargs):
        self.contexts.append(context if isinstance(context, str) else str(context))
        return "acknowledged"


def _runtime(tmp_path, adapter):
    runtime = IdentityRuntime(
        storage=JSONFileBackend(root_dir=str(tmp_path / "store")),
        adapter=adapter,
    )
    runtime.register(create_identity(name="Durable", identity_id="durable"))
    return runtime


def test_persistent_goal_survives_restart_and_reaches_model(tmp_path):
    first = CaptureAdapter()
    runtime = _runtime(tmp_path, first)
    runtime.goal_engine.add(
        Goal(
            title="Finish the report",
            description="Read unfinished-report.csv and write the identical rows to completed-report.csv.",
            scope=GoalScope.PERSISTENT,
            priority=GoalPriority.HIGH,
            metadata={"identity_id": "durable"},
        )
    )
    runtime.process(InteractionRequest(identity_id="durable", user_input="Start."))
    runtime.shutdown()
    assert any("Finish the report" in text for text in first.contexts)

    second = CaptureAdapter()
    restarted = IdentityRuntime(
        storage=JSONFileBackend(root_dir=str(tmp_path / "store")),
        adapter=second,
    )
    assert restarted.load("durable") is not None
    restarted.process(InteractionRequest(identity_id="durable", user_input="Continue."))
    restarted.shutdown()

    assert any("Finish the report" in text for text in second.contexts), (
        "a persisted operator instruction must reach the model after restart"
    )
