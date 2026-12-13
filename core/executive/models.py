"""
models.py — Executive Runtime data model.

A persistent, generic task engine for identities. Every long-running goal
becomes a ``Task`` that survives conversation turns and is always in one of
the canonical statuses defined by the executive state machine.

This module contains only data structures — no execution logic.
"""

from __future__ import annotations

import enum
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

from core.executive.goal_contract import DriftStatus, GoalContract


class TaskStatus(str, enum.Enum):
    """Canonical task lifecycle states.

    Valid transitions (see :mod:`core.executive.state`):
      QUEUED -> RUNNING
      RUNNING -> BLOCKED
      BLOCKED -> RUNNING
      RUNNING -> COMPLETED
      RUNNING -> FAILED
      QUEUED/RUNNING/BLOCKED -> CANCELLED
    """

    QUEUED = "queued"
    RUNNING = "running"
    BLOCKED = "blocked"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


class TaskStepStatus(str, enum.Enum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    SKIPPED = "skipped"
    BLOCKED = "blocked"


class ReplayPolicy(str, enum.Enum):
    """How recovery handles a step interrupted after execution began.

    ``RETRY`` is reserved for read-only or idempotent handlers. ``BLOCK`` is
    the safe default for work whose external outcome cannot be established
    from the task store after a process crash.
    """

    RETRY = "retry"
    BLOCK = "block"


@dataclass
class Evidence:
    """A single verifiable fact produced while executing a step."""

    step: str
    label: str
    detail: str
    success: bool
    timestamp: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    data: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "step": self.step,
            "label": self.label,
            "detail": self.detail,
            "success": self.success,
            "timestamp": self.timestamp,
            "data": self.data,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Evidence":
        return cls(
            step=raw.get("step", ""),
            label=raw.get("label", ""),
            detail=raw.get("detail", ""),
            success=raw.get("success", False),
            timestamp=raw.get("timestamp", ""),
            data=raw.get("data", {}),
        )


@dataclass
class TaskStep:
    """One unit of executable work within a task."""

    action: str
    description: str
    params: dict = field(default_factory=dict)
    # Stable identifier for data flow and acceptance criteria. ``action``
    # remains the executor handler name and may repeat across steps.
    step_id: str = ""
    status: TaskStepStatus = TaskStepStatus.PENDING
    retry_count: int = 0
    max_retries: int = 2
    evidence: list = field(default_factory=list)  # list[Evidence]
    result: dict = field(default_factory=dict)
    error: Optional[str] = None
    # Conditional guard: skip when the named prior step's result has `key` truthy.
    run_unless_step: Optional[str] = None
    run_unless_key: Optional[str] = None
    # Continue only if the named prior step's result has `key` falsy.
    run_if_step: Optional[str] = None
    run_if_key: Optional[str] = None
    replay_policy: Optional[ReplayPolicy] = None
    execution_attempts: list = field(default_factory=list)

    # Goal Integrity fields
    alignment_check_id: Optional[str] = None  # Links to AlignmentCheck
    expected_outcomes: list = field(default_factory=list)  # ExpectedOutcome list
    actual_outcomes: list = field(default_factory=list)  # ActualOutcome list
    drift_status: DriftStatus = DriftStatus.ALIGNED
    verified_progress_contribution: float = 0.0  # How much this step advanced verified progress

    def to_dict(self) -> dict:
        return {
            "action": self.action,
            "description": self.description,
            "params": self.params,
            "step_id": self.step_id or self.action,
            "status": self.status.value,
            "retry_count": self.retry_count,
            "max_retries": self.max_retries,
            "evidence": [e.to_dict() for e in self.evidence],
            "result": self.result,
            "error": self.error,
            "run_unless_step": self.run_unless_step,
            "run_unless_key": self.run_unless_key,
            "run_if_step": self.run_if_step,
            "run_if_key": self.run_if_key,
            "replay_policy": self.replay_policy.value if self.replay_policy else None,
            "execution_attempts": self.execution_attempts,
            "alignment_check_id": self.alignment_check_id,
            "expected_outcomes": self.expected_outcomes,
            "actual_outcomes": self.actual_outcomes,
            "drift_status": self.drift_status.value,
            "verified_progress_contribution": self.verified_progress_contribution,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "TaskStep":
        return cls(
            action=raw.get("action", ""),
            description=raw.get("description", ""),
            params=raw.get("params", {}),
            step_id=str(raw.get("step_id") or raw.get("action") or ""),
            status=TaskStepStatus(raw.get("status", TaskStepStatus.PENDING.value)),
            retry_count=raw.get("retry_count", 0),
            max_retries=raw.get("max_retries", 2),
            evidence=[Evidence.from_dict(e) for e in raw.get("evidence", [])],
            result=raw.get("result", {}),
            error=raw.get("error"),
            run_unless_step=raw.get("run_unless_step"),
            run_unless_key=raw.get("run_unless_key"),
            run_if_step=raw.get("run_if_step"),
            run_if_key=raw.get("run_if_key"),
            replay_policy=(
                ReplayPolicy(raw["replay_policy"])
                if raw.get("replay_policy")
                else None
            ),
            execution_attempts=raw.get("execution_attempts", []),
            alignment_check_id=raw.get("alignment_check_id"),
            expected_outcomes=raw.get("expected_outcomes", []),
            actual_outcomes=raw.get("actual_outcomes", []),
            drift_status=DriftStatus(raw.get("drift_status", "aligned")),
            verified_progress_contribution=raw.get("verified_progress_contribution", 0.0),
        )


@dataclass
class Task:
    """A persistent unit of work owned by the executive."""

    task_id: str
    goal: str
    identity_id: str
    created_at: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    status: TaskStatus = TaskStatus.QUEUED
    priority: int = 0
    capability_id: Optional[str] = None
    original_request: Optional[str] = None
    steps: list = field(default_factory=list)  # list[TaskStep]
    retry_count: int = 0
    max_retries: int = 1
    evidence: list = field(default_factory=list)  # list[Evidence]
    current_step: Optional[str] = None
    last_updated: str = field(default_factory=lambda: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()))
    completion_result: Optional[dict] = None
    error: Optional[str] = None
    # Durable execution contract. These fields are optional for backward
    # compatibility with existing tasks; principal-directed work always sets
    # acceptance and origin. Times are Unix seconds in UTC, never naive local
    # timestamps. ``trigger`` distinguishes registration from execution.
    acceptance: list[dict] = field(default_factory=list)
    origin: dict = field(default_factory=dict)
    context: dict = field(default_factory=dict)
    trigger: dict = field(default_factory=dict)
    not_before: Optional[float] = None
    deadline: Optional[float] = None
    idempotency_key: str = ""
    # Checkpoint data — set at every step boundary so interruption recovery
    # can resume exactly from the last completed step.
    checkpoint: dict = field(default_factory=dict)

    # Goal Integrity fields
    contract_id: Optional[str] = None  # Links to GoalContract
    verified_progress: float = 0.0  # Contract-based verified progress (0.0 to 1.0)
    drift_status: DriftStatus = DriftStatus.ALIGNED
    alignment_checks: list = field(default_factory=list)  # AlignmentCheck IDs
    stagnation_events: list = field(default_factory=list)  # StagnationEvent IDs
    last_drift_check: Optional[str] = None

    # ── Helpers ──────────────────────────────────────────────────────

    @property
    def progress(self) -> float:
        if not self.steps:
            return 0.0
        completed = sum(1 for s in self.steps if s.status in (TaskStepStatus.COMPLETED, TaskStepStatus.SKIPPED))
        return round(completed / len(self.steps), 4)

    @property
    def completed_steps(self) -> list[TaskStep]:
        return [s for s in self.steps if s.status == TaskStepStatus.COMPLETED]

    @property
    def remaining_steps(self) -> list[TaskStep]:
        return [s for s in self.steps if s.status in (TaskStepStatus.PENDING, TaskStepStatus.RUNNING, TaskStepStatus.BLOCKED)]

    @property
    def failed_steps(self) -> list[TaskStep]:
        return [s for s in self.steps if s.status == TaskStepStatus.FAILED]

    def step_by_id(self, step_id: str) -> Optional[TaskStep]:
        for s in self.steps:
            if s.step_id == step_id or (not s.step_id and s.action == step_id):
                return s
        # Legacy plans addressed steps by action. Preserve that lookup only
        # when the new stable id did not match anything.
        return next((s for s in self.steps if s.action == step_id), None)

    def to_dict(self) -> dict:
        return {
            "task_id": self.task_id,
            "goal": self.goal,
            "identity_id": self.identity_id,
            "created_at": self.created_at,
            "status": self.status.value,
            "priority": self.priority,
            "capability_id": self.capability_id,
            "original_request": self.original_request,
            "steps": [s.to_dict() for s in self.steps],
            "retry_count": self.retry_count,
            "max_retries": self.max_retries,
            "evidence": [e.to_dict() for e in self.evidence],
            "current_step": self.current_step,
            "progress": self.progress,
            "last_updated": self.last_updated,
            "completion_result": self.completion_result,
            "error": self.error,
            "acceptance": list(self.acceptance),
            "origin": dict(self.origin),
            "context": dict(self.context),
            "trigger": dict(self.trigger),
            "not_before": self.not_before,
            "deadline": self.deadline,
            "idempotency_key": self.idempotency_key,
            "checkpoint": self.checkpoint,
            "contract_id": self.contract_id,
            "verified_progress": self.verified_progress,
            "drift_status": self.drift_status.value,
            "alignment_checks": self.alignment_checks,
            "stagnation_events": self.stagnation_events,
            "last_drift_check": self.last_drift_check,
        }

    @classmethod
    def from_dict(cls, raw: dict) -> "Task":
        return cls(
            task_id=raw.get("task_id", str(uuid.uuid4())),
            goal=raw.get("goal", ""),
            identity_id=raw.get("identity_id", ""),
            created_at=raw.get("created_at", ""),
            status=TaskStatus(raw.get("status", TaskStatus.QUEUED.value)),
            priority=raw.get("priority", 0),
            capability_id=raw.get("capability_id"),
            original_request=raw.get("original_request"),
            steps=[TaskStep.from_dict(s) for s in raw.get("steps", [])],
            retry_count=raw.get("retry_count", 0),
            max_retries=raw.get("max_retries", 1),
            evidence=[Evidence.from_dict(e) for e in raw.get("evidence", [])],
            current_step=raw.get("current_step"),
            last_updated=raw.get("last_updated", ""),
            completion_result=raw.get("completion_result"),
            error=raw.get("error"),
            acceptance=list(raw.get("acceptance") or []),
            origin=dict(raw.get("origin") or {}),
            context=dict(raw.get("context") or {}),
            trigger=dict(raw.get("trigger") or {}),
            not_before=raw.get("not_before"),
            deadline=raw.get("deadline"),
            idempotency_key=str(raw.get("idempotency_key") or ""),
            checkpoint=raw.get("checkpoint", {}),
            contract_id=raw.get("contract_id"),
            verified_progress=raw.get("verified_progress", 0.0),
            drift_status=DriftStatus(raw.get("drift_status", "aligned")),
            alignment_checks=raw.get("alignment_checks", []),
            stagnation_events=raw.get("stagnation_events", []),
            last_drift_check=raw.get("last_drift_check"),
        )
