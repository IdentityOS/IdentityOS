"""
alignment.py — Goal Alignment Governor.

Enforces Goal Integrity by requiring every substantial action to justify its
contribution to the authorized objective, and validating whether the expected
evidence was actually obtained after execution.

This is the runtime component that prevents substitution of activity for progress.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

from core.executive.goal_contract import (
    GoalContract,
    SuccessCriterion,
    DriftStatus,
    AlignmentVerdict,
)


class AlignmentPhase(str, Enum):
    """When the alignment check occurs."""

    PRE_ACTION = "pre_action"
    POST_ACTION = "post_action"
    PERIODIC = "periodic"


@dataclass
class ExpectedOutcome:
    """What the action is expected to produce toward the goal."""

    criterion_id: str  # Which success criterion this advances
    expected_evidence: str  # What evidence should be produced
    measurement: str  # How to verify (e.g., "test passes", "file created", "API returns X")
    confidence: float = 0.8  # Estimated likelihood of success


@dataclass
class ActualOutcome:
    """What actually happened after execution."""

    criterion_id: str
    evidence_obtained: List[str] = field(default_factory=list)  # Evidence IDs
    measurement_result: str = ""  # Actual measurement
    success: bool = False
    detail: str = ""
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None))


@dataclass
class AlignmentCheck:
    """
    A single alignment evaluation for an action.

    Pre-action: Justifies why this action should be taken.
    Post-action: Validates whether the action actually advanced the goal.
    """

    check_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    phase: AlignmentPhase = AlignmentPhase.PRE_ACTION
    action_id: str = ""  # TaskStep.action or similar
    action_description: str = ""
    goal_contract_id: str = ""

    # Pre-action fields
    why_this_action: str = ""  # Which goal/acceptance criterion
    expected_outcomes: List[ExpectedOutcome] = field(default_factory=list)
    estimated_cost: Dict[str, Any] = field(default_factory=dict)  # time, tokens, etc.
    failure_plan: str = ""  # What to do if this fails

    # Post-action fields
    actual_outcomes: List[ActualOutcome] = field(default_factory=list)
    verdict: Optional[AlignmentVerdict] = None
    drift_status: DriftStatus = DriftStatus.ALIGNED
    rationale: str = ""

    # Metadata
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc).replace(tzinfo=None))
    completed_at: Optional[datetime] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "check_id": self.check_id,
            "phase": self.phase.value,
            "action_id": self.action_id,
            "action_description": self.action_description,
            "goal_contract_id": self.goal_contract_id,
            "why_this_action": self.why_this_action,
            "expected_outcomes": [
                {
                    "criterion_id": o.criterion_id,
                    "expected_evidence": o.expected_evidence,
                    "measurement": o.measurement,
                    "confidence": o.confidence,
                }
                for o in self.expected_outcomes
            ],
            "estimated_cost": self.estimated_cost,
            "failure_plan": self.failure_plan,
            "actual_outcomes": [
                {
                    "criterion_id": o.criterion_id,
                    "evidence_obtained": o.evidence_obtained,
                    "measurement_result": o.measurement_result,
                    "success": o.success,
                    "detail": o.detail,
                    "timestamp": o.timestamp.isoformat(),
                }
                for o in self.actual_outcomes
            ],
            "verdict": self.verdict.value if self.verdict else None,
            "drift_status": self.drift_status.value,
            "rationale": self.rationale,
            "created_at": self.created_at.isoformat(),
            "completed_at": self.completed_at.isoformat() if self.completed_at else None,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AlignmentCheck":
        check = cls(
            check_id=data.get("check_id", str(uuid.uuid4())),
            phase=AlignmentPhase(data.get("phase", "pre_action")),
            action_id=data.get("action_id", ""),
            action_description=data.get("action_description", ""),
            goal_contract_id=data.get("goal_contract_id", ""),
            why_this_action=data.get("why_this_action", ""),
            expected_outcomes=[
                ExpectedOutcome(**o) for o in data.get("expected_outcomes", [])
            ],
            estimated_cost=data.get("estimated_cost", {}),
            failure_plan=data.get("failure_plan", ""),
            actual_outcomes=[
                ActualOutcome(
                    criterion_id=o["criterion_id"],
                    evidence_obtained=o.get("evidence_obtained", []),
                    measurement_result=o.get("measurement_result", ""),
                    success=o.get("success", False),
                    detail=o.get("detail", ""),
                    timestamp=datetime.fromisoformat(o["timestamp"]) if o.get("timestamp") else datetime.now(timezone.utc).replace(tzinfo=None),
                )
                for o in data.get("actual_outcomes", [])
            ],
            verdict=AlignmentVerdict(data["verdict"]) if data.get("verdict") else None,
            drift_status=DriftStatus(data.get("drift_status", "aligned")),
            rationale=data.get("rationale", ""),
            created_at=datetime.fromisoformat(data["created_at"]) if data.get("created_at") else datetime.now(timezone.utc).replace(tzinfo=None),
            completed_at=datetime.fromisoformat(data["completed_at"]) if data.get("completed_at") else None,
        )
        return check


class AlignmentGovernor:
    """
    The Goal Alignment Governor — enforces Goal Integrity at the execution layer.

    Before every substantial action: requires explicit alignment justification.
    After every substantial action: validates actual outcomes against expectations.
    Periodically: evaluates drift status and escalates when needed.
    """

    def __init__(self, contract: GoalContract):
        self.contract = contract
        self.checks: List[AlignmentCheck] = []
        self._drift_history: List[DriftStatus] = []

    def pre_action_check(
        self,
        action_id: str,
        action_description: str,
        why_this_action: str,
        expected_outcomes: List[ExpectedOutcome],
        estimated_cost: Dict[str, Any],
        failure_plan: str,
    ) -> AlignmentCheck:
        """Evaluate whether a proposed action aligns with the goal contract."""

        check = AlignmentCheck(
            phase=AlignmentPhase.PRE_ACTION,
            action_id=action_id,
            action_description=action_description,
            goal_contract_id=self.contract.contract_id,
            why_this_action=why_this_action,
            expected_outcomes=expected_outcomes,
            estimated_cost=estimated_cost,
            failure_plan=failure_plan,
        )

        # Evaluate alignment
        verdict, drift_status, rationale = self._evaluate_alignment(check)
        check.verdict = verdict
        check.drift_status = drift_status
        check.rationale = rationale

        self.checks.append(check)
        return check

    def post_action_check(
        self,
        action_id: str,
        action_description: str,
        actual_outcomes: List[ActualOutcome],
    ) -> AlignmentCheck:
        """Validate whether an executed action produced the expected evidence."""

        # Find the pre-action check for this action
        pre_check = next(
            (c for c in self.checks if c.action_id == action_id and c.phase == AlignmentPhase.PRE_ACTION),
            None,
        )

        check = AlignmentCheck(
            phase=AlignmentPhase.POST_ACTION,
            action_id=action_id,
            action_description=action_description,
            goal_contract_id=self.contract.contract_id,
            actual_outcomes=actual_outcomes,
        )

        if pre_check:
            check.why_this_action = pre_check.why_this_action
            check.expected_outcomes = pre_check.expected_outcomes
            check.estimated_cost = pre_check.estimated_cost
            check.failure_plan = pre_check.failure_plan

        # Evaluate whether outcomes match expectations
        verdict, drift_status, rationale = self._evaluate_outcomes(check, pre_check)
        check.verdict = verdict
        check.drift_status = drift_status
        check.rationale = rationale
        check.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)

        self.checks.append(check)
        self._drift_history.append(drift_status)

        return check

    def periodic_check(self) -> AlignmentCheck:
        """Periodic drift assessment based on accumulated history."""

        check = AlignmentCheck(
            phase=AlignmentPhase.PERIODIC,
            action_id="periodic_review",
            action_description="Periodic goal alignment review",
            goal_contract_id=self.contract.contract_id,
        )

        drift_status = self._assess_drift()
        verdict = self._drift_to_verdict(drift_status)
        rationale = self._drift_rationale(drift_status)

        check.drift_status = drift_status
        check.verdict = verdict
        check.rationale = rationale
        check.completed_at = datetime.now(timezone.utc).replace(tzinfo=None)

        self.checks.append(check)
        self._drift_history.append(drift_status)

        return check

    def _evaluate_alignment(self, check: AlignmentCheck) -> tuple[AlignmentVerdict, DriftStatus, str]:
        """Evaluate pre-action alignment."""

        # Check if action targets a defined success criterion
        targeted_criteria = {o.criterion_id for o in check.expected_outcomes}
        valid_criteria = {c.id for c in self.contract.success_criteria}

        if not targeted_criteria.issubset(valid_criteria):
            # Action doesn't target any success criterion
            return (
                AlignmentVerdict.REPLAN,
                DriftStatus.DRIFTING,
                f"Action targets criteria {targeted_criteria - valid_criteria} not in contract",
            )

        # Check resource budget
        if self.contract.budget.is_exhausted():
            return (
                AlignmentVerdict.ESCALATE,
                DriftStatus.REQUIRES_DECISION,
                "Resource budget exhausted — requires owner authorization to continue",
            )

        # Check exploration budget
        exploration_actions = sum(
            1 for c in self.checks
            if c.phase == AlignmentPhase.POST_ACTION and c.drift_status == DriftStatus.EXPLORATORY
        )
        total_actions = sum(1 for c in self.checks if c.phase == AlignmentPhase.POST_ACTION)
        if total_actions > 0 and exploration_actions / total_actions > self.contract.exploration_budget_ratio:
            return (
                AlignmentVerdict.REPLAN,
                DriftStatus.DRIFTING,
                f"Exploration ratio exceeded ({exploration_actions}/{total_actions})",
            )

        # Check decision boundaries
        for boundary in self.contract.decision_boundaries:
            if boundary.trigger in check.why_this_action and not boundary.authorized:
                return (
                    AlignmentVerdict.ESCALATE,
                    DriftStatus.REQUIRES_DECISION,
                    f"Decision boundary triggered: {boundary.description}",
                )

        return (
            AlignmentVerdict.PROCEED,
            DriftStatus.ALIGNED,
            "Action targets valid success criteria within budget",
        )

    def _evaluate_outcomes(
        self,
        check: AlignmentCheck,
        pre_check: Optional[AlignmentCheck],
    ) -> tuple[AlignmentVerdict, DriftStatus, str]:
        """Evaluate post-action outcomes against expectations."""

        if not pre_check or not pre_check.expected_outcomes:
            return (
                AlignmentVerdict.PROCEED_WITH_CAUTION,
                DriftStatus.EXPLORATORY,
                "No pre-action expectations to validate against",
            )

        # Match actual outcomes to expected
        expected_by_criterion = {o.criterion_id: o for o in pre_check.expected_outcomes}
        actual_by_criterion = {o.criterion_id: o for o in check.actual_outcomes}

        all_success = True
        any_success = False

        for criterion_id, expected in expected_by_criterion.items():
            actual = actual_by_criterion.get(criterion_id)
            if actual and actual.success:
                any_success = True
                # Verify evidence actually supports the criterion
                if not actual.evidence_obtained:
                    all_success = False
            else:
                all_success = False

        if all_success and any_success:
            return (
                AlignmentVerdict.PROCEED,
                DriftStatus.ALIGNED,
                "All expected outcomes achieved with evidence",
            )
        elif any_success:
            return (
                AlignmentVerdict.PROCEED_WITH_CAUTION,
                DriftStatus.EXPLORATORY,
                "Partial progress — some expected outcomes achieved",
            )
        else:
            # Check if this is explicitly exploratory
            if pre_check.drift_status == DriftStatus.EXPLORATORY:
                return (
                    AlignmentVerdict.PROCEED_WITH_CAUTION,
                    DriftStatus.EXPLORATORY,
                    "Exploratory action — no direct progress expected yet",
                )
            return (
                AlignmentVerdict.REPLAN,
                DriftStatus.DRIFTING,
                "Action produced no evidence toward any success criterion",
            )

    def _assess_drift(self) -> DriftStatus:
        """Assess overall drift from recent alignment checks."""

        recent_checks = [c for c in self.checks if c.phase == AlignmentPhase.POST_ACTION][-10:]

        if not recent_checks:
            return DriftStatus.ALIGNED

        drifting_count = sum(1 for c in recent_checks if c.drift_status == DriftStatus.DRIFTING)
        exploratory_count = sum(1 for c in recent_checks if c.drift_status == DriftStatus.EXPLORATORY)
        requires_decision_count = sum(1 for c in recent_checks if c.drift_status == DriftStatus.REQUIRES_DECISION)

        if requires_decision_count > 0:
            return DriftStatus.REQUIRES_DECISION

        if drifting_count >= 3:
            return DriftStatus.DRIFTING

        if drifting_count >= 1 or exploratory_count > len(recent_checks) * 0.5:
            return DriftStatus.EXPLORATORY

        return DriftStatus.ALIGNED

    def _drift_to_verdict(self, drift: DriftStatus) -> AlignmentVerdict:
        mapping = {
            DriftStatus.ALIGNED: AlignmentVerdict.PROCEED,
            DriftStatus.EXPLORATORY: AlignmentVerdict.PROCEED_WITH_CAUTION,
            DriftStatus.DRIFTING: AlignmentVerdict.REPLAN,
            DriftStatus.REQUIRES_DECISION: AlignmentVerdict.ESCALATE,
        }
        return mapping[drift]

    def _drift_rationale(self, drift: DriftStatus) -> str:
        rationales = {
            DriftStatus.ALIGNED: "Recent actions consistently advance success criteria",
            DriftStatus.EXPLORATORY: "Recent work is exploratory — testing hypotheses within budget",
            DriftStatus.DRIFTING: "Repeated actions producing no verified progress toward success criteria",
            DriftStatus.REQUIRES_DECISION: "Decision boundary triggered or budget exhausted — owner decision required",
        }
        return rationales[drift]

    def get_recent_drift_status(self, limit: int = 5) -> List[DriftStatus]:
        return self._drift_history[-limit:]

    def is_drifting(self) -> bool:
        return self._assess_drift() in (DriftStatus.DRIFTING, DriftStatus.REQUIRES_DECISION)

    def requires_owner_decision(self) -> bool:
        return self._assess_drift() == DriftStatus.REQUIRES_DECISION