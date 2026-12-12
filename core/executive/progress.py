"""
progress.py — Real progress reporting.

Progress percentages and step lists come from the persisted task document,
never from the language model.  This is what makes "did you finish?" answers
truthful: the identity reads its actual executive state.

Goal Integrity: Separates activity completion (steps done) from verified
progress (success criteria satisfied with evidence).
"""

from __future__ import annotations

from typing import Optional

from core.executive.models import Evidence, Task, TaskStepStatus, TaskStatus


def compute_progress(task: Task) -> dict:
    """Return a structured progress snapshot for a task.

    Goal Integrity: Returns BOTH activity progress (steps completed) and
    verified progress (success criteria satisfied with evidence).
    """
    steps = task.steps
    completed = sum(1 for s in steps if s.status in (TaskStepStatus.COMPLETED, TaskStepStatus.SKIPPED))
    failed = sum(1 for s in steps if s.status == TaskStepStatus.FAILED)
    total = len(steps)
    activity_pct = round((completed / total * 100) if total else 0.0, 1)

    # Verified progress from goal contract (0.0 to 1.0)
    verified_progress = getattr(task, "verified_progress", 0.0)
    verified_pct = round(verified_progress * 100, 1)

    # Drift status
    drift_status = getattr(task, "drift_status", None)
    drift_status_str = drift_status.value if drift_status else "unknown"

    done = [
        {
            "step": s.description,
            "status": "completed" if s.status == TaskStepStatus.COMPLETED else "skipped",
            "evidence": [e.label for e in s.evidence if e.success],
            "verified_contribution": getattr(s, "verified_progress_contribution", 0.0),
        }
        for s in steps
        if s.status in (TaskStepStatus.COMPLETED, TaskStepStatus.SKIPPED)
    ]
    current = next(
        ({"step": s.description, "action": s.action} for s in steps
         if s.status == TaskStepStatus.RUNNING),
        None,
    )
    if current is None and task.status == TaskStatus.RUNNING:
        # Determine the next step to run
        nxt = next((s for s in steps if s.status == TaskStepStatus.PENDING), None)
        if nxt is not None:
            current = {"step": nxt.description, "action": nxt.action}
    remaining = [
        s.description for s in steps
        if s.status in (TaskStepStatus.PENDING, TaskStepStatus.BLOCKED)
    ]
    if current is not None:
        remaining = [r for r in remaining if r != current["step"]]

    # Progress gap analysis
    progress_gap = round(activity_pct - verified_pct, 1)

    return {
        "task_id": task.task_id,
        "goal": task.goal,
        "status": task.status.value,
        # Activity progress (steps completed)
        "activity_progress_percent": activity_pct,
        # Backward-compatible alias used by principal/task summaries.
        "progress_percent": activity_pct,
        # Verified progress (success criteria satisfied)
        "verified_progress_percent": verified_pct,
        # Gap between activity and verified progress
        "progress_gap_percent": progress_gap,
        # Drift status
        "drift_status": drift_status_str,
        "current_step": current["step"] if current else None,
        "completed_steps": done,
        "remaining_steps": remaining,
        "failed_steps": failed,
        "total_steps": total,
        "last_updated": task.last_updated,
        "evidence": [e.label for e in task.evidence],
        # Stagnation events
        "stagnation_events": getattr(task, "stagnation_events", []),
        "last_drift_check": getattr(task, "last_drift_check", None),
    }


def render_progress_block(task: Task) -> str:
    """Render the progress snapshot as a human-readable block.

    Goal Integrity: Shows both activity progress and verified progress.
    """
    snap = compute_progress(task)
    lines = [
        f"Current Task: {snap['goal']}",
        f"Status: {snap['status']} (Activity: {snap['activity_progress_percent']:.0f}%, Verified: {snap['verified_progress_percent']:.0f}%)",
    ]

    # Show progress gap warning
    if snap["progress_gap_percent"] > 20:
        lines.append(f"⚠ PROGRESS GAP: Activity exceeds verified progress by {snap['progress_gap_percent']:.0f}%")
    elif snap["progress_gap_percent"] > 10:
        lines.append(f"⚠ Progress gap: Activity exceeds verified by {snap['progress_gap_percent']:.0f}%")

    # Show drift status
    drift = snap["drift_status"]
    if drift == "drifting":
        lines.append("🔴 DRIFTING: Work not advancing success criteria")
    elif drift == "requires_decision":
        lines.append("🔴 REQUIRES DECISION: Owner authorization needed")
    elif drift == "exploratory":
        lines.append("🟡 EXPLORATORY: Testing hypotheses within budget")

    done = snap["completed_steps"]
    if done:
        lines.append("Completed:")
        for d in done:
            mark = "✓" if d["status"] == "completed" else "·"
            verified = d.get("verified_contribution", 0.0)
            if verified > 0:
                lines.append(f"  {mark} {d['step']} (verified: {verified:.0%})")
            else:
                lines.append(f"  {mark} {d['step']}")
    if snap["current_step"]:
        lines.append(f"Current: {snap['current_step']}")
    rem = snap["remaining_steps"]
    if rem:
        lines.append("Remaining:")
        for r in rem:
            lines.append(f"  □ {r}")

    # Show stagnation events
    stagnation = snap.get("stagnation_events", [])
    if stagnation:
        lines.append(f"Stagnation events: {len(stagnation)} unresolved")

    return "\n".join(lines)
