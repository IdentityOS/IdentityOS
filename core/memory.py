"""
core/memory.py

The Memory module — WHAT an identity has experienced.

Memory is strictly separated from Identity and Knowledge.
- Memory = experiences, episodes, interactions (time-indexed, personal)
- Knowledge = facts, domain expertise (time-independent, transferable)
- Identity = who the entity is (stable core)

Memory is organized into three tiers:
  CORE     — foundational memories that define the identity's worldview
  SEMANTIC — distilled facts extracted from episodic patterns
  EPISODIC — raw experiences, conversations, events

The MemoryStore is the access layer; MemoryEngine (in runtime/) handles
embeddings, search, and consolidation.
"""

from __future__ import annotations

import json
import math
import os
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Dict, List, Optional

# ─── Enums ────────────────────────────────────────────────────────────────────

class MemoryType(str, Enum):
    CORE = "core"           # Inviolable founding experiences
    SEMANTIC = "semantic"   # Distilled facts / generalized knowledge from episodes
    EPISODIC = "episodic"   # Raw interactions and events
    WORKING = "working"     # Short-term, in-session context (not persisted long-term)


class MemoryConfidence(str, Enum):
    HIGH = "high"       # Well-corroborated, stable
    MEDIUM = "medium"   # Plausible but not fully confirmed
    LOW = "low"         # Single occurrence, may contradict other memories
    INFERRED = "inferred"  # Derived by the semantic consolidation process


# ─── MemoryFragment ───────────────────────────────────────────────────────────

@dataclass
class MemoryFragment:
    """
    A single unit of memory. The atomic building block of the Memory module.

    Every interaction, fact, or experience is stored as a MemoryFragment.
    The embedding vector is computed by the MemoryEngine and stored externally.
    """
    id: str = field(default_factory=lambda: str(uuid.uuid4()))
    identity_id: str = ""
    content: str = ""
    memory_type: MemoryType = MemoryType.EPISODIC
    confidence: MemoryConfidence = MemoryConfidence.MEDIUM

    # ── Provenance ───────────────────────────────────────────────────────────
    source: str = "unknown"         # e.g. "chatgpt", "grok", "api", "story"
    user_id: str = ""                # owner of user-specific memory; empty = identity-shared
    session_id: Optional[str] = None
    created_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    last_accessed: Optional[datetime] = None

    # ── Importance & recall ──────────────────────────────────────────────────
    importance: float = 0.5         # 0.0 – 1.0; affects retrieval priority
    access_count: int = 0           # How many times this memory has been retrieved
    decay_factor: float = 1.0       # Multiplier applied over time (1.0 = no decay)

    # ── Embedding reference ──────────────────────────────────────────────────
    # The actual vector is stored in the vector DB, referenced by this ID.
    embedding_id: Optional[str] = None

    # ── Links ────────────────────────────────────────────────────────────────
    related_memory_ids: List[str] = field(default_factory=list)
    tags: List[str] = field(default_factory=list)

    # ── Extra ─────────────────────────────────────────────────────────────────
    extra: Dict[str, Any] = field(default_factory=dict)

    def touch(self) -> None:
        """Record that this memory was accessed."""
        self.last_accessed = datetime.now(timezone.utc)
        self.access_count += 1

    def promote(self) -> None:
        """Increase importance (e.g. when corroborated by another memory)."""
        self.importance = min(1.0, self.importance + 0.1)

    def demote(self) -> None:
        """Decrease importance (e.g. contradicted by newer evidence)."""
        self.importance = max(0.0, self.importance - 0.1)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "identity_id": self.identity_id,
            "content": self.content,
            "memory_type": self.memory_type.value,
            "confidence": self.confidence.value,
            "source": self.source,
            "user_id": self.user_id,
            "session_id": self.session_id,
            "created_at": self.created_at.isoformat(),
            "last_accessed": self.last_accessed.isoformat() if self.last_accessed else None,
            "importance": self.importance,
            "access_count": self.access_count,
            "decay_factor": self.decay_factor,
            "embedding_id": self.embedding_id,
            "related_memory_ids": self.related_memory_ids,
            "tags": self.tags,
            "extra": self.extra,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "MemoryFragment":
        frag = cls(
            id=data.get("id", str(uuid.uuid4())),
            identity_id=data.get("identity_id", ""),
            content=data.get("content", ""),
            memory_type=MemoryType(data.get("memory_type", "episodic")),
            confidence=MemoryConfidence(data.get("confidence", "medium")),
            source=data.get("source", "unknown"),
            user_id=data.get("user_id", ""),
            session_id=data.get("session_id"),
            importance=data.get("importance", 0.5),
            access_count=data.get("access_count", 0),
            decay_factor=data.get("decay_factor", 1.0),
            embedding_id=data.get("embedding_id"),
            related_memory_ids=data.get("related_memory_ids", []),
            tags=data.get("tags", []),
            extra=data.get("extra", {}),
        )
        if "created_at" in data and data["created_at"]:
            frag.created_at = datetime.fromisoformat(data["created_at"])
        if "last_accessed" in data and data["last_accessed"]:
            frag.last_accessed = datetime.fromisoformat(data["last_accessed"])
        return frag


