"""
drift.py — Goal Drift Detection and Stagnation Watchdog.

Implements the progress watchdog that compares actual outcomes against the
goal contract, detecting when work is drifting from the authorized objective.

Drift statuses are durable — they persist across restarts, model changes,
and agent delegation.
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from core.executive.goal_contract import DriftStatus, GoalContract, ResourceBudget
from core.executive.models import Task, TaskStep, TaskStepStatus


class StagnationTrigger(str, Enum):
    """What triggered a stagnation detection."""

    NO_VERIFIED_PROGRESS = "no_verified_progress"
    REPEATED_FAILURES = "repeated_failures"
    BUDGET_EXHAUSTED = "budget_exhausted"
    EXPLORATION_EXCEEDED = "exploration_exceeded"
    DECISION_BOUNDARY = "decision_boundary"
    GOAL_SUBSTITUTION = "goal_substitution"
    EVIDENCE_GAP = "evidence_gap"


@dataclass
class StagnationEvent:
    """A detected stagnation or drift event."""

    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    trigger: StagnationTrigger = StagnationTrigger.NO_VERIFIED_PROGRESS
    description: str = ""
    drift_status: DriftStatus = DriftStatus.DRIFTING
    task_id: str = ""
    step_id: Optional[str] = None
    contract_id: str = ""
    evidence: List[str] = field(default_factory=list)  # Evidence IDs
    metadata: Dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    acknowledged: bool = False
    resolved: bool = False
    resolution: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "event_id": self.event_id,
            "trigger": self.trigger.value,
            "description": self.description,
            "drift_status": self.drift_status.value,
            "task_id": self.task_id,
            "step_id": self.step_id,
            "contract_id": self.contract_id,
            "evidence": self.evidence,
            "metadata": self.metadata,
            "timestamp": self.timestamp.isoformat(),
            "acknowledged": self.acknowledged,
            "resolved": self.resolved,
            "resolution": self.resolution,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "StagnationEvent":
        return cls(
            event_id=data.get("event_id", str(uuid.uuid4())),
            trigger=StagnationTrigger(data.get("trigger", "no_verified_progress")),
            description=data.get("description", ""),
            drift_status=DriftStatus(data.get("drift_status", "drifting")),
            task_id=data.get("task_id", ""),
            step_id=data.get("step_id"),
            contract_id=data.get("contract_id", ""),
            evidence=data.get("evidence", []),
            metadata=data.get("metadata", {}),
            timestamp=datetime.fromisoformat(data["timestamp"]) if data.get("timestamp") else datetime.now(timezone.utc).replace(tzinfo=None),
            acknowledged=data.get("acknowledged", False),
            resolved=data.get("resolved", False),
            resolution=data.get("resolution", ""),
        )


@dataclass
class Checkpoint:
    """Durable checkpoint capturing drift state for recovery."""

    checkpoint_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    task_id: str = ""
    contract_id: str = ""
    verified_progress: float = 0.0
    activity_progress: float = 0.0
    drift_status: DriftStatus = DriftStatus.ALIGNED
    stagnation_events: List[str] = field(default_factory=list)  # Event IDs
    budget_consumed: Dict[str, Any] = field(default_factory=dict)
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    def to_dict(self) -> Dict[str, Any]:
        return {
            "checkpoint_id": self.checkpoint_id,
            "task_id": self.task_id,
            "contract_id": self.contract_id,
            "verified_progress": self.verified_progress,
            "activity_progress": self.activity_progress,
            "drift_status": self.drift_status.value,
            "stagnation_events": self.stagnation_events,
            "budget_consumed": self.budget_consumed,
            "timestamp": self.timestamp.isoformat(),
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "Checkpoint":
        return cls(
            checkpoint_id=data.get("checkpoint_id", str(uuid.uuid4())),
            task_id=data.get("task_id", ""),
            contract_id=data.get("contract_id", ""),
            verified_progress=data.get("verified_progress", 0.0),
            activity_progress=data.get("activity_progress", 0.0),
            drift_status=DriftStatus(data.get("drift_status", "aligned")),
            stagnation_events=data.get("stagnation_events", []),
            budget_consumed=data.get("budget_consumed", {}),
            timestamp=datetime.fromisoformat(data["timestamp"]) if data.get("timestamp") else datetime.now(timezone.utc).replace(tzinfo=None),
        )


class DriftDetector:
    """
    Detects goal drift and stagnation by comparing actual outcomes to the goal contract.

    Key principle: Activity completion != Verified progress.
    Drift history is durable and survives restarts, model changes, and delegation.
    """

    def __init__(self, contract: GoalContract, task: Task):
        self.contract = contract
        self.task = task
        self.events: List[StagnationEvent] = []
        self.checkpoints: List[Checkpoint] = []

    def evaluate_after_step(self, step: TaskStep, step_evidence: List[str]) -> List[StagnationEvent]:
        """Evaluate drift after a step completes. Returns any new stagnation events."""

        new_events = []

        # 1. Check for verified progress toward success criteria
        verified_progress = self.contract.compute_verified_progress()
        activity_progress = self.task.progress

        # 2. Detect goal substitution (activity progressing but verified progress not)
        if activity_progress > verified_progress + 0.2:  # 20% gap threshold
            event = StagnationEvent(
                trigger=StagnationTrigger.GOAL_SUBSTITUTION,
                description=f"Activity progress ({activity_progress:.0%}) significantly exceeds verified progress ({verified_progress:.0%})",
                drift_status=DriftStatus.DRIFTING,
                task_id=self.task.task_id,
                step_id=step.action,
                contract_id=self.contract.contract_id,
                evidence=step_evidence,
                metadata={
                    "activity_progress": activity_progress,
                    "verified_progress": verified_progress,
                    "gap": activity_progress - verified_progress,
                },
            )
            new_events.append(event)

        # 3. Detect repeated failures without progress
        recent_failures = sum(
            1 for s in self.task.steps[-5:]
            if s.status == TaskStepStatus.FAILED
        )
        if recent_failures >= 3:
            event = StagnationEvent(
                trigger=StagnationTrigger.REPEATED_FAILURES,
                description=f"{recent_failures} recent step failures without verified progress",
                drift_status=DriftStatus.DRIFTING,
                task_id=self.task.task_id,
                step_id=step.action,
                contract_id=self.contract.contract_id,
                evidence=step_evidence,
            )
            new_events.append(event)

        # 4. Check budget exhaustion
        if self.contract.budget.is_exhausted():
            event = StagnationEvent(
                trigger=StagnationTrigger.BUDGET_EXHAUSTED,
                description="Authorized resource budget exhausted",
                drift_status=DriftStatus.REQUIRES_DECISION,
                task_id=self.task.task_id,
                step_id=step.action,
                contract_id=self.contract.contract_id,
                evidence=step_evidence,
                metadata=self.contract.budget.to_dict(),
            )
            new_events.append(event)

        # 5. Check exploration budget
        if self.contract.budget.exploration_budget_exhausted():
            event = StagnationEvent(
                trigger=StagnationTrigger.EXPLORATION_EXCEEDED,
                description="Exploration budget exceeded — work diverging from success criteria",
                drift_status=DriftStatus.DRIFTING,
                task_id=self.task.task_id,
                step_id=step.action,
                contract_id=self.contract.contract_id,
                evidence=step_evidence,
            )
            new_events.append(event)

        # 6. Check decision boundaries
        for boundary in self.contract.decision_boundaries:
            if not boundary.authorized:
                # Check if recent work triggers this boundary
                if self._boundary_triggered(boundary, step):
                    event = StagnationEvent(
                        trigger=StagnationTrigger.DECISION_BOUNDARY,
                        description=f"Decision boundary triggered: {boundary.description}",
                        drift_status=DriftStatus.REQUIRES_DECISION,
                        task_id=self.task.task_id,
                        step_id=step.action,
                        contract_id=self.contract.contract_id,
                        evidence=step_evidence,
                        metadata={"boundary_id": boundary.id, "boundary_trigger": boundary.trigger},
                    )
                    new_events.append(event)

        # 7. Check for evidence gap (steps completing but no evidence for success criteria)
        if step.status == TaskStepStatus.COMPLETED and step_evidence:
            if not self._evidence_advances_criteria(step_evidence):
                event = StagnationEvent(
                    trigger=StagnationTrigger.EVIDENCE_GAP,
                    description=f"Step '{step.action}' completed but produced no evidence advancing success criteria",
                    drift_status=DriftStatus.EXPLORATORY,
                    task_id=self.task.task_id,
                    step_id=step.action,
                    contract_id=self.contract.contract_id,
                    evidence=step_evidence,
                )
                new_events.append(event)

        # Persist events
        self.events.extend(new_events)

        return new_events

    def _boundary_triggered(self, boundary: Any, step: TaskStep) -> bool:
        """Check if a decision boundary condition is met."""
        trigger = boundary.trigger.lower()
        step_desc = step.description.lower()
        step_action = step.action.lower()

        # Simple trigger matching — can be extended
        trigger_keywords = trigger.split()
        return any(kw in step_desc or kw in step_action for kw in trigger_keywords)

    def _evidence_advances_criteria(self, evidence_ids: List[str]) -> bool:
        """Check if evidence links to any unsatisfied success criterion."""
        # This would integrate with evidence_graph to trace evidence to criteria
        # For now, return True if there's any evidence
        return len(evidence_ids) > 0

    def create_checkpoint(self) -> Checkpoint:
        """Create a durable checkpoint of current drift state."""

        checkpoint = Checkpoint(
            task_id=self.task.task_id,
            contract_id=self.contract.contract_id,
            verified_progress=self.contract.compute_verified_progress(),
            activity_progress=self.task.progress,
            drift_status=self._assess_current_drift(),
            stagnation_events=[e.event_id for e in self.events],
            budget_consumed=self.contract.budget.to_dict(),
        )

        self.checkpoints.append(checkpoint)
        return checkpoint

    def _assess_current_drift(self) -> DriftStatus:
        """Assess current drift status from recent events."""

        if not self.events:
            return DriftStatus.ALIGNED

        recent = self.events[-10:]
        requires_decision = any(e.drift_status == DriftStatus.REQUIRES_DECISION for e in recent)
        drifting = any(e.drift_status == DriftStatus.DRIFTING for e in recent)

        if requires_decision:
            return DriftStatus.REQUIRES_DECISION
        if drifting:
            return DriftStatus.DRIFTING

        # Check if mostly exploratory
        exploratory = sum(1 for e in recent if e.drift_status == DriftStatus.EXPLORATORY)
        if exploratory > len(recent) * 0.5:
            return DriftStatus.EXPLORATORY

        return DriftStatus.ALIGNED

    def get_unresolved_events(self) -> List[StagnationEvent]:
        return [e for e in self.events if not e.resolved]

    def acknowledge_event(self, event_id: str) -> bool:
        for e in self.events:
            if e.event_id == event_id:
                e.acknowledged = True
                return True
        return False

    def resolve_event(self, event_id: str, resolution: str) -> bool:
        for e in self.events:
            if e.event_id == event_id:
                e.resolved = True
                e.resolution = resolution
                return True
        return False

    def get_drift_summary(self) -> Dict[str, Any]:
        return {
            "current_drift_status": self._assess_current_drift().value,
            "verified_progress": self.contract.compute_verified_progress(),
            "activity_progress": self.task.progress,
            "total_events": len(self.events),
            "unresolved_events": len(self.get_unresolved_events()),
            "recent_events": [e.to_dict() for e in self.events[-5:]],
            "budget": self.contract.budget.to_dict(),
            "checkpoints": [c.to_dict() for c in self.checkpoints[-3:]],
        }


class GoalIntegrityEnforcer:
    """
    High-level enforcer that integrates drift detection with the executive runtime.

    This is the main entry point for the Goal Alignment Governor.
    """

    def __init__(self, contract: GoalContract, task: Task):
        self.contract = contract
        self.task = task
        self.drift_detector = DriftDetector(contract, task)
        self.alignment_governor = None  # Set by runtime

    def before_step(self, step: TaskStep, alignment_check: Any) -> tuple[bool, str]:
        """
        Called before step execution. Returns (should_proceed, reason).
        """

        # Check if drift requires owner decision
        if self.drift_detector._assess_current_drift() == DriftStatus.REQUIRES_DECISION:
            unresolved = self.drift_detector.get_unresolved_events()
            if unresolved:
                return False, f"Goal drift requires owner decision: {unresolved[0].description}"

        # Check budget
        if self.contract.budget.is_exhausted():
            return False, "Resource budget exhausted — owner authorization required"

        return True, "Proceed"

    def after_step(self, step: TaskStep, step_evidence: List[str], success: bool) -> List[StagnationEvent]:
        """Called after step execution. Returns any new stagnation events."""

        # Update budget
        self.contract.budget.consumed_steps += 1

        # Evaluate drift
        events = self.drift_detector.evaluate_after_step(step, step_evidence)

        # Create checkpoint
        self.drift_detector.create_checkpoint()

        return events

    def get_status_for_owner(self) -> Dict[str, Any]:
        """Get a summary suitable for presenting to the owner."""

        drift_summary = self.drift_detector.get_drift_summary()

        return {
            "goal": self.contract.actual_objective,
            "verified_progress": drift_summary["verified_progress"],
            "activity_progress": drift_summary["activity_progress"],
            "drift_status": drift_summary["current_drift_status"],
            "requires_decision": drift_summary["current_drift_status"] == "requires_decision",
            "unresolved_events": drift_summary["unresolved_events"],
            "budget_remaining": self._budget_remaining(),
            "next_decision_boundary": self._next_boundary(),
        }

    def _budget_remaining(self) -> Dict[str, Any]:
        budget = self.contract.budget
        return {
            "time": max(0, (budget.max_time_seconds or 0) - budget.consumed_time_seconds) if budget.max_time_seconds else None,
            "tokens": max(0, (budget.max_tokens or 0) - budget.consumed_tokens) if budget.max_tokens else None,
            "cost": max(0, (budget.max_cost_usd or 0) - budget.consumed_cost_usd) if budget.max_cost_usd else None,
            "steps": max(0, (budget.max_steps or 0) - budget.consumed_steps) if budget.max_steps else None,
        }

    def _next_boundary(self) -> Optional[Dict[str, Any]]:
        for b in self.contract.decision_boundaries:
            if not b.authorized:
                return b.to_dict()
        return None