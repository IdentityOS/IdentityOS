"""
store.py — Persistent task storage.

Tasks live under the identity's storage backend:

  namespace "executive.tasks"        -> {"task_ids": [...]}  (index)
  namespace "executive.task_statuses"-> {"by_id": {task_id: status}}
  namespace "executive.task.<id>"    -> full task document

Per-task namespaces mean the scheduler can write one task while reads of
others proceed, and an interruption never loses more than the in-flight
step (checkpoints are written at every step boundary).
"""

from __future__ import annotations

import re
from typing import Any, Optional

from core.executive.models import Task

_INDEX_NS = "executive.tasks"
_STATUS_NS = "executive.task_statuses"
_TASK_NS = "executive.task"
_STATUS_RE = re.compile(
    r'"status"\s*:\s*"(queued|running|blocked|completed|failed|cancelled)"'
)
_PEEK_BYTES = 8192


class TaskStore:
    def __init__(self, storage: Any) -> None:
        self._storage = storage

    # ── Index ────────────────────────────────────────────────────────

    def _index(self, identity_id: str) -> dict:
        raw = self._storage.load(identity_id, _INDEX_NS) or {}
        return {"task_ids": raw.get("task_ids", [])}

    def _save_index(self, identity_id: str, task_ids: list[str]) -> None:
        self._storage.save(identity_id, _INDEX_NS, {"task_ids": task_ids})

    def _status_map(self, identity_id: str) -> dict[str, str]:
        raw = self._storage.load(identity_id, _STATUS_NS) or {}
        by_id = raw.get("by_id")
        return dict(by_id) if isinstance(by_id, dict) else {}

    def _save_status_map(self, identity_id: str, by_id: dict[str, str]) -> None:
        self._storage.save(identity_id, _STATUS_NS, {"by_id": by_id})

    def list_task_ids(self, identity_id: str) -> list[str]:
        return self._index(identity_id)["task_ids"]

    def _peek_status(self, identity_id: str, task_id: str) -> Optional[str]:
        """Read task status without hydrating the full Task document."""
        namespace = self._task_ns(task_id)
        path_fn = getattr(self._storage, "_ns_path", None)
        if callable(path_fn):
            try:
                path = path_fn(identity_id, namespace)
                if path.exists():
                    with path.open("r", encoding="utf-8") as handle:
                        head = handle.read(_PEEK_BYTES)
                    # Prefer the task-level status that appears before steps.
                    steps_at = head.find('"steps"')
                    region = head if steps_at < 0 else head[:steps_at]
                    match = _STATUS_RE.search(region)
                    if match:
                        return match.group(1)
            except OSError:
                pass
        try:
            raw = self._storage.load(identity_id, namespace)
        except (OSError, ValueError, TypeError):
            return None
        except Exception:
            # Corrupt/truncated envelopes must not abort status scans.
            return None
        if not isinstance(raw, dict):
            return None
        status = raw.get("status")
        return status if isinstance(status, str) else None

    def status_snapshot(self, identity_id: str) -> dict[str, str]:
        """Return the durable task_id→status map without peeking every task.

        ``save`` writes the status map on every transition, so this is the
        current durable view.  Callers that need to repair a damaged index use
        :meth:`ensure_status_index`; a conversational read must not fan out
        thousands of file reads just to summarize state.
        """
        return self._status_map(identity_id)

    def ensure_status_index(self, identity_id: str) -> dict[str, str]:
        """Return task_id→status using peeks, repairing the durable index."""
        ids = self.list_task_ids(identity_id)
        by_id: dict[str, str] = {}
        for task_id in ids:
            status = self._peek_status(identity_id, task_id)
            if status is None:
                task = self.load(identity_id, task_id)
                if task is None:
                    continue
                status = task.status.value
            by_id[task_id] = status
        current = self._status_map(identity_id)
        if by_id != {k: v for k, v in current.items() if k in by_id} or set(current) - set(by_id):
            from core.executive.leases import lease
            with lease(self, identity_id, "index", blocking=True):
                self._save_status_map(identity_id, by_id)
        return by_id

    # ── CRUD ─────────────────────────────────────────────────────────

    def save(self, task: Task) -> None:
        self._storage.save(task.identity_id, self._task_ns(task.task_id), task.to_dict())
        from core.executive.leases import lease
        with lease(self, task.identity_id, "index", blocking=True):
            ids = self._index(task.identity_id)["task_ids"]
            if task.task_id not in ids:
                ids.append(task.task_id)
                self._save_index(task.identity_id, ids)
            by_id = self._status_map(task.identity_id)
            by_id[task.task_id] = task.status.value
            id_set = set(ids)
            if any(key not in id_set for key in by_id):
                by_id = {key: value for key, value in by_id.items() if key in id_set}
                by_id[task.task_id] = task.status.value
            self._save_status_map(task.identity_id, by_id)

    def load(self, identity_id: str, task_id: str) -> Optional[Task]:
        try:
            raw = self._storage.load(identity_id, self._task_ns(task_id))
        except Exception:
            return None
        if raw is None:
            return None
        try:
            return Task.from_dict(raw)
        except Exception:
            return None

    def delete(self, identity_id: str, task_id: str) -> None:
        self._storage.delete(identity_id, self._task_ns(task_id))
        from core.executive.leases import lease
        with lease(self, identity_id, "index", blocking=True):
            ids = self._index(identity_id)["task_ids"]
            if task_id in ids:
                ids.remove(task_id)
                self._save_index(identity_id, ids)
            by_id = self._status_map(identity_id)
            if task_id in by_id:
                by_id.pop(task_id, None)
                self._save_status_map(identity_id, by_id)

    def load_all(self, identity_id: str) -> list[Task]:
        tasks = []
        for task_id in self.list_task_ids(identity_id):
            t = self.load(identity_id, task_id)
            if t is not None:
                tasks.append(t)
        return tasks

    def load_with_statuses(self, identity_id: str, statuses: set[str]) -> list[Task]:
        """Load tasks matching *statuses* without hydrating every terminal task.

        Every indexed task id is status-peeked from durable storage so a stale
        status index cannot hide pending/blocked work. Full documents load only
        for positive matches; mismatches repair the write-through index.
        """
        wanted = {status for status in statuses if isinstance(status, str)}
        if not wanted:
            return []
        tasks: list[Task] = []
        repairs: dict[str, str] = {}
        indexed = self._status_map(identity_id)
        for task_id in self.list_task_ids(identity_id):
            peeked = self._peek_status(identity_id, task_id)
            if peeked is None:
                # Peek failure must not hide work: fall back to full load.
                task = self.load(identity_id, task_id)
                if task is None:
                    if task_id in indexed:
                        repairs[task_id] = ""
                    continue
                actual = task.status.value
                if indexed.get(task_id) != actual:
                    repairs[task_id] = actual
                if actual in wanted:
                    tasks.append(task)
                continue
            if indexed.get(task_id) != peeked:
                repairs[task_id] = peeked
            if peeked not in wanted:
                continue
            task = self.load(identity_id, task_id)
            if task is None:
                repairs[task_id] = ""
                continue
            actual = task.status.value
            if actual != peeked:
                repairs[task_id] = actual
            if actual in wanted:
                tasks.append(task)
        if repairs:
            from core.executive.leases import lease
            with lease(self, identity_id, "index", blocking=True):
                latest = self._status_map(identity_id)
                for task_id, actual in repairs.items():
                    if actual:
                        latest[task_id] = actual
                    else:
                        latest.pop(task_id, None)
                self._save_status_map(identity_id, latest)
        return tasks

    def load_active(self, identity_id: str) -> list[Task]:
        """Tasks still in progress (queued/running/blocked)."""
        return self.load_with_statuses(
            identity_id, {"queued", "running", "blocked"}
        )

    def load_terminal(self, identity_id: str) -> list[Task]:
        return [
            t for t in self.load_all(identity_id)
            if t.status.value in ("completed", "failed", "cancelled")
        ]

    @staticmethod
    def _task_ns(task_id: str) -> str:
        return f"{_TASK_NS}.{task_id}"