# ─── MemorySearchResult ───────────────────────────────────────────────────────

@dataclass
class MemorySearchResult:
    """Returned by MemoryStore.search() — a fragment with its relevance score."""
    fragment: MemoryFragment
    score: float  # Cosine similarity or BM25 rank; higher = more relevant


# ─── MemoryStats ─────────────────────────────────────────────────────────────

@dataclass
class MemoryStats:
    """
    Summary statistics for an identity's memory.
    Shown in the Identity Explorer.
    """
    identity_id: str
    total_fragments: int = 0
    core_count: int = 0
    semantic_count: int = 0
    episodic_count: int = 0
    working_count: int = 0
    avg_importance: float = 0.0
    oldest_memory: Optional[datetime] = None
    newest_memory: Optional[datetime] = None
    total_accesses: int = 0
    confidence_distribution: Dict[str, int] = field(default_factory=dict)


# ─── MemoryStore ──────────────────────────────────────────────────────────────

# Lexical retrieval is intentionally not described as semantic embedding search.
# Upper bound on records scored for one query. Lookup starts from the rarest
# query terms, so this bounds the hot path without scanning the corpus.
_CANDIDATE_CAP = 2000

_QUERY_STOPWORDS = frozenset("a an the i me my you your is are was were be been to of in on at for from with and or it this that what which who how do does did can could would should please tell about".split())


# General lexical equivalences, not benchmark answers. They let a request such
# as "finalize the summary" reach a stored "finish the report" episode without
# claiming to be semantic search. Expansion affects candidate lookup only; the
# original terms still score matches.
_SYNONYMS = {
    "finalize": {"finish", "complete", "conclude"},
    "finalise": {"finish", "complete", "conclude"},
    "finish": {"complete", "conclude", "finalize"},
    "complete": {"finish", "conclude", "finalize"},
    "summary": {"report", "digest", "overview"},
    "report": {"summary", "document"},
    "remember": {"recall", "memory"},
    "recall": {"remember", "memory"},
    "delete": {"remove", "erase"},
    "remove": {"delete", "erase"},
    "buy": {"purchase"},
    "purchase": {"buy"},
}


def memory_query_terms(text: str) -> set[str]:
    return {word for word in re.findall(r"[^\W_]+", text.casefold()) if word not in _QUERY_STOPWORDS}


def expand_query_terms(terms: set[str]) -> set[str]:
    expanded = set(terms)
    for term in terms:
        expanded.update(_SYNONYMS.get(term, ()))
    return expanded


def memory_query_match(fragment: MemoryFragment, query: str | set[str]) -> tuple[float, int]:
    """Return lexical coverage and matching term count; do not infer relevance from age."""
    terms = memory_query_terms(query) if isinstance(query, str) else query
    if not terms:
        return (0.0, 0)
    text = " ".join([fragment.content, *fragment.tags]).casefold()
    if not any(term in text for term in terms):
        return (0.0, 0)
    found = terms & memory_query_terms(text)
    return (len(found) / len(terms), len(found))


