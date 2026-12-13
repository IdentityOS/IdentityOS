"""
engine.py — ExecutiveRuntime.

The persistent execution engine for IdentityOS identities.

The planner decides WHAT should happen; the executive ensures it actually
happens: it commits goals to durable tasks, executes steps with evidence,
tracks progress, survives interruption, and never silently abandons work.
"""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Optional

from core.executive import workflow
from core.executive.acceptance import completion_verification, verify_acceptance
from core.executive.executor import (
    ExecutionContext,
    execute_step,
    replay_policy_for_action,
    rollback_acquisition,
)
from core.executive.models import (
    Evidence,
    ReplayPolicy,
    Task,
    TaskStatus,
    TaskStep,
    TaskStepStatus,
)
from core.executive.progress import compute_progress, render_progress_block
from core.executive.recovery import recover_tasks
from core.executive.scheduler import TaskScheduler
from core.executive.state import IllegalTransition, transition
from core.executive.store import TaskStore
from core.executive.goal_contract import GoalContract, ResourceBudget
from core.executive.alignment import AlignmentGovernor, AlignmentCheck, AlignmentPhase, AlignmentVerdict, ExpectedOutcome
from core.executive.drift import GoalIntegrityEnforcer, DriftStatus


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def register_executive(executive: "ExecutiveRuntime") -> None:
    from core.acquisition import register_acquisition_provider

    register_acquisition_provider(executive.storage, executive)


def get_executive_for(storage: Any) -> Optional["ExecutiveRuntime"]:
    from core.acquisition import get_acquisition_provider

    provider = get_acquisition_provider(storage)
    return provider if isinstance(provider, ExecutiveRuntime) else None


def unregister_executive(executive: "ExecutiveRuntime") -> None:
    """Remove only the exact engine registered for its storage object."""
    from core.acquisition import unregister_acquisition_provider

    unregister_acquisition_provider(executive.storage, executive)


