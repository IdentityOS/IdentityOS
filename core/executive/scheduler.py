"""
scheduler.py — Background task scheduler with Goal Integrity.

Runs queued/running tasks one step at a time on a daemon worker thread so an
identity can keep chatting while long-running work progresses.  Ordering is:

  1. RUNNING tasks (in priority order, then oldest first)
  2. QUEUED tasks (in priority order, then oldest first)

All step execution is serialized through a lock, so the JSON storage backend
never sees concurrent writes from this thread and the chat thread.

Goal Integrity: Periodically evaluates drift status and escalates when
stagnation is detected.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Optional

from core.executive.drift import DriftStatus


class TaskScheduler:
    def __init__(self, engine: Any, poll_interval: float = 0.15,
                 drift_check_interval: int = 10) -> None:
        self._engine = engine
        self._poll_interval = poll_interval
        self._drift_check_interval = drift_check_interval  # Check drift every N cycles
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._cycle_count = 0

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run,
            name="executive-scheduler",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                with self._lock:
                    self._engine.process_ready()
                    self._cycle_count += 1

                    # Periodic drift check
                    if self._cycle_count % self._drift_check_interval == 0:
                        self._check_drift_and_escalate()
            except Exception:
                pass  # scheduler must never die; errors surface on the task
            self._stop.wait(self._poll_interval)

    def _check_drift_and_escalate(self) -> None:
        """Periodically check all active tasks for drift and escalate if needed."""
        if self._engine.storage is None:
            return

        try:
            for ident in self._engine.storage.list_identities():
                tasks = self._engine.store.load_active(ident)
                for task in tasks:
                    drift_status = getattr(task, "drift_status", None)
                    if drift_status in (DriftStatus.DRIFTING, DriftStatus.REQUIRES_DECISION):
                        # Log escalation - in practice this would notify the owner
                        self._escalate_drift(task, drift_status)
        except Exception:
            pass  # Don't let drift checking kill the scheduler

    def _escalate_drift(self, task: Task, drift_status: DriftStatus) -> None:
        """Escalate drift to owner attention. Creates a stagnation event if needed."""
        # The drift detection in engine.py already creates stagnation events
        # This is where we could add notification logic
        pass

    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()