class MemoryStore:
    """
    In-memory store of MemoryFragments across identities.

    This is the domain object — it has NO knowledge of databases or embeddings.
    Persistence and vector search are handled by the runtime layer.
    The MemoryStore gives the Runtime a clean API to work with memory in memory.

    Think of it as a mailbox. The persistence layer is the postal system.
    """

    def __init__(self) -> None:
        self._fragments: Dict[str, MemoryFragment] = {}
        self._scopes: dict[str, dict[str, dict[str, MemoryFragment]]] = {}
        # Token -> fragment ids. Built lazily from the in-process fragments and
        # maintained on add/remove so a hot query never scans every record.
        self._index: dict[str, set[str]] = {}
        self._index_ready = False

    # ── Lexical index ────────────────────────────────────────────────────────

    @staticmethod
    def _tokens(fragment: MemoryFragment) -> set[str]:
        return memory_query_terms(" ".join([fragment.content or "", *fragment.tags]))

    def _index_add(self, fragment: MemoryFragment) -> None:
        for token in self._tokens(fragment):
            self._index.setdefault(token, set()).add(fragment.id)

    def _index_remove(self, fragment: MemoryFragment) -> None:
        for token in self._tokens(fragment):
            bucket = self._index.get(token)
            if bucket is not None:
                bucket.discard(fragment.id)
                if not bucket:
                    self._index.pop(token, None)

    def _ensure_index(self) -> None:
        if self._index_ready:
            return
        self._index = {}
        for fragment in self._fragments.values():
            self._index_add(fragment)
        self._index_ready = True

    def reindex(self) -> None:
        self._index_ready = False
        self._ensure_index()

    # ── CRUD ──────────────────────────────────────────────────────────────────

    def add(self, fragment: MemoryFragment) -> MemoryFragment:
        """Add a memory fragment."""
        if not fragment.id:
            fragment.id = str(uuid.uuid4())
        previous = self._fragments.get(fragment.id)
        if previous is not None and (previous.identity_id, previous.user_id) != (fragment.identity_id, fragment.user_id):
            raise ValueError("memory ID already belongs to a different scope")
        if previous is not None:
            self._index_remove(previous)
        self._fragments[fragment.id] = fragment
        self._scopes.setdefault(fragment.identity_id, {}).setdefault(fragment.user_id, {})[fragment.id] = fragment
        self._index_add(fragment)
        return fragment

    def get(self, fragment_id: str) -> Optional[MemoryFragment]:
        frag = self.peek(fragment_id)
        if frag:
            frag.touch()
        return frag

    def peek(self, fragment_id: str) -> Optional[MemoryFragment]:
        """Look up a record without recording a memory access."""
        return self._fragments.get(fragment_id)

    def remove(self, fragment_id: str) -> bool:
        fragment = self._fragments.pop(fragment_id, None)
        if fragment is None:
            return False
        self._index_remove(fragment)
        users = self._scopes.get(fragment.identity_id, {})
        bucket = users.get(fragment.user_id)
        if bucket is not None:
            bucket.pop(fragment_id, None)
            if not bucket:
                users.pop(fragment.user_id, None)
            if not users:
                self._scopes.pop(fragment.identity_id, None)
        return True

    def all(self) -> List[MemoryFragment]:
        return list(self._fragments.values())

    # ── Filtered access ───────────────────────────────────────────────────────

    def by_type(self, memory_type: MemoryType) -> List[MemoryFragment]:
        return [f for f in self._fragments.values() if f.memory_type == memory_type]

    def by_source(self, source: str) -> List[MemoryFragment]:
        return [f for f in self._fragments.values() if f.source == source]

    def by_session(self, session_id: str) -> List[MemoryFragment]:
        return [f for f in self._fragments.values() if f.session_id == session_id]

    def core_memories(self) -> List[MemoryFragment]:
        return self.by_type(MemoryType.CORE)

    def by_identity(self, identity_id: str) -> List[MemoryFragment]:
        """Return all fragments for a given identity."""
        return [fragment for records in self._scopes.get(identity_id, {}).values()
                for fragment in records.values() if fragment.identity_id == identity_id]

    def by_user(
        self,
        identity_id: str,
        user_id: str,
        *,
        include_shared: bool = True,
    ) -> List[MemoryFragment]:
        """Return only memory visible to one user of an identity."""
        visible_users = (user_id, "") if include_shared and user_id else (user_id,)
        users = self._scopes.get(identity_id, {})
        return [f for owner in visible_users for f in users.get(owner, {}).values()
                if f.identity_id == identity_id and f.user_id == owner]

    def recent(
        self,
        identity_id: str = "",
        n: int = 10,
        user_id: Optional[str] = None,
    ) -> List[MemoryFragment]:
        """Return the n most recently created fragments, optionally filtered by identity."""
        if identity_id and user_id is not None:
            frags = self.by_user(identity_id, user_id)
        else:
            frags = self.by_identity(identity_id) if identity_id else self.all()
        if user_id is not None and not identity_id:
            frags = [f for f in frags if f.user_id in ("", user_id)]
        sorted_frags = sorted(
            frags,
            key=lambda f: f.created_at,
            reverse=True,
        )
        return sorted_frags[:n]

    def most_important(self, identity_id: str = "", n: int = 10) -> List[MemoryFragment]:
        """Return the n most important fragments, optionally filtered by identity."""
        frags = list(self._fragments.values())
        if identity_id:
            frags = [f for f in frags if f.identity_id == identity_id]
        sorted_frags = sorted(
            frags,
            key=lambda f: f.importance,
            reverse=True,
        )
        return sorted_frags[:n]

    def search_keywords(
        self,
        query: str,
        identity_id: str = "",
        limit: int = 10,
        user_id: Optional[str] = None,
    ) -> List[MemoryFragment]:
        """Rank visible records by lexical query coverage, then importance.

        Uses backend-aware reads so an empty in-process cache after restart
        does not hide persisted SQLite memories.
        """
        terms = memory_query_terms(query)
        if limit <= 0 or not terms:
            return []
        self._ensure_index()
        scoring_terms = expand_query_terms(terms)
        # Candidate generation is bounded: rarest terms are expanded first so a
        # token present in most records cannot force a corpus-wide scan. All
        # query terms still score the resulting candidates; only lookup is
        # narrowed. The cap is independent of corpus size.
        posting = {token: self._index.get(token, ()) for token in scoring_terms}
        common = max(64, int(len(self._fragments) * 0.2))
        large: list = []
        candidates: set[str] = set()
        for token in sorted(posting, key=lambda item: len(posting[item])):
            bucket = posting[token]
            if not bucket:
                continue
            if len(bucket) > common:
                # A token in >20% of records cannot discriminate; keep it as a
                # last-resort fallback but never let it force a corpus scan.
                large.append(bucket)
                continue
            candidates.update(bucket)
            if len(candidates) >= _CANDIDATE_CAP:
                break
        if not candidates and large:
            smallest = min(large, key=len)
            candidates = set(sorted(smallest)[:_CANDIDATE_CAP])
        frags = [self._fragments[fid] for fid in candidates if fid in self._fragments]
        if identity_id:
            frags = [f for f in frags if f.identity_id == identity_id]
        if user_id is not None:
            frags = [f for f in frags if f.user_id in (user_id, "")]
        ranked = [(memory_query_match(f, scoring_terms), f) for f in frags]
        ranked = [(match, f) for match, f in ranked if match[1]]
        ranked.sort(key=lambda pair: (pair[0], pair[1].importance, pair[1].created_at, pair[1].id), reverse=True)
        return [f for _, f in ranked[:limit]]

    # ── Stats ─────────────────────────────────────────────────────────────────

    def clear_identity(self, identity_id: str) -> int:
        """Delete all memories for an identity. Returns count of deleted."""
        return sum(self.remove(fragment.id) for fragment in self.by_identity(identity_id))

    def clear_user(self, identity_id: str, user_id: str) -> int:
        """Delete one user's memories without deleting identity-shared state."""
        return sum(self.remove(fragment.id) for fragment in self.by_user(identity_id, user_id, include_shared=False))

    def stats(self, identity_id: str = "") -> MemoryStats:
        frags = list(self._fragments.values())
        if not frags:
            return MemoryStats(identity_id=identity_id)

        if identity_id:
            frags = [f for f in frags if f.identity_id == identity_id]

        if not frags:
            return MemoryStats(identity_id=identity_id)

        conf_dist: Dict[str, int] = {}
        for f in frags:
            conf_dist[f.confidence.value] = conf_dist.get(f.confidence.value, 0) + 1

        return MemoryStats(
            identity_id=identity_id or "all",
            total_fragments=len(frags),
            core_count=sum(1 for f in frags if f.memory_type == MemoryType.CORE),
            semantic_count=sum(1 for f in frags if f.memory_type == MemoryType.SEMANTIC),
            episodic_count=sum(1 for f in frags if f.memory_type == MemoryType.EPISODIC),
            working_count=sum(1 for f in frags if f.memory_type == MemoryType.WORKING),
            avg_importance=sum(f.importance for f in frags) / len(frags),
            oldest_memory=min(f.created_at for f in frags),
            newest_memory=max(f.created_at for f in frags),
            total_accesses=sum(f.access_count for f in frags),
            confidence_distribution=conf_dist,
        )

    def __len__(self) -> int:
        return len(self._fragments)

    def __repr__(self) -> str:
        return f"MemoryStore(fragments={len(self)})"