class ExecutiveRuntime:
    def __init__(
        self,
        storage: Any,
        capability_registry: Any = None,
        *,
        autostart: bool = False,
        skill_forge: Any = None,
        embodiment_hub: Any = None,
        clock: Any = None,
    ) -> None:
        self.storage = storage
        self._clock = clock or time.time
        self.capability_registry = capability_registry
        self.skill_forge = skill_forge
        self.push_invitation_authority = None
        self.self_improvement_pipeline = None
        if skill_forge is not None and capability_registry is not None:
            from core.skill_forge import PushInvitationAuthority, SelfImprovementPipeline
            self.push_invitation_authority = PushInvitationAuthority(storage)
            self.self_improvement_pipeline = SelfImprovementPipeline(
                skill_forge.workspace_root,
                forge=skill_forge,
                authority=self.push_invitation_authority,
                storage=storage,
                capability_registry=capability_registry,
            )
        self.embodiment_hub = embodiment_hub
        self.store = TaskStore(storage)
        self._ctx_cache: dict[str, ExecutionContext] = {}
        self.scheduler = TaskScheduler(self)
        self._autostart = autostart
        # Serializes step execution between the scheduler thread and direct
        # process_ready() calls from the chat thread so the storage backend
        # never sees concurrent writes to the same task document.
        self._exec_lock = threading.RLock()
        self.scheduler._lock = self._exec_lock

        # Goal Integrity components
        self._goal_contracts: dict[str, GoalContract] = {}  # contract_id -> GoalContract
        self._alignment_governors: dict[str, AlignmentGovernor] = {}  # contract_id -> AlignmentGovernor
        self._integrity_enforcers: dict[str, GoalIntegrityEnforcer] = {}  # task_id -> GoalIntegrityEnforcer

    # ── Goal Integrity: Contract Management ───────────────────────────

    def register_goal_contract(self, contract: GoalContract) -> None:
        """Register a goal contract for enforcement."""
        self._goal_contracts[contract.contract_id] = contract
        self._alignment_governors[contract.contract_id] = AlignmentGovernor(contract)

    def get_goal_contract(self, contract_id: str) -> Optional[GoalContract]:
        return self._goal_contracts.get(contract_id)

    def get_alignment_governor(self, contract_id: str) -> Optional[AlignmentGovernor]:
        return self._alignment_governors.get(contract_id)

    def _get_or_create_enforcer(self, task: Task) -> GoalIntegrityEnforcer:
        """Get or create a GoalIntegrityEnforcer for a task."""
        if task.task_id in self._integrity_enforcers:
            return self._integrity_enforcers[task.task_id]

        if task.contract_id and task.contract_id in self._goal_contracts:
            contract = self._goal_contracts[task.contract_id]
            enforcer = GoalIntegrityEnforcer(contract, task)
            enforcer.alignment_governor = self._alignment_governors[task.contract_id]
            self._integrity_enforcers[task.task_id] = enforcer
            return enforcer

        # Create a minimal contract if none exists
        from core.executive.goal_contract import GoalContract as GC
        minimal_contract = GC(
            contract_id=str(uuid.uuid4()),
            goal_id="",
            actual_objective=task.goal,
        )
        minimal_contract.freeze()
        enforcer = GoalIntegrityEnforcer(minimal_contract, task)
        enforcer.alignment_governor = AlignmentGovernor(minimal_contract)
        self._integrity_enforcers[task.task_id] = enforcer
        return enforcer

    # ── Context ──────────────────────────────────────────────────────

    def _ctx(self, identity_id: str, runtime: Any = None) -> ExecutionContext:
        if identity_id not in self._ctx_cache:
            self._ctx_cache[identity_id] = ExecutionContext(
                identity_id=identity_id,
                capability_registry=self.capability_registry,
                storage=self.storage,
                runtime=runtime,
                skill_forge=self.skill_forge,
                self_improvement_pipeline=self.self_improvement_pipeline,
                embodiment_hub=self.embodiment_hub,
            )
        else:
            if runtime is not None:
                self._ctx_cache[identity_id].runtime = runtime
            self._ctx_cache[identity_id].embodiment_hub = self.embodiment_hub
            self._ctx_cache[identity_id].self_improvement_pipeline = self.self_improvement_pipeline
        return self._ctx_cache[identity_id]

    # ── Task lifecycle API ────────────────────────────────────────────

    def start_task(
        self,
        goal: str,
        identity_id: str,
        *,
        capability_id: Optional[str] = None,
        original_request: Optional[str] = None,
        priority: int = 0,
        steps: Optional[list] = None,
        autostart: Optional[bool] = None,
        runtime: Any = None,
        contract: Optional[GoalContract] = None,
        acceptance: Optional[list[dict]] = None,
        origin: Optional[dict] = None,
        context: Optional[dict] = None,
        trigger: Optional[dict] = None,
        not_before: Optional[float] = None,
        deadline: Optional[float] = None,
        idempotency_key: str = "",
    ) -> Task:
        """Commit to a goal: create a persistent task and queue it."""
        task = Task(
            task_id=str(uuid.uuid4()),
            goal=goal,
            identity_id=identity_id,
            priority=priority,
            capability_id=capability_id,
            original_request=original_request,
            acceptance=list(acceptance or []),
            origin=dict(origin or {}),
            context=dict(context or {}),
            trigger=dict(trigger or {}),
            not_before=not_before,
            deadline=deadline,
            idempotency_key=idempotency_key,
        )
        task.steps = [self._coerce_step(s) for s in (steps or self._plan_for(goal, capability_id))]

        # Associate contract if provided
        if contract:
            task.contract_id = contract.contract_id
            contract.goal_id = task.task_id
            self.register_goal_contract(contract)

        if runtime is not None:
            self._ctx(identity_id, runtime=runtime)
        self.store.save(task)
        if autostart is None:
            autostart = self._autostart
        if autostart:
            self.scheduler.start()
        return task

    def request_acquisition(
        self,
        identity_id: str,
        capability_id: str,
        goal: str,
        *,
        original_request: Optional[str] = None,
        priority: int = 0,
        runtime: Any = None,
    ) -> tuple[Task, bool]:
        """Idempotently request a durable capability acquisition.

        A historical ``COMPLETED`` task is only reused when runtime state still
        proves that the capability is installed. This prevents a stale task
        claim from replacing current installation evidence.
        """
        for task in self.active_tasks(identity_id):
            if task.capability_id == capability_id:
                if runtime is not None:
                    self._ctx(identity_id, runtime=runtime)
                return task, False

        installed = False
        if self.capability_registry is not None:
            try:
                installed = self.capability_registry.get(identity_id, capability_id) is not None
            except Exception:
                installed = False
        if installed:
            completed = [
                task
                for task in self.store.load_terminal(identity_id)
                if task.capability_id == capability_id
                and task.status == TaskStatus.COMPLETED
            ]
            if completed:
                completed.sort(key=lambda task: task.last_updated, reverse=True)
                return completed[0], False

        task = self.create_acquisition_task(
            identity_id=identity_id,
            capability_id=capability_id,
            goal=goal,
            original_request=original_request,
            priority=priority,
            runtime=runtime,
        )
        self.scheduler.start()
        return task, True

    def create_acquisition_task(
        self,
        identity_id: str,
        capability_id: str,
        goal: str,
        *,
        original_request: Optional[str] = None,
        priority: int = 0,
        runtime: Any = None,
    ) -> Task:
        """Create a task that acquires *capability_id* via the generic workflow."""
        return self.start_task(
            goal=goal,
            identity_id=identity_id,
            capability_id=capability_id,
            original_request=original_request,
            priority=priority,
            steps=workflow.build_acquisition_plan(capability_id, original_request),
            runtime=runtime,
        )

    def _plan_for(self, goal: str, capability_id: Optional[str] = None) -> list[dict]:
        cap = capability_id or workflow.extract_capability_name(goal)
        if cap and workflow.is_acquisition_goal(goal):
            return workflow.build_acquisition_plan(cap, goal)
        # Not an acquisition goal: ask the planner for a PLAN ONLY — the
        # executive owns execution (planner never executes on its own here).
        try:
            from core.capabilities.task_planner import TaskPlannerCapability
            plan = TaskPlannerCapability._generate_plan(goal)
            if plan:
                return [
                    {
                        "action": s.get("action", ""),
                        "description": s.get("description", s.get("action", "")),
                        "params": s.get("params", {}),
                    }
                    for s in plan
                    if s.get("action")
                ]
        except Exception:
            pass
        return [{
            "action": "verify_goal",
            "description": "Completing goal",
            "params": {"request": goal},
        }]

    def _coerce_step(self, s) -> TaskStep:
        if isinstance(s, TaskStep):
            step = s
        elif isinstance(s, dict):
            if "status" in s and not isinstance(s.get("status"), TaskStepStatus):
                step = TaskStep.from_dict(s)
            else:
                step = TaskStep(**s)
        else:
            raise TypeError(f"Invalid step definition: {type(s).__name__}")
        if step.replay_policy is None:
            step.replay_policy = replay_policy_for_action(step.action)
        if step.replay_policy == ReplayPolicy.BLOCK:
            # A non-replay-safe effect gets one automatic attempt. If its
            # outcome is unknown, only explicit reconciliation may continue it.
            step.max_retries = 1
        return step

    def get_task(self, identity_id: str, task_id: str) -> Optional[Task]:
        return self.store.load(identity_id, task_id)

    def active_tasks(self, identity_id: str) -> list[Task]:
        tasks = self.store.load_active(identity_id)
        tasks.sort(key=lambda t: (-t.priority, t.created_at))
        return tasks

    def current_task(self, identity_id: str) -> Optional[Task]:
        active = self.active_tasks(identity_id)
        return active[0] if active else None

    def task_status(self, identity_id: str, task_id: str) -> dict:
        task = self.get_task(identity_id, task_id)
        if task is None:
            return {"task_id": task_id, "found": False}
        return compute_progress(task)

    def task_progress(self, identity_id: str, task_id: str) -> dict:
        return self.task_status(identity_id, task_id)

    def create_push_invitation(
        self,
        identity_id: str,
        task_id: str,
        *,
        ttl_seconds: float = 900,
    ) -> Any:
        """External-control API: approve exactly the artifact staged by a task.

        This method is intentionally absent from model capabilities. The raw
        token is returned once to the approving pusher and is never put in the
        durable task document.
        """
        if self.push_invitation_authority is None:
            raise RuntimeError("self-improvement pipeline is unavailable")
        task = self.require(identity_id, task_id)
        generated = task.step_by_id("generate")
        if generated is None or not generated.result.get("artifact_sha256"):
            raise ValueError("task has no independently verified staged artifact")
        return self.push_invitation_authority.issue(
            identity_id=identity_id,
            capability_id=str(task.capability_id or generated.result.get("capability_id", "")),
            artifact_sha256=str(generated.result["artifact_sha256"]),
            ttl_seconds=ttl_seconds,
        )

    def resume_with_push_invitation(
        self,
        identity_id: str,
        task_id: str,
        credential: Any,
    ) -> Task:
        """Present a one-use invitation in memory and resume the blocked task."""
        task = self.require(identity_id, task_id)
        publish = task.step_by_id("publish")
        if (
            task.status != TaskStatus.BLOCKED
            or publish is None
            or publish.status != TaskStepStatus.BLOCKED
            or publish.result.get("block_type") != "push_invitation_required"
        ):
            raise IllegalTransition("task is not awaiting a push invitation")
        self._ctx(identity_id).push_credentials[task_id] = credential
        return self.resume_task(identity_id, task_id)

    def history(self, identity_id: str, limit: int = 10) -> list[dict]:
        tasks = self.store.load_terminal(identity_id)
        tasks.sort(key=lambda t: t.last_updated, reverse=True)
        return [t.to_dict() for t in tasks[:limit]]

    # ── Status transitions ────────────────────────────────────────────

    def resume_task(self, identity_id: str, task_id: str, *, force: bool = False) -> Task:
        task = self.require(identity_id, task_id)
        if task.status == TaskStatus.COMPLETED:
            return task
        if task.status in (TaskStatus.RUNNING, TaskStatus.QUEUED):
            pass
        elif task.status == TaskStatus.BLOCKED:
            blocked_steps = [
                step for step in task.steps
                if step.status == TaskStepStatus.BLOCKED
            ]
            if any(
                not (
                    step.result.get("resumable")
                    or step.result.get("block_type") == "authorization_required"
                )
                for step in blocked_steps
            ):
                raise IllegalTransition(
                    "Task has a non-resumable or outcome-unknown step; use "
                    "resolve_interrupted_step before resuming"
                )
            for step in blocked_steps:
                step.status = TaskStepStatus.PENDING
                step.error = None
            transition(task, TaskStatus.RUNNING)
            task.error = None
        elif task.status == TaskStatus.FAILED:
            if not force:
                raise IllegalTransition(
                    f"Cannot resume failed task {task_id} without force=True"
                )
            task.retry_count = 0
            install_step = task.step_by_id("install")
            rolled_back = bool(
                install_step is not None
                and install_step.result.get("rolled_back")
            )
            reset_after_install = False
            for s in task.steps:
                if s is install_step and rolled_back:
                    reset_after_install = True
                if (
                    s.status in (TaskStepStatus.FAILED, TaskStepStatus.PENDING)
                    or reset_after_install
                ):
                    s.status = TaskStepStatus.PENDING
                    s.retry_count = 0
                    s.error = None
                    if s is install_step:
                        s.result = {}
            transition(task, TaskStatus.RUNNING)
        else:
            raise IllegalTransition(f"Cannot resume task {task_id} in state {task.status.value}")
        self.store.save(task)
        return task

    def pause_task(self, identity_id: str, task_id: str) -> Task:
        task = self.require(identity_id, task_id)
        if task.status == TaskStatus.RUNNING:
            transition(task, TaskStatus.BLOCKED)
            self.store.save(task)
        return task

    def block_task(self, identity_id: str, task_id: str) -> Task:
        return self.pause_task(identity_id, task_id)

    def unblock_task(self, identity_id: str, task_id: str) -> Task:
        return self.resume_task(identity_id, task_id)

    def resolve_interrupted_step(
        self,
        identity_id: str,
        task_id: str,
        *,
        resolution: str,
        result: Optional[dict] = None,
        detail: str = "",
    ) -> Task:
        """Reconcile an outcome-unknown step without silently replaying it.

        ``completed`` records independently established success. ``retry``
        records an explicit decision that repeating the effect is acceptable.
        Both paths preserve an evidence event before returning the task to the
        scheduler.
        """
        task = self.require(identity_id, task_id)
        step = next((s for s in task.steps if s.status == TaskStepStatus.BLOCKED), None)
        if task.status != TaskStatus.BLOCKED or step is None:
            raise IllegalTransition("Task has no interrupted step awaiting reconciliation")
        if resolution not in ("completed", "retry"):
            raise ValueError("resolution must be 'completed' or 'retry'")
        evidence = Evidence(
            step=step.action,
            label=f"interrupted_attempt_{resolution}",
            detail=detail or f"Interrupted step reconciled as {resolution}",
            success=True,
            data={"resolution": resolution},
        )
        step.evidence.append(evidence)
        task.evidence.append(evidence)
        step.error = None
        if resolution == "completed":
            step.status = TaskStepStatus.COMPLETED
            step.result = result or {"reconciled": True}
        else:
            step.status = TaskStepStatus.PENDING
        task.error = None
        transition(task, TaskStatus.RUNNING)
        task.current_step = step.description
        task.last_updated = _now()
        task.checkpoint = {
            "reconciled_step": step.action,
            "resolution": resolution,
            "saved_at": _now(),
        }
        self.store.save(task)
        return task

    def complete_task(self, identity_id: str, task_id: str, result: Optional[dict] = None) -> Task:
        task = self.require(identity_id, task_id)
        if task.status not in (TaskStatus.RUNNING, TaskStatus.BLOCKED, TaskStatus.QUEUED):
            raise IllegalTransition(f"Cannot complete task in state {task.status.value}")
        if task.acceptance:
            checks = verify_acceptance(task)
            unmet = [check for check in checks if not check["ok"]]
            if unmet:
                raise ValueError(
                    "Task cannot be completed: acceptance criteria unmet: "
                    + ", ".join(f"{c['step']}:{c['path']}" for c in unmet)
                )
            verification = completion_verification(task, checks)
            if result is None:
                result = {"outcome": "completed", "acceptance": checks,
                          "verification": verification}
            else:
                result = {**result, "acceptance": checks, "verification": verification}
        else:
            verification = completion_verification(task, [])
            result = {**(result or {"outcome": "completed"}),
                      "verification": verification}
        transition(task, TaskStatus.COMPLETED)
        task.completion_result = result or {"outcome": "completed"}
        self.store.save(task)
        return task

    def fail_task(self, identity_id: str, task_id: str, error: str, evidence: Optional[list] = None) -> Task:
        task = self.require(identity_id, task_id)
        if task.status not in (TaskStatus.RUNNING, TaskStatus.BLOCKED, TaskStatus.QUEUED):
            raise IllegalTransition(f"Cannot fail task in state {task.status.value}")
        transition(task, TaskStatus.FAILED)
        task.error = error
        if evidence:
            task.evidence.extend(evidence)
        self.store.save(task)
        return task

    def cancel_task(self, identity_id: str, task_id: str) -> Task:
        task = self.require(identity_id, task_id)
        transition(task, TaskStatus.CANCELLED)
        self.store.save(task)
        return task

    def checkpoint(self, identity_id: str, task_id: str) -> Task:
        """Persist current task state (safe to call at any point)."""
        task = self.require(identity_id, task_id)
        task.checkpoint = {
            "progress": task.progress,
            "current_step": task.current_step,
            "completed": [s.action for s in task.completed_steps],
            "saved_at": _now(),
        }
        self.store.save(task)
        return task

    def require(self, identity_id: str, task_id: str) -> Task:
        task = self.store.load(identity_id, task_id)
        if task is None:
            raise KeyError(f"Task not found: {task_id}")
        return task

    # ── Recovery ──────────────────────────────────────────────────────

    def recover(self, identity_id: str) -> list[Task]:
        """Reload active tasks and resume any interrupted work."""
        return recover_tasks(self.store, identity_id, replay_policy_for_action)

    # ── Execution loop ────────────────────────────────────────────────

    def process_ready(
        self,
        identity_id: Optional[str] = None,
        max_steps: int = 1,
        *,
        task_ids: Optional[set[str]] = None,
    ) -> dict:
        """Advance every ready task by at most *max_steps* steps.

        Order: RUNNING tasks (priority desc, then oldest), then QUEUED tasks.
        Returns a summary dict for observability.
        """
        summary = {
            "advanced": 0,
            "completed": [],
            "failed": [],
            "blocked": [],
            "tasks_processed": 0,
        }
        with self._exec_lock:
            identities = [identity_id] if identity_id else self._all_identities_with_tasks()
            for ident in identities:
                tasks = self._ready_tasks(ident)
                if task_ids is not None:
                    tasks = [task for task in tasks if task.task_id in task_ids]
                for task in tasks:
                    steps_run = self._advance_task(task, ident, max_steps)
                    summary["tasks_processed"] += 1
                    summary["advanced"] += steps_run
                    if task.status == TaskStatus.COMPLETED:
                        summary["completed"].append(task.task_id)
                    elif task.status == TaskStatus.FAILED:
                        summary["failed"].append(task.task_id)
                    elif task.status == TaskStatus.BLOCKED:
                        summary["blocked"].append(task.task_id)
        return summary

    def _all_identities_with_tasks(self) -> list[str]:
        if self.storage is None:
            return []
        try:
            identities = []
            for ident in self.storage.list_identities():
                if self.store.list_task_ids(ident):
                    identities.append(ident)
            return identities
        except Exception:
            return []

    def _ready_tasks(self, identity_id: str) -> list[Task]:
        now = self._clock()
        tasks = [
            task for task in self.store.load_active(identity_id)
            if task.status in (TaskStatus.QUEUED, TaskStatus.RUNNING)
            and all(not step.params.get('execution_host') or step.params['execution_host']==getattr(self,'execution_host',None) for step in task.steps)
            # Compatibility for persisted native objectives predating host tags.
            and (not any(step.params.get('native_objective') for step in task.steps) or getattr(self,'execution_host',None)=='native_queue')
            # A durable future task is registered, not executed, until its
            # time arrives. Restart recovery preserves ``not_before`` so the
            # same task fires once and is never duplicated.
            and not (task.not_before is not None and float(task.not_before) > now)
            # Event triggers (inbox watch, external event) are parked until a
            # runtime observer marks them fired with evidence.
            and self._trigger_ready(task)
        ]
        tasks.sort(key=lambda t: (0 if t.status == TaskStatus.RUNNING else 1, -t.priority, t.created_at))
        return tasks

    @staticmethod
    def _trigger_ready(task: Task) -> bool:
        trigger = task.trigger or {}
        kind = str(trigger.get("type") or "time")
        if kind in ("time", "immediate", ""):
            return True
        return bool(trigger.get("fired"))

    def tasks_awaiting_trigger(self, identity_id: str) -> list[Task]:
        """Registered tasks whose trigger has not fired yet."""
        now = self._clock()
        out: list[Task] = []
        for task in self.store.load_active(identity_id):
            if task.status not in (TaskStatus.QUEUED, TaskStatus.RUNNING):
                continue
            if task.not_before is not None and float(task.not_before) > now:
                out.append(task)
            elif not self._trigger_ready(task):
                out.append(task)
        return out

    def mark_trigger_fired(
        self,
        identity_id: str,
        task_id: str,
        *,
        evidence: Optional[dict[str, Any]] = None,
    ) -> Task:
        """Record that a durable event trigger observed real evidence.

        Firing is idempotent: a task that already fired keeps its original
        evidence and is not rescheduled.
        """
        task = self.require(identity_id, task_id)
        trigger = dict(task.trigger or {"type": "time"})
        if trigger.get("fired"):
            return task
        trigger["fired"] = True
        trigger["fired_at"] = _now()
        if evidence:
            trigger["fired_by"] = dict(evidence)
        task.trigger = trigger
        task.not_before = None
        task.last_updated = _now()
        self.store.save(task)
        return task

    def fire_triggers(self, identity_id: str, event: dict[str, Any]) -> list[Task]:
        """Mark every registered task whose real event predicate matches.

        Matching is data-driven from ``task.trigger``; no caller knows which
        tasks exist. Firing is persisted before execution so a crash after the
        observation cannot make the same event fire twice.
        """
        kind = str(event.get("type") or "")
        sender = str(event.get("sender") or "").lower()
        subject = str(event.get("subject") or "").lower()
        body = str(event.get("body") or "").lower()
        fired: list[Task] = []
        for task in self.store.load_active(identity_id):
            trigger = dict(task.trigger or {})
            if not trigger or str(trigger.get("type") or "time") != kind:
                continue
            if kind in ("", "time", "immediate") or trigger.get("fired"):
                continue
            want_sender = str(trigger.get("sender") or "").lower()
            want_subject = str(trigger.get("subject") or "").lower()
            want_contains = str(trigger.get("contains") or "").lower()
            if want_sender:
                local = want_sender.split("@")[0]
                if want_sender not in sender and local not in sender:
                    continue
            if want_subject and want_subject not in subject:
                continue
            if want_contains and want_contains not in (subject + " " + body):
                continue
            fired.append(self.mark_trigger_fired(
                identity_id, task.task_id, evidence=event))
        return fired

    def find_by_idempotency_key(self, identity_id: str, key: str) -> Optional[Task]:
        """Return the durable task created for *key*, if any.

        Idempotency applies to registration, not to effects: a repeated
        principal instruction must address the existing task rather than
        create a duplicate reminder or a second send.
        """
        if not key:
            return None
        for task in self.store.load_all(identity_id):
            if task.idempotency_key == key:
                return task
        return None

    def _advance_task(self, task: Task, identity_id: str, max_steps: int) -> int:
        from core.executive.leases import lease
        with lease(self.store,identity_id,'task:'+task.task_id) as owned:
            if not owned:return 0
            fresh=self.store.load(identity_id,task.task_id)
            if fresh is None or fresh.status not in (TaskStatus.QUEUED,TaskStatus.RUNNING):return 0
            task.__dict__.update(fresh.__dict__)
            return self._advance_owned_task(task,identity_id,max_steps)

    def _advance_owned_task(self, task: Task, identity_id: str, max_steps: int) -> int:
        steps_run = 0
        ctx = self._ctx(identity_id)

        # Get or create the Goal Integrity enforcer for this task
        enforcer = self._get_or_create_enforcer(task)

        if task.status == TaskStatus.QUEUED:
            transition(task, TaskStatus.RUNNING)

        # Refuse to keep running a terminal task
        if task.status in (TaskStatus.COMPLETED, TaskStatus.FAILED, TaskStatus.CANCELLED):
            return 0

        while steps_run < max_steps:
            next_step = self._next_step(task)
            if next_step is None:
                break
            # Guard conditions
            if not self._guards_pass(task, next_step):
                next_step.status = TaskStepStatus.SKIPPED
                task.current_step = next_step.description
                task.last_updated = _now()
                task.checkpoint = {
                    "skipped": next_step.action,
                    "saved_at": _now(),
                }
                self.store.save(task)
                steps_run += 1
                continue

            # ── Goal Integrity: Pre-action alignment check ─────────────────
            should_proceed, reason = enforcer.before_step(next_step, None)
            if not should_proceed:
                # Block the task and require owner decision
                next_step.status = TaskStepStatus.BLOCKED
                next_step.error = f"Goal Integrity: {reason}"
                task.error = reason
                task.current_step = next_step.description
                task.last_updated = _now()
                task.checkpoint = {
                    "blocked_step": next_step.action,
                    "block_type": "goal_integrity",
                    "saved_at": _now(),
                }
                transition(task, TaskStatus.BLOCKED)
                self.store.save(task)
                return steps_run

            next_step.status = TaskStepStatus.RUNNING
            attempt = {
                "attempt_id": str(uuid.uuid4()),
                "status": "running",
                "started_at": _now(),
            }
            next_step.execution_attempts.append(attempt)
            task.current_step = next_step.description
            task.last_updated = _now()
            self.store.save(task)  # checkpoint before executing

            ok, result, evidence = self._execute(task, next_step, ctx)
            next_step.result = result
            next_step.evidence.extend(evidence)
            task.evidence.extend(evidence)

            # Collect evidence IDs for drift detection
            evidence_ids = [e.label for e in evidence]

            if ok:
                attempt["status"] = "completed"
                next_step.status = TaskStepStatus.COMPLETED
                next_step.error = None
            else:
                if result.get("blocked"):
                    reason = str(result.get("reason") or f"Step '{next_step.action}' is blocked")
                    attempt["status"] = "blocked"
                    attempt["finished_at"] = _now()
                    attempt["evidence_count"] = len(evidence)
                    next_step.status = TaskStepStatus.BLOCKED
                    next_step.error = reason
                    task.error = reason
                    task.current_step = next_step.description
                    task.last_updated = _now()
                    task.checkpoint = {
                        "blocked_step": next_step.action,
                        "block_type": result.get("block_type", "unspecified"),
                        "saved_at": _now(),
                    }
                    transition(task, TaskStatus.BLOCKED)
                    self.store.save(task)
                    return steps_run + 1
                attempt["status"] = "failed"
                next_step.retry_count += 1
                task.retry_count += 1
                detail = str(result.get("reason") or result.get("error") or "")
                if not detail:
                    detail = next((e.detail for e in evidence if not getattr(e, "success", False)), "")
                if next_step.retry_count < next_step.max_retries:
                    next_step.status = TaskStepStatus.PENDING  # retry later
                    next_step.error = detail or None
                    task.error = f"Step '{next_step.action}' failed, retrying ({next_step.retry_count}/{next_step.max_retries})"
                else:
                    next_step.status = TaskStepStatus.FAILED
                    next_step.error = detail or f"Step '{next_step.action}' failed"
                    suffix = f": {detail}" if detail else ""
                    task.error = (
                        f"Step '{next_step.action}' failed after "
                        f"{next_step.retry_count} attempt(s){suffix}"
                    )
                    rollback_evidence = rollback_acquisition(task, ctx)
                    next_step.evidence.extend(rollback_evidence)
                    task.evidence.extend(rollback_evidence)
                    transition(task, TaskStatus.FAILED)
                    attempt["finished_at"] = _now()
                    attempt["evidence_count"] = len(evidence)
                    self.store.save(task)
                    return steps_run + 1

            attempt["finished_at"] = _now()
            attempt["evidence_count"] = len(evidence)

            # ── Goal Integrity: Post-action drift detection ────────────────
            stagnation_events = enforcer.after_step(next_step, evidence_ids, ok)

            # Update task with drift info
            task.verified_progress = enforcer.contract.compute_verified_progress()
            task.drift_status = enforcer.drift_detector._assess_current_drift()
            task.stagnation_events.extend([e.event_id for e in stagnation_events])
            task.last_drift_check = _now()

            task.current_step = next_step.description
            task.last_updated = _now()
            task.checkpoint = {
                "progress": task.progress,
                "verified_progress": task.verified_progress,
                "drift_status": task.drift_status.value,
                "last_step": next_step.action,
                "saved_at": _now(),
            }
            self.store.save(task)
            steps_run += 1

            if task.status == TaskStatus.FAILED:
                break

        if self._all_steps_terminal(task):
            if task.failed_steps:
                transition(task, TaskStatus.FAILED)
            else:
                acceptance_checks = verify_acceptance(task) if task.acceptance else []
                unmet = [check for check in acceptance_checks if not check["ok"]]
                if unmet:
                    # Steps finished, but the declared outcome was not proven.
                    # Completing here would turn a model claim into a runtime
                    # fact, so the task is failed with the exact unmet checks.
                    task.error = "acceptance criteria not satisfied: " + ", ".join(
                        f"{c['step']}:{c['path']}" for c in unmet
                    )
                    task.evidence.append(Evidence(
                        step="acceptance",
                        label="acceptance_unmet",
                        detail=task.error,
                        success=False,
                        data={"checks": acceptance_checks},
                    ))
                    transition(task, TaskStatus.FAILED)
                else:
                    transition(task, TaskStatus.COMPLETED)
                    task.completion_result = {
                        "outcome": "completed",
                        "steps": len(task.steps),
                        "evidence": len(task.evidence),
                        "capability_id": task.capability_id,
                        "verified_progress": task.verified_progress,
                        "drift_status": task.drift_status.value,
                        "acceptance": acceptance_checks,
                        "verification": completion_verification(task, acceptance_checks),
                    }
            task.last_updated = _now()
            self.store.save(task)
        else:
            # Point current_step at the next step to run so the persisted
            # field always matches what progress reporting derives from state.
            nxt = self._next_step(task)
            if nxt is not None:
                task.current_step = nxt.description
                task.last_updated = _now()
                self.store.save(task)
        return steps_run

    def _next_step(self, task: Task) -> Optional[TaskStep]:
        for s in task.steps:
            # A persisted RUNNING step has an unresolved outcome. Never skip
            # past it and execute later steps in the same task; restart
            # recovery will reconcile it according to its replay policy.
            if s.status == TaskStepStatus.RUNNING:
                return None
            if s.status == TaskStepStatus.PENDING:
                return s
        return None

    def _guards_pass(self, task: Task, step: TaskStep) -> bool:
        if step.run_unless_step:
            ref = task.step_by_id(step.run_unless_step)
            if ref is not None and ref.result.get(step.run_unless_key or "found"):
                return False
        if step.run_if_step:
            ref = task.step_by_id(step.run_if_step)
            if ref is not None and not ref.result.get(step.run_if_key or "found"):
                return False
        return True

    def _execute(self, task: Task, step: TaskStep, ctx: ExecutionContext) -> tuple[bool, dict, list]:
        try:
            return execute_step(task, step, ctx)
        except Exception as e:
            return (False, {}, [Evidence(
                step=step.action, label="exception",
                detail=f"{type(e).__name__}: {e}", success=False,
                data={"error": str(e)},
            )])

    @staticmethod
    def _all_steps_terminal(task: Task) -> bool:
        if not task.steps:
            return False
        return all(s.status in (TaskStepStatus.COMPLETED, TaskStepStatus.SKIPPED, TaskStepStatus.FAILED) for s in task.steps)

    # ── Context rendering ─────────────────────────────────────────────

    def render_state(self, identity_id: str) -> str:
        """Human-readable executive state injected into the identity context.

        Includes active tasks AND recent completed/failed tasks so the identity
        can answer "did you finish?" truthfully from persisted state.
        """
        active = self.active_tasks(identity_id)
        lines: list[str] = []
        if active:
            lines.append("## Executive State (live task engine)")
            lines.append("You are committed to the following active work. Do NOT restart it — continue it.")
            for i, task in enumerate(active[:3], 1):
                lines.append(f"\nTask {i}: {task.goal}  [{task.status.value}, {task.progress * 100:.0f}%]")
                try:
                    lines.append(render_progress_block(task).replace("\n", "\n  "))
                except Exception:
                    pass
        terminal = self.store.load_terminal(identity_id)
        terminal.sort(key=lambda t: t.last_updated, reverse=True)
        recent = terminal[:3]
        if recent:
            lines.append("## Executive History (recently completed/failed work)")
            for t in recent:
                outcome = t.status.value
                lines.append(f"- {outcome}: {t.goal[:100]}  [{t.progress * 100:.0f}%]")
        return "\n".join(lines)

    # ── Cleanup ───────────────────────────────────────────────────────

    def shutdown(self) -> None:
        self.scheduler.stop()
        unregister_executive(self)
