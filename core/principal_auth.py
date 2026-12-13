"""Authenticated principal -> user/identity binding.

The HTTP API historically accepted a caller-supplied ``user_id``. That is an
assertion, not authentication: a client with any valid key could read or write
another principal's memory by changing one field. This module adds an explicit,
persisted binding between the credential presented to the runtime and the
user/identity scope it may act as.

Design rules:

* Only a SHA-256 of the credential is stored; the raw key never touches disk.
* Revocation is a terminal state for that credential hash. Re-adding the same
  key creates a *new* binding and never resurrects prior grants.
* Unknown, revoked, and mismatched subjects produce the same generic refusal
  so a caller cannot probe which principals exist.
* When no binding file is configured, the legacy local-development behaviour
  is preserved and explicitly marked as unauthenticated in the manifest.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

_BINDING_LOCK = threading.RLock()
_DEFAULT_NAME = "principal_bindings.json"


def default_binding_path() -> Path:
    explicit = os.environ.get("IDENTITY_PRINCIPAL_BINDINGS")
    if explicit:
        return Path(explicit).expanduser()
    home = os.environ.get("IDENTITYOS_HOME")
    root = Path(home).expanduser() if home else Path.home() / ".identityos"
    return root / "state" / _DEFAULT_NAME


def _digest(credential: str) -> str:
    return hashlib.sha256((credential or "").encode("utf-8")).hexdigest()


@dataclass
class Binding:
    credential_hash: str
    user_id: str
    identities: list[str] = field(default_factory=list)
    capability_grants: list[str] = field(default_factory=list)
    created_at: float = 0.0
    revoked_at: Optional[float] = None

    @property
    def revoked(self) -> bool:
        return self.revoked_at is not None

    def to_dict(self) -> dict[str, Any]:
        return {
            "credential_hash": self.credential_hash,
            "user_id": self.user_id,
            "identities": list(self.identities),
            "capability_grants": list(self.capability_grants),
            "created_at": self.created_at,
            "revoked_at": self.revoked_at,
        }

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> "Binding":
        if not isinstance(raw, dict) or not raw.get("credential_hash") or not raw.get("user_id"):
            raise ValueError("invalid binding record")
        identities = raw.get("identities") or []
        grants = raw.get("capability_grants") or []
        if not isinstance(identities, list) or not all(isinstance(item, str) for item in identities):
            raise ValueError("invalid identities")
        if not isinstance(grants, list) or not all(isinstance(item, str) for item in grants):
            raise ValueError("invalid capability grants")
        return cls(
            credential_hash=str(raw["credential_hash"]),
            user_id=str(raw["user_id"]),
            identities=identities,
            capability_grants=grants,
            created_at=float(raw.get("created_at") or 0.0),
            revoked_at=(None if raw.get("revoked_at") is None else float(raw["revoked_at"])),
        )


class PrincipalBindingStore:
    """Small persisted credential binding registry.

    The file is replaced atomically and written with owner-only permissions.
    A malformed file fails closed: every request is refused until an operator
    repairs or removes it, rather than silently falling back to the legacy
    unauthenticated path.
    """

    def __init__(self, path: Path | str | None = None) -> None:
        self.path = Path(path) if path is not None else default_binding_path()

    @property
    def enabled(self) -> bool:
        return self.path.exists()

    def _load(self) -> dict[str, Binding]:
        if not self.path.exists():
            return {}
        try:
            raw = json.loads(self.path.read_text())
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"principal binding file is unreadable: {exc}") from exc
        records = raw.get("bindings") if isinstance(raw, dict) else None
        if not isinstance(records, list):
            raise RuntimeError("principal binding file has no bindings list")
        bindings: dict[str, Binding] = {}
        for item in records:
            try:
                binding = Binding.from_dict(item)
            except (TypeError, ValueError) as exc:
                raise RuntimeError(f"principal binding file is malformed: {exc}") from exc
            bindings[binding.credential_hash] = binding
        return bindings

    def _save(self, bindings: dict[str, Binding]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"version": 1, "bindings": [item.to_dict() for item in bindings.values()]}
        self.path.parent.chmod(0o700) if self.path.parent.exists() else None
        handle, temporary = tempfile.mkstemp(dir=str(self.path.parent), prefix=".bindings-")
        try:
            with os.fdopen(handle, "w", encoding="utf-8") as stream:
                json.dump(payload, stream, indent=2)
                stream.write("\n")
                stream.flush()
                os.fsync(stream.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def bind(self, credential: str, user_id: str, *, identities: list[str] | None = None,
             capability_grants: list[str] | None = None) -> Binding:
        if not credential or not user_id:
            raise ValueError("credential and user_id are required")
        with _BINDING_LOCK:
            bindings = self._load()
            key = _digest(credential)
            existing = bindings.get(key)
            if existing is not None and not existing.revoked and existing.user_id != user_id:
                raise ValueError("credential is already bound to a different user")
            binding = Binding(
                credential_hash=key,
                user_id=user_id,
                identities=list(identities or []),
                capability_grants=list(capability_grants or []),
                created_at=time.time(),
            )
            bindings[key] = binding
            self._save(bindings)
            return binding

    def revoke(self, credential: str) -> bool:
        with _BINDING_LOCK:
            bindings = self._load()
            key = _digest(credential)
            binding = bindings.get(key)
            if binding is None or binding.revoked:
                return False
            binding.revoked_at = time.time()
            # Grants are cleared so a later read cannot treat them as live.
            binding.capability_grants = []
            self._save(bindings)
            return True

    def resolve(self, credential: str, user_id: str = "",
                identity_id: str = "") -> tuple[bool, str]:
        """Return (allowed, generic_reason). Never reveals whether a user exists."""
        if not self.enabled:
            return True, "legacy_local_unauthenticated"
        try:
            bindings = self._load()
        except RuntimeError:
            return False, "forbidden"
        binding = bindings.get(_digest(credential))
        if binding is None or binding.revoked:
            return False, "forbidden"
        if user_id and binding.user_id != user_id:
            return False, "forbidden"
        if identity_id and binding.identities and identity_id not in binding.identities:
            return False, "forbidden"
        return True, "bound"

    def grants(self, credential: str) -> list[str]:
        if not self.enabled:
            return []
        try:
            binding = self._load().get(_digest(credential))
        except RuntimeError:
            return []
        if binding is None or binding.revoked:
            return []
        return list(binding.capability_grants)

    def lookup(self, credential: str) -> Optional[Binding]:
        """Return the live binding for a credential, or ``None``.

        ``None`` intentionally covers unknown, revoked, absent-file and
        malformed-file cases so callers cannot use it to probe principals.
        """
        if not self.enabled:
            return None
        try:
            binding = self._load().get(_digest(credential))
        except RuntimeError:
            return None
        if binding is None or binding.revoked:
            return None
        return binding


def _peek_string(body: bytes, field: str) -> str:
    if not body:
        return ""
    try:
        value = json.loads(body)
    except (ValueError, TypeError):
        return ""
    if isinstance(value, dict):
        item = value.get(field)
        return item.strip() if isinstance(item, str) else ""
    return ""


def peek_user_id(body: bytes) -> str:
    """Extract a caller-asserted user id without trusting any other field."""
    return _peek_string(body, "user_id")


def peek_identity_id(body: bytes) -> str:
    """Extract a caller-asserted identity id without trusting any other field."""
    return _peek_string(body, "identity_id")


def capability_granted(
    grants: list[str] | tuple[str, ...] | None,
    capability_id: str,
    permission: str = "",
) -> bool:
    """Allowlist check for a principal's capability grants.

    An empty grant list means the binding adds no principal-level capability
    restriction; the capability registry still performs its own authorization.
    A non-empty list is authoritative for the principal. Entries may be:

    * ``*`` — every capability
    * a capability id such as ``browser`` — every permission of that provider
    * ``browser:*`` / ``browser:read`` — a permission scope
    * ``filesystem:*`` — a permission prefix
    """
    if not grants:
        return True
    for raw in grants:
        grant = str(raw).strip()
        if not grant:
            continue
        if grant == "*":
            return True
        if grant == capability_id or grant == permission:
            return True
        if grant.endswith(":*") and (
            permission.startswith(grant[:-1]) or capability_id.startswith(grant[:-1])
        ):
            return True
    return False