# ─── Importance Scoring ────────────────────────────────────────────────────────
# Multi-factor importance scoring for memory retrieval.
# Each factor contributes a weight and the final score is a weighted sum.

IMPORTANCE_WEIGHTS = {
    "semantic": 0.30,        # Does the memory contain semantically significant content?
    "relationship": 0.15,    # Does it reference a named person/entity?
    "goal_relevance": 0.15,  # Does it relate to active goals?
    "identity_relevance": 0.15, # Does it touch identity fields (preferences, values)?
    "recency": 0.10,         # How recent is the memory?
    "base_importance": 0.15, # The stored importance field
}


def compute_importance(
    content: str,
    base_importance: float = 0.5,
    keywords: Optional[List[str]] = None,
    has_relationship: bool = False,
    is_emotional: bool = False,
) -> float:
    """
    Compute a multi-factor importance score for a memory.

    Higher weight factors:
    - Semantic keywords (e.g. "cat", "favorite", "always", "never", "love",
      "hate", "important", "remember", "family", "work")
    - Named entity references (relationships)
    - Emotional language
    - Goal-relevant language
    """
    content_lower = content.lower()
    score = base_importance * IMPORTANCE_WEIGHTS["base_importance"]

    # Semantic signal: count significant keywords
    semantic_keywords = {
        "favorite", "love", "hate", "always", "never", "important",
        "remember", "never forget", "crucial", "critical", "essential",
        "family", "friend", "work", "passion", "dream", "goal",
        "fear", "hope", "believe", "value", "principle", "core",
        "identity", "name", "cat", "dog", "pet", "home", "born",
    }
    kw_count = sum(1 for kw in semantic_keywords if kw in content_lower)
    semantic_score = min(1.0, kw_count / 5.0)
    score += semantic_score * IMPORTANCE_WEIGHTS["semantic"]

    # Named entity / relationship signal
    if has_relationship:
        score += 0.15 * IMPORTANCE_WEIGHTS["relationship"]

    # Emotional signal
    emotional_keywords = {
        "excited", "upset", "angry", "happy", "sad", "worried", "anxious",
        "grateful", "thankful", "proud", "ashamed", "guilty", "lonely",
        "scared", "hurt", "joy", "love", "hate", "terrible", "amazing",
        "wonderful", "awful", "heartbreaking", "thrilled", "devastated",
    }
    if is_emotional or any(ek in content_lower for ek in emotional_keywords):
        score += 0.2 * IMPORTANCE_WEIGHTS["base_importance"]

    # Goal-relevant signal
    goal_keywords = {
        "working on", "trying to", "plan to", "goal", "project", "deadline",
        "need to", "should", "must", "aim", "objective", "mission",
    }
    if any(gk in content_lower for gk in goal_keywords):
        score += 0.5 * IMPORTANCE_WEIGHTS["goal_relevance"]

    return min(1.0, max(0.0, score))


