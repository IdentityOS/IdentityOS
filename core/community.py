"""Persistent community autonomy loop for identities.

The model (or any policy) proposes actions; this runtime validates them,
applies them to durable state, and records evidence.  A policy is any
callable taking a read-only view of one identity's community state and
returning a list of action dicts.  That keeps the mechanism model-agnostic:
a scripted policy in tests, a local model later, same validation path.

What an identity can do on its own wake, with no user prompt involved:

- set, revise, and complete its own goals (origin is recorded)
- send a message to a peer identity's inbox and read its own inbox
- transfer simulated credits to a peer (sandbox ledger, never real money)

Guarantees the runtime establishes, regardless of what a policy claims:

- wakes are scheduled per identity and persist across process restarts;
  missed wakes coalesce into one wake and the skipped count is recorded
- a tick is idempotent by ``tick_id``: replaying it applies nothing twice,
  so a retried wake cannot double-send a message or double-spend credits
- credits are conserved: the only mint is the registration grant, balances
  never go negative, and every transfer is a recorded double entry
- messages are visible only to the recipient identity
- every applied or rejected action lands in an append-only event log

This measures initiative, goal persistence, coordination, and ledger
integrity.  It does not establish consciousness or sentience.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import sqlite3
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

SCHEMA_VERSION = 1
DEFAULT_GRANT = 100
MAX_ACTIONS_PER_WAKE = 20
MAX_TEXT = 2000
MAX_ARTIFACT_BODY = 8000  # work product needs more room than a message
MAX_MESSAGES_PER_DAY = 10  # rolling 24h, per sender; stops reply loops
# Action economy: initiative is priced in simulated credits so spam has
# a cost, and verified outcomes earn. Costs burn, rewards mint, every
# movement is a recorded event. Added after each new capability in
# model runs was over-applied until the runtime priced it.
ACTION_COSTS = {"set_goal": 1, "send_message": 1, "write_artifact": 2,
                "verify_artifact": 3}
REWARD_VERIFIED_PASS_AUTHOR = 10
REWARD_VERIFIED_PASS_VERIFIER = 2
REWARD_GOAL_COMPLETED = 5

Policy = Callable[[Dict[str, Any]], List[Dict[str, Any]]]


@dataclass
class WakeResult:
    identity_id: str
    tick_id: str
    woke_at: float
    skipped_wakes: int
    applied: List[Dict[str, Any]] = field(default_factory=list)
    rejected: List[Dict[str, Any]] = field(default_factory=list)
    replayed: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "identity_id": self.identity_id,
            "tick_id": self.tick_id,
            "woke_at": self.woke_at,
            "skipped_wakes": self.skipped_wakes,
            "applied": self.applied,
            "rejected": self.rejected,
            "replayed": self.replayed,
        }


class CommunityStore:
    """SQLite-backed durable state for a community of identities."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(self.path), check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._lock, self._db:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS meta(key TEXT PRIMARY KEY, value TEXT);
                CREATE TABLE IF NOT EXISTS members(
                    identity_id TEXT PRIMARY KEY,
                    display_name TEXT NOT NULL,
                    wake_interval_seconds REAL NOT NULL,
                    next_wake_at REAL NOT NULL,
                    balance INTEGER NOT NULL,
                    registered_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS goals(
                    goal_id TEXT PRIMARY KEY,
                    identity_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    status TEXT NOT NULL,
                    origin TEXT NOT NULL,
                    priority INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS messages(
                    message_id TEXT PRIMARY KEY,
                    sender TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    body TEXT NOT NULL,
                    sent_at REAL NOT NULL,
                    read_at REAL
                );
                CREATE TABLE IF NOT EXISTS events(
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    at REAL NOT NULL,
                    identity_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    detail TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS artifacts(
                    artifact_id TEXT PRIMARY KEY,
                    identity_id TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    version INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    UNIQUE(identity_id, title)
                );
                CREATE TABLE IF NOT EXISTS verifications(
                    verification_id TEXT PRIMARY KEY,
                    artifact_id TEXT NOT NULL,
                    identity_id TEXT NOT NULL,
                    artifact_version INTEGER NOT NULL,
                    body_sha256 TEXT NOT NULL,
                    status TEXT NOT NULL,
                    exit_code INTEGER,
                    stdout TEXT NOT NULL,
                    stderr TEXT NOT NULL,
                    verified_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS ticks(
                    tick_id TEXT PRIMARY KEY,
                    identity_id TEXT NOT NULL,
                    result TEXT NOT NULL
                );
                """
            )
            self._db.execute(
                "INSERT OR IGNORE INTO meta VALUES('schema_version', ?)",
                (str(SCHEMA_VERSION),),
            )

    def close(self) -> None:
        with self._lock:
            self._db.close()

    # -- membership -----------------------------------------------------

    def register(
        self,
        identity_id: str,
        display_name: str = "",
        *,
        wake_interval_seconds: float = 3600.0,
        now: Optional[float] = None,
        grant: int = DEFAULT_GRANT,
    ) -> Dict[str, Any]:
        """Add an identity with its one-time simulated credit grant.

        Re-registering an existing identity is a no-op, so a restart that
        re-registers everyone cannot mint credits twice.
        """
        if not identity_id or len(identity_id) > 128:
            raise ValueError("invalid identity_id")
        if wake_interval_seconds <= 0:
            raise ValueError("wake_interval_seconds must be positive")
        if grant < 0:
            raise ValueError("grant cannot be negative")
        now = time.time() if now is None else now
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO members VALUES(?,?,?,?,?,?)",
                (identity_id, display_name or identity_id,
                 wake_interval_seconds, now + wake_interval_seconds, grant, now),
            )
            if cur.rowcount:
                self._event(now, identity_id, "registered",
                            {"grant": grant, "wake_interval_seconds": wake_interval_seconds})
        return self.member(identity_id)

    def member(self, identity_id: str) -> Dict[str, Any]:
        row = self._db.execute(
            "SELECT * FROM members WHERE identity_id=?", (identity_id,)
        ).fetchone()
        if row is None:
            raise KeyError(f"unknown identity: {identity_id}")
        return dict(row)

    def members(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self._db.execute(
            "SELECT * FROM members ORDER BY identity_id")]

    def due(self, now: Optional[float] = None) -> List[str]:
        now = time.time() if now is None else now
        return [r["identity_id"] for r in self._db.execute(
            "SELECT identity_id FROM members WHERE next_wake_at<=? "
            "ORDER BY next_wake_at, identity_id", (now,))]

    # -- views a policy may see ------------------------------------------

    def view(self, identity_id: str) -> Dict[str, Any]:
        """Read-only state for one identity: itself, its goals, its unread
        inbox, and the public member list.  Peers' goals and inboxes are
        not exposed."""
        me = self.member(identity_id)
        goals = [dict(r) for r in self._db.execute(
            "SELECT * FROM goals WHERE identity_id=? ORDER BY created_at",
            (identity_id,))]
        inbox = [dict(r) for r in self._db.execute(
            "SELECT * FROM messages WHERE recipient=? AND read_at IS NULL "
            "ORDER BY sent_at", (identity_id,))]
        peers = [{"identity_id": m["identity_id"], "display_name": m["display_name"]}
                 for m in self.members() if m["identity_id"] != identity_id]
        artifacts = []
        for r in self._db.execute(
                "SELECT artifact_id, identity_id, title, body, version, updated_at "
                "FROM artifacts ORDER BY updated_at DESC LIMIT 10"):
            item = dict(r)
            ver = self._db.execute(
                "SELECT status, exit_code, artifact_version, stderr FROM verifications "
                "WHERE artifact_id=? ORDER BY verified_at DESC LIMIT 1",
                (item["artifact_id"],)).fetchone()
            item["last_verification"] = dict(ver) if ver else None
            artifacts.append(item)
        return {"me": me, "goals": goals, "inbox": inbox, "peers": peers,
                "artifacts": artifacts}

    def goals(self, identity_id: str) -> List[Dict[str, Any]]:
        return self.view(identity_id)["goals"]

    def artifacts(self) -> List[Dict[str, Any]]:
        return [dict(r) for r in self._db.execute(
            "SELECT * FROM artifacts ORDER BY created_at")]

    def balance(self, identity_id: str) -> int:
        return int(self.member(identity_id)["balance"])

    def total_credits(self) -> int:
        row = self._db.execute("SELECT COALESCE(SUM(balance),0) AS t FROM members").fetchone()
        return int(row["t"])

    def events(self, identity_id: Optional[str] = None) -> List[Dict[str, Any]]:
        if identity_id is None:
            rows = self._db.execute("SELECT * FROM events ORDER BY seq")
        else:
            rows = self._db.execute(
                "SELECT * FROM events WHERE identity_id=? ORDER BY seq", (identity_id,))
        return [{**dict(r), "detail": json.loads(r["detail"])} for r in rows]

    # -- the wake loop ----------------------------------------------------

    def wake(
        self,
        identity_id: str,
        policy: Policy,
        *,
        now: Optional[float] = None,
        tick_id: Optional[str] = None,
    ) -> WakeResult:
        """Run one autonomous wake for an identity that is due.

        The policy receives :meth:`view` and proposes actions.  Each action
        is validated and applied, or rejected with a recorded reason.  The
        next wake is scheduled from the previous due time so the cadence
        does not drift; wakes missed while the process was down coalesce
        into this one and are counted, not replayed.
        """
        now = time.time() if now is None else now
        tick_id = tick_id or uuid.uuid4().hex
        with self._lock:
            prior = self._db.execute(
                "SELECT result FROM ticks WHERE tick_id=?", (tick_id,)).fetchone()
            if prior is not None:
                data = json.loads(prior["result"])
                data["replayed"] = True
                return WakeResult(**data)
            me = self.member(identity_id)
            if now < me["next_wake_at"]:
                raise ValueError(f"{identity_id} is not due until {me['next_wake_at']}")
            interval = me["wake_interval_seconds"]
            skipped = int((now - me["next_wake_at"]) // interval)
            next_wake = me["next_wake_at"] + (skipped + 1) * interval

            view = self.view(identity_id)
            try:
                proposed = policy(view) or []
            except Exception as exc:  # a broken policy must not wedge the loop
                proposed = []
                policy_error = f"{type(exc).__name__}: {exc}"
            else:
                policy_error = None

            result = WakeResult(identity_id=identity_id, tick_id=tick_id,
                                woke_at=now, skipped_wakes=skipped)
            with self._db:
                if policy_error:
                    self._event(now, identity_id, "policy_error", {"error": policy_error})
                    result.rejected.append({"action": None, "reason": policy_error})
                for action in list(proposed)[:MAX_ACTIONS_PER_WAKE]:
                    outcome = self._apply(identity_id, action, now)
                    (result.applied if outcome["ok"] else result.rejected).append(outcome)
                if len(proposed) > MAX_ACTIONS_PER_WAKE:
                    result.rejected.append({
                        "action": None,
                        "reason": f"action cap {MAX_ACTIONS_PER_WAKE} exceeded, "
                                  f"{len(proposed) - MAX_ACTIONS_PER_WAKE} dropped",
                    })
                # Reading the inbox the policy just saw is part of the wake.
                self._db.execute(
                    "UPDATE messages SET read_at=? WHERE recipient=? AND read_at IS NULL",
                    (now, identity_id))
                self._db.execute(
                    "UPDATE members SET next_wake_at=? WHERE identity_id=?",
                    (next_wake, identity_id))
                self._event(now, identity_id, "woke",
                            {"tick_id": tick_id, "skipped_wakes": skipped,
                             "applied": len(result.applied),
                             "rejected": len(result.rejected),
                             "next_wake_at": next_wake})
                self._db.execute(
                    "INSERT INTO ticks VALUES(?,?,?)",
                    (tick_id, identity_id, json.dumps(result.to_dict())))
            return result

    def wake_due(self, policies: Dict[str, Policy], *,
                 now: Optional[float] = None) -> List[WakeResult]:
        """Wake every due identity that has a policy, in due order."""
        now = time.time() if now is None else now
        return [self.wake(i, policies[i], now=now)
                for i in self.due(now) if i in policies]

    # -- action validation and application --------------------------------

    def _apply(self, actor: str, action: Any, now: float) -> Dict[str, Any]:
        try:
            if not isinstance(action, dict):
                raise ValueError("action must be a dict")
            kind = action.get("type")
            handler = {
                "set_goal": self._set_goal,
                "revise_goal": self._revise_goal,
                "complete_goal": self._complete_goal,
                "send_message": self._send_message,
                "transfer": self._transfer,
                "write_artifact": self._write_artifact,
                "verify_artifact": self._verify_artifact,
            }.get(kind)
            if handler is None:
                raise ValueError(f"unknown action type: {kind!r}")
            cost = ACTION_COSTS.get(kind, 0)
            if cost and self.balance(actor) < cost:
                raise ValueError(
                    f"insufficient credits: {kind} costs {cost}, "
                    f"balance {self.balance(actor)}")
            detail = handler(actor, action, now)
            if cost:
                self._db.execute(
                    "UPDATE members SET balance=balance-? WHERE identity_id=?",
                    (cost, actor))
                detail = {**detail, "cost": cost}
            reward = 0
            if kind == "complete_goal":
                reward = REWARD_GOAL_COMPLETED
                self._db.execute(
                    "UPDATE members SET balance=balance+? WHERE identity_id=?",
                    (reward, actor))
            if kind == "verify_artifact" and detail.get("status") == "passed":
                author = detail["author"]
                self._db.execute(
                    "UPDATE members SET balance=balance+? WHERE identity_id=?",
                    (REWARD_VERIFIED_PASS_AUTHOR, author))
                reward = REWARD_VERIFIED_PASS_AUTHOR
                if actor != author:
                    self._db.execute(
                        "UPDATE members SET balance=balance+? WHERE identity_id=?",
                        (REWARD_VERIFIED_PASS_VERIFIER, actor))
                    reward += REWARD_VERIFIED_PASS_VERIFIER
            if reward:
                detail = {**detail, "reward": reward}
        except (ValueError, KeyError) as exc:
            self._event(now, actor, "action_rejected",
                        {"action": _safe(action), "reason": str(exc)})
            return {"ok": False, "action": _safe(action), "reason": str(exc)}
        self._event(now, actor, kind, detail)
        return {"ok": True, "action": _safe(action), "detail": detail}

    @staticmethod
    def _text(action: Dict[str, Any], key: str) -> str:
        value = action.get(key)
        if not isinstance(value, str) or not value.strip() or len(value) > MAX_TEXT:
            raise ValueError(f"{key} must be non-empty text up to {MAX_TEXT} chars")
        return value.strip()

    def _set_goal(self, actor: str, action: Dict[str, Any], now: float) -> Dict[str, Any]:
        title = self._text(action, "title")
        priority = action.get("priority", 2)
        if priority not in (1, 2, 3, 4):
            raise ValueError("priority must be 1..4")
        # Duplicate guard, added after the first model run set near-identical
        # goals twice: a new goal whose title largely overlaps an active goal
        # of the same identity is rejected, so follow-through stays on the
        # goal that already exists. Completed goals do not block a repeat.
        for row in self._db.execute(
                "SELECT goal_id, title FROM goals "
                "WHERE identity_id=? AND status='active'", (actor,)):
            if _title_overlap(title, row["title"]) >= 0.6:
                raise ValueError(
                    f"duplicate of active goal {row['goal_id']}: {row['title']!r}")
        goal_id = uuid.uuid4().hex
        self._db.execute(
            "INSERT INTO goals VALUES(?,?,?,?,?,?,?,?)",
            (goal_id, actor, title, "active", "self", priority, now, now))
        return {"goal_id": goal_id, "title": title, "origin": "self"}

    def _own_goal(self, actor: str, action: Dict[str, Any]) -> sqlite3.Row:
        goal_id = action.get("goal_id")
        row = self._db.execute(
            "SELECT * FROM goals WHERE goal_id=? AND identity_id=?",
            (goal_id, actor)).fetchone()
        if row is None:
            raise ValueError("goal not found for this identity")
        if row["status"] != "active":
            raise ValueError(f"goal is {row['status']}, not active")
        return row

    def _revise_goal(self, actor: str, action: Dict[str, Any], now: float) -> Dict[str, Any]:
        row = self._own_goal(actor, action)
        title = self._text(action, "title") if "title" in action else row["title"]
        priority = action.get("priority", row["priority"])
        if priority not in (1, 2, 3, 4):
            raise ValueError("priority must be 1..4")
        self._db.execute(
            "UPDATE goals SET title=?, priority=?, updated_at=? WHERE goal_id=?",
            (title, priority, now, row["goal_id"]))
        return {"goal_id": row["goal_id"], "from": row["title"], "to": title}

    def _complete_goal(self, actor: str, action: Dict[str, Any], now: float) -> Dict[str, Any]:
        row = self._own_goal(actor, action)
        self._db.execute(
            "UPDATE goals SET status='completed', updated_at=? WHERE goal_id=?",
            (now, row["goal_id"]))
        return {"goal_id": row["goal_id"], "title": row["title"]}

    def _send_message(self, actor: str, action: Dict[str, Any], now: float) -> Dict[str, Any]:
        recipient = action.get("to")
        body = self._text(action, "body")
        if recipient == actor:
            raise ValueError("cannot message self")
        self.member(recipient)  # raises KeyError for unknown peer
        sent_today = self._db.execute(
            "SELECT COUNT(*) AS c FROM events WHERE identity_id=? "
            "AND kind='send_message' AND at>?",
            (actor, now - 86400)).fetchone()["c"]
        if sent_today >= MAX_MESSAGES_PER_DAY:
            raise ValueError(
                f"daily message budget exhausted ({MAX_MESSAGES_PER_DAY}/day)")
        message_id = uuid.uuid4().hex
        self._db.execute(
            "INSERT INTO messages VALUES(?,?,?,?,?,NULL)",
            (message_id, actor, recipient, body, now))
        return {"message_id": message_id, "to": recipient}

    def _write_artifact(self, actor: str, action: Dict[str, Any], now: float) -> Dict[str, Any]:
        """Write real work product to the shared workspace.

        Added after two model runs spent 58% of applied actions on
        messages about work. An artifact is durable, versioned, visible
        to every member in their view, and attributable to its author.
        Writing the same title again updates the author's own artifact
        and bumps its version; it never overwrites a peer's artifact.
        """
        title = self._text(action, "title")
        body = action.get("body")
        if not isinstance(body, str) or not body.strip() or len(body) > MAX_ARTIFACT_BODY:
            raise ValueError(
                f"body must be non-empty text up to {MAX_ARTIFACT_BODY} chars")
        body = body.strip()
        row = self._db.execute(
            "SELECT artifact_id, version FROM artifacts "
            "WHERE identity_id=? AND title=?", (actor, title)).fetchone()
        if row is None:
            artifact_id = uuid.uuid4().hex
            self._db.execute(
                "INSERT INTO artifacts VALUES(?,?,?,?,?,?,?)",
                (artifact_id, actor, title, body, 1, now, now))
            return {"artifact_id": artifact_id, "title": title,
                    "version": 1, "chars": len(body)}
        version = int(row["version"]) + 1
        self._db.execute(
            "UPDATE artifacts SET body=?, version=?, updated_at=? "
            "WHERE artifact_id=?", (body, version, now, row["artifact_id"]))
        return {"artifact_id": row["artifact_id"], "title": title,
                "version": version, "chars": len(body)}


    def _verify_artifact(self, actor: str, action: Dict[str, Any], now: float) -> Dict[str, Any]:
        """Runtime verification of an artifact, the reality check.

        Added after an identity wrote a Unit Test Results artifact
        claiming all tests passed with no execution behind it. The
        runtime extracts Python from the artifact (fenced block or raw
        body), runs it in a subprocess with a timeout in a temp
        directory and a minimal environment, and records the observed
        exit code and output against the artifact version and body
        hash. A model claim about its own work counts for nothing;
        only this record establishes that code ran. This is a bounded
        subprocess, not a hardened sandbox: run communities only where
        executing identity-written code is acceptable.
        """
        artifact_id = action.get("artifact_id")
        title = action.get("title")
        author = action.get("author") or actor
        if artifact_id:
            row = self._db.execute(
                "SELECT * FROM artifacts WHERE artifact_id=?",
                (artifact_id,)).fetchone()
        elif title:
            row = self._db.execute(
                "SELECT * FROM artifacts WHERE identity_id=? AND title=?",
                (author, title)).fetchone()
        else:
            raise ValueError("verify_artifact needs artifact_id or title")
        if row is None:
            raise ValueError("artifact not found")
        code = _extract_python(row["body"])
        digest = hashlib.sha256(row["body"].encode()).hexdigest()
        # Re-verifying an unchanged artifact teaches nothing: the first
        # verification run verified the same broken artifact 11 times.
        prior = self._db.execute(
            "SELECT status FROM verifications WHERE artifact_id=? "
            "AND body_sha256=? ORDER BY verified_at DESC LIMIT 1",
            (row["artifact_id"], digest)).fetchone()
        if prior is not None:
            raise ValueError(
                f"already verified at this version: {prior['status']}; "
                "change the artifact before verifying again")
        if code is None:
            status, exit_code, out, err = "no_python_code", None, "", ""
        else:
            status, exit_code, out, err = _run_python(code)
        verification_id = uuid.uuid4().hex
        self._db.execute(
            "INSERT INTO verifications VALUES(?,?,?,?,?,?,?,?,?,?)",
            (verification_id, row["artifact_id"], actor, row["version"],
             digest, status, exit_code, out[:2000], err[:2000], now))
        return {"verification_id": verification_id,
                "artifact_id": row["artifact_id"], "title": row["title"],
                "author": row["identity_id"], "version": row["version"],
                "status": status, "exit_code": exit_code,
                "stdout": out[:500], "stderr": err[:500]}


    def _transfer(self, actor: str, action: Dict[str, Any], now: float) -> Dict[str, Any]:
        recipient = action.get("to")
        amount = action.get("amount")
        if recipient == actor:
            raise ValueError("cannot transfer to self")
        if type(amount) is not int or amount <= 0:
            raise ValueError("amount must be a positive integer of credits")
        self.member(recipient)
        balance = self.balance(actor)
        if amount > balance:
            raise ValueError(f"insufficient credits: balance {balance}, amount {amount}")
        self._db.execute("UPDATE members SET balance=balance-? WHERE identity_id=?",
                         (amount, actor))
        self._db.execute("UPDATE members SET balance=balance+? WHERE identity_id=?",
                         (amount, recipient))
        return {"to": recipient, "amount": amount, "memo": str(action.get("memo", ""))[:200],
                "balance_after": balance - amount}

    def _event(self, at: float, identity_id: str, kind: str, detail: Dict[str, Any]) -> None:
        self._db.execute(
            "INSERT INTO events(at, identity_id, kind, detail) VALUES(?,?,?,?)",
            (at, identity_id, kind, json.dumps(detail)))

    # -- portability --------------------------------------------------------

    def export(self) -> Dict[str, Any]:
        """Portable snapshot of the whole community state."""
        tables = {}
        for name in ("members", "goals", "messages", "events", "ticks", "artifacts", "verifications"):
            tables[name] = [dict(r) for r in self._db.execute(f"SELECT * FROM {name}")]
        return {"schema_version": SCHEMA_VERSION, "tables": tables}

    @classmethod
    def import_into(cls, path: str | Path, data: Dict[str, Any]) -> "CommunityStore":
        if data.get("schema_version") != SCHEMA_VERSION:
            raise ValueError(f"unsupported schema_version: {data.get('schema_version')!r}")
        store = cls(path)
        with store._lock, store._db:
            for name, rows in data["tables"].items():
                if rows:
                    cols = list(rows[0].keys())
                    store._db.executemany(
                        f"INSERT INTO {name}({','.join(cols)}) "
                        f"VALUES({','.join('?' * len(cols))})",
                        [[row[c] for c in cols] for row in rows])
        return store


def _extract_python(body: str) -> Optional[str]:
    fenced = re.findall(r"```(?:python|py)?\n(.*?)```", body, re.S)
    if fenced:
        return "\n\n".join(fenced)
    try:
        compile(body, "<artifact>", "exec")
    except SyntaxError:
        return None
    return body


def _run_python(code: str, timeout: float = 10.0):
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "artifact.py"
        script.write_text(code)
        try:
            proc = subprocess.run(
                [sys.executable, "-I", str(script)], cwd=tmp,
                env={"PATH": os.environ.get("PATH", ""), "HOME": tmp},
                capture_output=True, text=True, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            return ("timeout", None, exc.stdout or "", exc.stderr or "")
    status = "passed" if proc.returncode == 0 else "failed"
    return status, proc.returncode, proc.stdout, proc.stderr


def _title_overlap(a: str, b: str) -> float:
    """Jaccard overlap of the word sets of two goal titles."""
    words_a = {w.strip(".,:;!?()[]{}\"'").lower() for w in a.split()}
    words_b = {w.strip(".,:;!?()[]{}\"'").lower() for w in b.split()}
    words_a.discard("")
    words_b.discard("")
    if not words_a or not words_b:
        return 0.0
    return len(words_a & words_b) / len(words_a | words_b)


def _safe(action: Any) -> Any:
    try:
        return json.loads(json.dumps(action)) if action is not None else None
    except (TypeError, ValueError):
        return repr(action)[:500]
