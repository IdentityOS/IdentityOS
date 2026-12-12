"""
goal_contract.py — Goal Integrity contracts.

An identity must never confuse activity, completed steps, generated artifacts,
or consumed resources with verified progress toward its owner's actual objective.

This module defines the GoalContract: an explicit agreement between the owner
and the identity about what constitutes success, what does not, and the
decision boundaries that require owner authorization.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional


class DriftStatus(str, Enum):
    """Runtime assessment of whether work is aligned with the goal contract."""

    ALIGNED = "aligned"
    EXPLORATORY = "exploratory"
    DRIFTING = "drifting"
    REQUIRES_DECISION = "requires_decision"


class AlignmentVerdict(str, Enum):
    """Result of an alignment check."""

    PROCEED = "proceed"
    PROCEED_WITH_CAUTION = "proceed_with_caution"
    REPLAN = "replan"
    ESCALATE = "escalate"
    STOP = "stop"


@dataclass
class SuccessCriterion:
    """A measurable, verifiable condition that must be met for goal success."""

    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    description: str = ""
    evidence_required: str = ""  # What independent evidence proves this criterion
    measurement: str = ""  # How to measure/verify (e.g., "golden_answer_lines >= 6")
    weight: float = 1.0  # Relative importance (sum should be ~1.0)
    satisfied: bool = False
    satisfied_at: Optional[datetime] = None
    evidence: List[str] = field(default_factory=list)  # Evidence IDs that satisfy this

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "description": self.description,
            "evidence_required": self.evidence_required,
            "measurement": self.measurement,
            "weight": self.weight,
            "satisfied": self.satisfied,
            "satisfied_at": self.satisfied_at.isoformat() if self.satisfied_at else None,
            "evidence": self.evidence,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SuccessCriterion":
        c = cls(
            id=data.get("id", str(uuid.uuid4())),
            description=data.get("description", ""),
            evidence_required=data.get("evidence_required", ""),
            measurement=data.get("measurement", ""),
            weight=data.get("weight", 1.0),
            satisfied=data.get("satisfied", False),
            evidence=data.get("evidence", []),
        )
        if data.get("satisfied_at"):
            c.satisfied_at = datetime.fromisoformat(data["satisfied_at"])
        return c


@dataclass
class NotSuccessCriterion:
    """Explicitly declared things that do NOT count as progress toward the goal."""

    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    description: str = ""
    reason: str = ""  # Why this doesn't count (e.g., "proxy metric", "vanity metric")
    examples: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "description": self.description,
            "reason": self.reason,
            "examples": self.examples,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "NotSuccessCriterion":
        return cls(
            id=data.get("id", str(uuid.uuid4())),
            description=data.get("description", ""),
            reason=data.get("reason", ""),
            examples=data.get("examples", []),
        )


@dataclass
class DecisionBoundary:
    """A condition that requires explicit owner authorization before proceeding."""

    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    trigger: str = ""  # What condition triggers this boundary
    description: str = ""  # What decision is needed
    options: List[str] = field(default_factory=list)  # Presented to owner
    authorized: bool = False
    authorized_at: Optional[datetime] = None
    chosen_option: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "trigger": self.trigger,
            "description": self.description,
            "options": self.options,
            "authorized": self.authorized,
            "authorized_at": self.authorized_at.isoformat() if self.authorized_at else None,
            "chosen_option": self.chosen_option,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "DecisionBoundary":
        b = cls(
            id=data.get("id", str(uuid.uuid4())),
            trigger=data.get("trigger", ""),
            description=data.get("description", ""),
            options=data.get("options", []),
            authorized=data.get("authorized", False),
            chosen_option=data.get("chosen_option"),
        )
        if data.get("authorized_at"):
            b.authorized_at = datetime.fromisoformat(data["authorized_at"])
        return b


@dataclass
class ResourceBudget:
    """Authorized resource limits for pursuing this goal."""

    max_time_seconds: Optional[int] = None
    max_tokens: Optional[int] = None
    max_cost_usd: Optional[float] = None
    max_steps: Optional[int] = None
    max_exploration_ratio: float = 0.3  # Max fraction of budget for exploration
    consumed_time_seconds: int = 0
    consumed_tokens: int = 0
    consumed_cost_usd: float = 0.0
    consumed_steps: int = 0

    def to_dict(self) -> Dict[str, Any]:
        return {
            "max_time_seconds": self.max_time_seconds,
            "max_tokens": self.max_tokens,
            "max_cost_usd": self.max_cost_usd,
            "max_steps": self.max_steps,
            "max_exploration_ratio": self.max_exploration_ratio,
            "consumed_time_seconds": self.consumed_time_seconds,
            "consumed_tokens": self.consumed_tokens,
            "consumed_cost_usd": self.consumed_cost_usd,
            "consumed_steps": self.consumed_steps,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ResourceBudget":
        return cls(
            max_time_seconds=data.get("max_time_seconds"),
            max_tokens=data.get("max_tokens"),
            max_cost_usd=data.get("max_cost_usd"),
            max_steps=data.get("max_steps"),
            max_exploration_ratio=data.get("max_exploration_ratio", 0.3),
            consumed_time_seconds=data.get("consumed_time_seconds", 0),
            consumed_tokens=data.get("consumed_tokens", 0),
            consumed_cost_usd=data.get("consumed_cost_usd", 0.0),
            consumed_steps=data.get("consumed_steps", 0),
        )

    def is_exhausted(self) -> bool:
        if self.max_time_seconds and self.consumed_time_seconds >= self.max_time_seconds:
            return True
        if self.max_tokens and self.consumed_tokens >= self.max_tokens:
            return True
        if self.max_cost_usd and self.consumed_cost_usd >= self.max_cost_usd:
            return True
        if self.max_steps and self.consumed_steps >= self.max_steps:
            return True
        return False

    def exploration_budget_exhausted(self) -> bool:
        if self.max_time_seconds:
            limit = self.max_time_seconds * self.max_exploration_ratio
            if self.consumed_time_seconds >= limit:
                return True
        if self.max_steps:
            limit = self.max_steps * self.max_exploration_ratio
            if self.consumed_steps >= limit:
                return True
        return False


@dataclass
class GoalContract:
    """
    Explicit contract between owner and identity defining the authorized objective.

    This is the foundation of Goal Integrity. Every substantial goal must have
    a contract that cannot be silently replaced or reinterpreted.
    """

    contract_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    goal_id: str = ""  # Links to the Goal this contract governs
    version: int = 1
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    updated_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None))

    # The actual objective — what the owner wants achieved
    actual_objective: str = ""

    # Measurable success criteria (ALL must be satisfied for completion)
    success_criteria: List[SuccessCriterion] = field(default_factory=list)

    # Explicitly declared non-success — prevents substitution of activity for progress
    not_success_criteria: List[NotSuccessCriterion] = field(default_factory=list)

    # Decision boundaries requiring owner authorization
    decision_boundaries: List[DecisionBoundary] = field(default_factory=list)

    # Authorized resource budget
    budget: ResourceBudget = field(default_factory=ResourceBudget)

    # Exploration allowance (explicitly budgeted discovery)
    exploration_hypothesis: str = ""
    exploration_budget_ratio: float = 0.2

    # Parent contract for delegation hierarchy
    parent_contract_id: Optional[str] = None

    # Immutable after creation — prevents goal substitution
    frozen: bool = False

    def add_success_criterion(self, description: str, evidence_required: str,
                              measurement: str, weight: float = 1.0) -> SuccessCriterion:
        if self.frozen:
            raise ValueError("Cannot modify frozen contract")
        c = SuccessCriterion(description=description, evidence_required=evidence_required,
                             measurement=measurement, weight=weight)
        self.success_criteria.append(c)
        self.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        return c

    def add_not_success_criterion(self, description: str, reason: str,
                                   examples: List[str]) -> NotSuccessCriterion:
        if self.frozen:
            raise ValueError("Cannot modify frozen contract")
        n = NotSuccessCriterion(description=description, reason=reason, examples=examples)
        self.not_success_criteria.append(n)
        self.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        return n

    def add_decision_boundary(self, trigger: str, description: str,
                               options: List[str]) -> DecisionBoundary:
        if self.frozen:
            raise ValueError("Cannot modify frozen contract")
        b = DecisionBoundary(trigger=trigger, description=description, options=options)
        self.decision_boundaries.append(b)
        self.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
        return b

    def authorize_boundary(self, boundary_id: str, chosen_option: str) -> bool:
        for b in self.decision_boundaries:
            if b.id == boundary_id:
                b.authorized = True
                b.authorized_at = datetime.now(timezone.utc).replace(tzinfo=None)
                b.chosen_option = chosen_option
                self.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
                return True
        return False

    def is_boundary_authorized(self, boundary_id: str) -> bool:
        for b in self.decision_boundaries:
            if b.id == boundary_id:
                return b.authorized
        return False

    def freeze(self) -> None:
        """Prevent further modifications to the contract."""
        self.frozen = True
        self.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)

    def compute_verified_progress(self) -> float:
        """Compute progress based ONLY on satisfied success criteria (not activity)."""
        if not self.success_criteria:
            return 0.0
        total_weight = sum(c.weight for c in self.success_criteria)
        if total_weight == 0:
            return 0.0
        satisfied_weight = sum(c.weight for c in self.success_criteria if c.satisfied)
        return round(satisfied_weight / total_weight, 4)

    def all_criteria_satisfied(self) -> bool:
        return all(c.satisfied for c in self.success_criteria)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "contract_id": self.contract_id,
            "goal_id": self.goal_id,
            "version": self.version,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
            "actual_objective": self.actual_objective,
            "success_criteria": [c.to_dict() for c in self.success_criteria],
            "not_success_criteria": [n.to_dict() for n in self.not_success_criteria],
            "decision_boundaries": [b.to_dict() for b in self.decision_boundaries],
            "budget": self.budget.to_dict(),
            "exploration_hypothesis": self.exploration_hypothesis,
            "exploration_budget_ratio": self.exploration_budget_ratio,
            "parent_contract_id": self.parent_contract_id,
            "frozen": self.frozen,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "GoalContract":
        contract = cls(
            contract_id=data.get("contract_id", str(uuid.uuid4())),
            goal_id=data.get("goal_id", ""),
            version=data.get("version", 1),
            created_at=datetime.fromisoformat(data["created_at"]) if data.get("created_at") else datetime.now(timezone.utc).replace(tzinfo=None),
            updated_at=datetime.fromisoformat(data["updated_at"]) if data.get("updated_at") else datetime.now(timezone.utc).replace(tzinfo=None),
            actual_objective=data.get("actual_objective", ""),
            success_criteria=[SuccessCriterion.from_dict(c) for c in data.get("success_criteria", [])],
            not_success_criteria=[NotSuccessCriterion.from_dict(n) for n in data.get("not_success_criteria", [])],
            decision_boundaries=[DecisionBoundary.from_dict(b) for b in data.get("decision_boundaries", [])],
            budget=ResourceBudget.from_dict(data.get("budget", {})),
            exploration_hypothesis=data.get("exploration_hypothesis", ""),
            exploration_budget_ratio=data.get("exploration_budget_ratio", 0.2),
            parent_contract_id=data.get("parent_contract_id"),
            frozen=data.get("frozen", False),
        )
        return contract