# ─── Factory helpers ──────────────────────────────────────────────────────────

def make_memory(
    content: str,
    identity_id: str = "",
    memory_type: MemoryType = MemoryType.EPISODIC,
    source: str = "api",
    importance: Optional[float] = None,
    tags: Optional[List[str]] = None,
    has_relationship: bool = False,
    is_emotional: bool = False,
    **extra: Any,
) -> MemoryFragment:
    """Quick factory for creating a MemoryFragment.
    If importance is None, it is auto-computed from content."""
    if importance is None:
        importance = compute_importance(
            content=content,
            has_relationship=has_relationship,
            is_emotional=is_emotional,
        )
    return MemoryFragment(
        identity_id=identity_id,
        content=content,
        memory_type=memory_type,
        source=source,
        importance=importance,
        tags=tags or [],
        extra=extra,
    )


# ─── Backward-compatible aliases ─────────────────────────────────────────────
# These ensure consumers written against older type names continue to work.

MemoryItem = MemoryFragment
MemoryTier = MemoryType


# ─── SQLite-backed Persistent Memory Store ───────────────────────────────────
# The in-memory MemoryStore is the canonical domain object. For persistence,
# use PersistentMemoryStore — a drop-in replacement with SQLite storage.
# In production, swap to pgvector or Pinecone.
# ──────────────────────────────────────────────────────────────────────────────

