"""Evidence-based task acceptance.

Completion is a runtime decision, not a model assertion. Principal work carries
small declarative criteria which are evaluated against persisted step results
and capability receipts. No external calls or model generation happen here.
"""

from __future__ import annotations

from typing import Any, Optional


def value_at(value: Any, path: str) -> Any:
    """Resolve a bounded dotted path through dictionaries and list indexes."""
    current = value
    for part in (path or "").split("."):
        if not part:
            continue
        if isinstance(current, dict):
            current = current.get(part)
        elif isinstance(current, (list, tuple)) and part.isdigit():
            index = int(part)
            current = current[index] if index < len(current) else None
        else:
            return None
    return current


def evaluate_criterion(task: Any, criterion: dict[str, Any]) -> dict[str, Any]:
    step_id = str(criterion.get("step") or "")
    step = task.step_by_id(step_id)
    base = {
        "step": step_id,
        "path": str(criterion.get("path") or "receipt.success"),
        "ok": False,
        "observed": None,
    }
    if step is None or step.status.value != "completed":
        base["reason"] = "step is absent or not completed"
        return base
    observed = value_at(step.result, base["path"])
    base["observed"] = observed
    if "equals" in criterion:
        base["ok"] = observed == criterion["equals"]
    elif "one_of" in criterion:
        choices = criterion["one_of"]
        base["ok"] = observed in choices if isinstance(choices, list) else False
    elif "contains" in criterion:
        needle = criterion["contains"]
        try:
            base["ok"] = needle in observed
        except (TypeError, AttributeError):
            base["ok"] = False
    else:
        base["ok"] = observed is not None and observed is not False and observed != ""
    if not base["ok"]:
        base["reason"] = "observed value does not satisfy the acceptance criterion"
    return base


def verify_acceptance(task: Any) -> list[dict[str, Any]]:
    """Return one explicit result per declared acceptance criterion."""
    return [evaluate_criterion(task, dict(c)) for c in (task.acceptance or [])]


def acceptance_satisfied(task: Any) -> bool:
    checks = verify_acceptance(task)
    return bool(checks) and all(check["ok"] for check in checks)


def completion_verification(task: Any,
                            acceptance_checks: Optional[list[dict[str, Any]]] = None) -> dict[str, Any]:
    """Express completion as execution evidence plus independent conditions.

    ``core.verification.verify_completion`` distinguishes "the call happened"
    from "the requested effect is proven". Without an independent condition the
    reported status is ``unverified`` and explicitly carries
    ``executed_but_unverified``; it is never silently upgraded to success.
    """
    from core.verification import Check, verify_completion

    checks = (acceptance_checks if acceptance_checks is not None
              else verify_acceptance(task))
    receipts = [item.to_dict() for item in (getattr(task, "evidence", None) or [])
                if getattr(item, "success", False)]
    conditions = [
        Check(str(check.get("step") or "acceptance"),
              bool(check.get("ok")),
              str(check.get("path") or ""))
        for check in checks
    ]
    return verify_completion(receipts, conditions).as_dict()