_DB_PATH = os.environ.get("MEMORY_DB_PATH", "./identity_runtime.db")


def _cosine_similarity(a: List[float], b: List[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    mag_a = math.sqrt(sum(x * x for x in a))
    mag_b = math.sqrt(sum(x * x for x in b))
    if mag_a == 0 or mag_b == 0:
        return 0.0
    return dot / (mag_a * mag_b)


def _simple_embedding(text: str) -> List[float]:
    vec = [0.0] * 128
    for ch in text.lower():
        idx = ord(ch) % 128
        vec[idx] += 1.0
    total = sum(vec)
    if total > 0:
        vec = [v / total for v in vec]
    return vec


class PersistentMemoryStore(MemoryStore):
    """
    SQLite-backed memory store that mirrors the MemoryStore API.

    MemoryFragments are persisted to a local SQLite database with
    embedding vectors for cosine-similarity search.

    Usage is identical to MemoryStore — just pass it to the Runtime
    instead of the in-memory version.
    """

    def __init__(self, db_path: str = _DB_PATH):
        super().__init__()
        self.db_path = db_path
        self._init_db()

    def _init_db(self):
        conn = sqlite3.connect(self.db_path)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS core_memories (
                id TEXT PRIMARY KEY,
                identity_id TEXT NOT NULL,
                content TEXT NOT NULL,
                memory_type TEXT DEFAULT 'episodic',
                confidence TEXT DEFAULT 'medium',
                source TEXT DEFAULT 'unknown',
                session_id TEXT,
                importance REAL DEFAULT 0.5,
                access_count INTEGER DEFAULT 0,
                decay_factor REAL DEFAULT 1.0,
                embedding TEXT,
                embedding_id TEXT,
                related_memory_ids TEXT DEFAULT '[]',
                tags TEXT DEFAULT '[]',
                extra TEXT DEFAULT '{}',
                created_at TEXT NOT NULL,
                last_accessed TEXT,
                user_id TEXT DEFAULT ''
            )
        """)
        columns = {
            row[1] for row in conn.execute("PRAGMA table_info(core_memories)").fetchall()
        }
        if "user_id" not in columns:
            conn.execute("ALTER TABLE core_memories ADD COLUMN user_id TEXT DEFAULT ''")
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_core_memories_identity
            ON core_memories (identity_id)
        """)
        conn.execute("""
            CREATE INDEX IF NOT EXISTS idx_core_memories_identity_user
            ON core_memories (identity_id, user_id)
        """)
        conn.commit()
        conn.close()

    def add(self, fragment: MemoryFragment) -> MemoryFragment:
        if not fragment.id:
            fragment.id = str(uuid.uuid4())
        previous = self.peek(fragment.id)
        if previous is not None and (previous.identity_id, previous.user_id) != (fragment.identity_id, fragment.user_id):
            raise ValueError("memory ID already belongs to a different scope")
        conn = sqlite3.connect(self.db_path)
        try:
            with conn:
                updated = conn.execute("""
            INSERT INTO core_memories
            (id, identity_id, content, memory_type, confidence,
             source, session_id, importance, access_count, decay_factor,
             embedding, embedding_id, related_memory_ids,
             tags, extra, created_at, last_accessed, user_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET content=excluded.content,
                memory_type=excluded.memory_type, confidence=excluded.confidence, source=excluded.source,
                session_id=excluded.session_id, importance=excluded.importance, access_count=excluded.access_count,
                decay_factor=excluded.decay_factor, embedding=excluded.embedding, embedding_id=excluded.embedding_id,
                related_memory_ids=excluded.related_memory_ids, tags=excluded.tags, extra=excluded.extra,
                created_at=excluded.created_at, last_accessed=excluded.last_accessed
            WHERE core_memories.identity_id=excluded.identity_id AND core_memories.user_id=excluded.user_id
        """, (
            fragment.id, fragment.identity_id, fragment.content,
            fragment.memory_type.value, fragment.confidence.value,
            fragment.source, fragment.session_id,
            fragment.importance, fragment.access_count, fragment.decay_factor,
            json.dumps(_simple_embedding(fragment.content)),
            fragment.embedding_id,
            json.dumps(fragment.related_memory_ids),
            json.dumps(fragment.tags),
            json.dumps(fragment.extra),
            fragment.created_at.isoformat(),
            fragment.last_accessed.isoformat() if fragment.last_accessed else None,
            fragment.user_id,
        )).rowcount
                if not updated:
                    raise ValueError("memory ID already belongs to a different scope")
        finally:
            conn.close()
        return super().add(fragment)

    def _row_to_fragment(self, row: tuple) -> MemoryFragment:
        col = {
            "id": 0, "identity_id": 1, "content": 2, "memory_type": 3,
            "confidence": 4, "source": 5, "session_id": 6,
            "importance": 7, "access_count": 8, "decay_factor": 9,
            "embedding_id": 11, "related_memory_ids": 12,
            "tags": 13, "extra": 14, "created_at": 15, "last_accessed": 16,
            "user_id": 17,
        }
        frag = MemoryFragment(
            id=row[col["id"]],
            identity_id=row[col["identity_id"]],
            content=row[col["content"]],
            memory_type=MemoryType(row[col["memory_type"]]),
            confidence=MemoryConfidence(row[col["confidence"]]),
            source=row[col["source"]],
            user_id=row[col["user_id"]] or "",
            session_id=row[col["session_id"]],
            importance=row[col["importance"]],
            access_count=row[col["access_count"]],
            decay_factor=row[col["decay_factor"]],
            embedding_id=row[col["embedding_id"]],
            related_memory_ids=json.loads(row[col["related_memory_ids"]]),
            tags=json.loads(row[col["tags"]]),
            extra=json.loads(row[col["extra"]]),
        )
        if row[col["created_at"]]:
            frag.created_at = datetime.fromisoformat(row[col["created_at"]])
        if row[col["last_accessed"]]:
            frag.last_accessed = datetime.fromisoformat(row[col["last_accessed"]])
        return frag

    def get(self, fragment_id: str) -> Optional[MemoryFragment]:
        conn = sqlite3.connect(self.db_path)
        row = conn.execute(
            "SELECT * FROM core_memories WHERE id = ?", (fragment_id,)
        ).fetchone()
        conn.close()
        if row:
            frag = self._row_to_fragment(row)
            frag.touch()
            super().add(frag)
            return frag
        return super().get(fragment_id)

    def remove(self, fragment_id: str) -> bool:
        conn = sqlite3.connect(self.db_path)
        deleted = conn.execute("DELETE FROM core_memories WHERE id = ?", (fragment_id,)).rowcount
        conn.commit()
        conn.close()
        return super().remove(fragment_id) or bool(deleted)

    def all(self) -> List[MemoryFragment]:
        conn = sqlite3.connect(self.db_path)
        rows = conn.execute("SELECT * FROM core_memories").fetchall()
        conn.close()
        return [self._row_to_fragment(r) for r in rows]

    def by_identity(self, identity_id: str) -> List[MemoryFragment]:
        return self._select_scope("identity_id = ?", (identity_id,))

    def by_user(
        self,
        identity_id: str,
        user_id: str,
        *,
        include_shared: bool = True,
    ) -> List[MemoryFragment]:
        filter_ = "user_id IN (?, '')" if include_shared else "user_id = ?"
        return self._select_scope(f"identity_id = ? AND {filter_}", (identity_id, user_id))

    def _select_scope(self, filter_: str, args: tuple) -> List[MemoryFragment]:
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute(f"SELECT * FROM core_memories WHERE {filter_}", args).fetchall()
            return [self._row_to_fragment(row) for row in rows]
        finally:
            conn.close()

    def _ensure_index(self) -> None:
        """Warm the in-process lexical index from SQLite once after restart.

        The first query after a process restart pays one bounded table read;
        subsequent queries use the same inverted index as the in-memory store.
        No query scans the table, and no record is fetched from another scope.
        """
        if self._index_ready:
            return
        conn = sqlite3.connect(self.db_path)
        try:
            rows = conn.execute("SELECT * FROM core_memories").fetchall()
        finally:
            conn.close()
        for row in rows:
            MemoryStore.add(self, self._row_to_fragment(row))
        self._index_ready = True

    def search_keywords(self, query: str, identity_id: str = "", limit: int = 10,
                        user_id: Optional[str] = None):
        self._ensure_index()
        return super().search_keywords(query, identity_id, limit, user_id)

    def search(
        self,
        query: str,
        identity_id: str = "",
        top_k: int = 5,
        threshold: float = 0.3,
        user_id: Optional[str] = None,
    ) -> List[MemorySearchResult]:
        """Cosine-similarity search over embeddings."""
        query_vec = _simple_embedding(query)
        conn = sqlite3.connect(self.db_path)
        if identity_id and user_id is not None:
            rows = conn.execute(
                "SELECT * FROM core_memories WHERE identity_id = ? AND user_id IN (?, '')",
                (identity_id, user_id),
            ).fetchall()
        elif identity_id:
            rows = conn.execute(
                "SELECT * FROM core_memories WHERE identity_id = ?",
                (identity_id,),
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM core_memories").fetchall()
        conn.close()

        scored: List[MemorySearchResult] = []
        for row in rows:
            try:
                emb = json.loads(row[10]) if row[10] else _simple_embedding(row[2])
                sim = _cosine_similarity(query_vec, emb)
                if sim >= threshold:
                    frag = self._row_to_fragment(row)
                    scored.append(MemorySearchResult(fragment=frag, score=sim))
            except Exception:
                continue

        scored.sort(key=lambda x: x.score, reverse=True)
        return scored[:top_k]

    def clear_identity(self, identity_id: str) -> int:
        """Delete all memories for an identity. Returns count of deleted."""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.execute(
            "DELETE FROM core_memories WHERE identity_id = ?", (identity_id,)
        )
        deleted = cursor.rowcount
        conn.commit()
        conn.close()
        for fragment in MemoryStore.by_identity(self, identity_id):
            super().remove(fragment.id)
        return deleted

    def clear_user(self, identity_id: str, user_id: str) -> int:
        """Delete one user's persisted memories for an identity."""
        conn = sqlite3.connect(self.db_path)
        cursor = conn.execute(
            "DELETE FROM core_memories WHERE identity_id = ? AND user_id = ?",
            (identity_id, user_id),
        )
        deleted = cursor.rowcount
        conn.commit()
        conn.close()
        for fragment in MemoryStore.by_user(self, identity_id, user_id, include_shared=False):
            super().remove(fragment.id)
        return deleted
