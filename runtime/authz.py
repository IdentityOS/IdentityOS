"""Request-scoped principal authorization for the HTTP API.

The API key identifies *a* caller. A principal binding identifies *which*
user and identity scope that caller may act as. This module turns the
persisted binding into a small, explicit request object so every endpoint can
enforce the same rules instead of trusting caller-supplied ids.

Rules:

* Legacy local mode (no binding file) is preserved and explicit.
* In authenticated mode an omitted ``user_id`` is bound to the authenticated
  principal; an asserted different user is refused.
* A binding with a non-empty identity list may only act on those identities.
  An empty list keeps the historical user-scoped wildcard.
* Refusals are generic and identical for unknown, revoked and foreign scopes.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

from fastapi import HTTPException, Request

from core.principal_auth import (
    PrincipalBindingStore,
    capability_granted,
)

FORBIDDEN_MESSAGE = "forbidden"


@dataclass(frozen=True)
class Principal:
    credential: str = ""
    enforced: bool = False
    valid: bool = True
    user_id: str = ""
    identities: tuple[str, ...] = ()
    grants: tuple[str, ...] = ()
    reason: str = "legacy_local_unauthenticated"

    def allows_user(self, user_id: str) -> bool:
        if not self.enforced:
            return True
        requested = (user_id or "").strip()
        return not requested or requested == self.user_id

    def allows_identity(self, identity_id: str) -> bool:
        if not self.enforced:
            return True
        requested = (identity_id or "").strip()
        return not requested or not self.identities or requested in self.identities

    def allows_capability(self, capability_id: str, permission: str = "") -> bool:
        if not self.enforced:
            return True
        return capability_granted(self.grants, capability_id, permission)


def supplied_credential(request: Request) -> str:
    supplied = request.headers.get("x-api-key", "")
    authorization = request.headers.get("authorization", "")
    if not supplied and authorization.lower().startswith("bearer "):
        supplied = authorization[7:].strip()
    return supplied


def authenticate(request: Request, store: Optional[PrincipalBindingStore] = None) -> Principal:
    """Resolve the request credential into a principal.

    Never raises for an invalid credential: callers decide whether the route
    needs an authenticated principal. A malformed binding file fails closed.
    """
    store = store or PrincipalBindingStore()
    credential = supplied_credential(request)
    if not store.enabled:
        return Principal(credential=credential, enforced=False, valid=True,
                         reason="legacy_local_unauthenticated")
    try:
        valid, reason = store.resolve(credential)
    except RuntimeError:
        valid, reason = False, FORBIDDEN_MESSAGE
    if not valid:
        return Principal(credential=credential, enforced=True, valid=False,
                         reason=FORBIDDEN_MESSAGE)
    binding = store.lookup(credential)
    if binding is None:
        return Principal(credential=credential, enforced=True, valid=False,
                         reason=FORBIDDEN_MESSAGE)
    return Principal(
        credential=credential,
        enforced=True,
        valid=True,
        user_id=binding.user_id,
        identities=tuple(binding.identities),
        grants=tuple(binding.capability_grants),
        reason=reason,
    )


def principal_for(request: Request) -> Principal:
    principal = getattr(request.state, "principal", None)
    if isinstance(principal, Principal):
        return principal
    # Direct endpoint invocation in tests or another ASGI wrapper may not have
    # run the middleware. Resolve lazily rather than silently trusting ids.
    principal = authenticate(request)
    request.state.principal = principal
    return principal


def forbidden() -> HTTPException:
    return HTTPException(status_code=403, detail=FORBIDDEN_MESSAGE)


def require_scope(request: Request, *, user_id: str = "", identity_id: str = "") -> str:
    """Authorize a user/identity scope and return the effective user id.

    In legacy mode the asserted user id is returned unchanged (possibly empty);
    callers keep their existing fallback. In authenticated mode an omitted user
    id resolves to the bound principal.
    """
    principal = principal_for(request)
    if not principal.valid:
        raise forbidden()
    if not principal.enforced:
        return (user_id or "").strip()
    if not principal.allows_user(user_id):
        raise forbidden()
    if not principal.allows_identity(identity_id):
        raise forbidden()
    return (user_id or "").strip() or principal.user_id


def require_capability(request: Request, capability_id: str, permission: str = "") -> None:
    principal = principal_for(request)
    if not principal.valid:
        raise forbidden()
    if not principal.allows_capability(capability_id, permission):
        raise forbidden()


def session_allowed(request: Request, runtime, session_id: str, *, unknown_ok: bool = True) -> bool:
    """Whether the principal may inspect a session, without revealing existence."""
    principal = principal_for(request)
    if not principal.valid:
        return False
    if not principal.enforced:
        return True
    owner_user = runtime._session_users.get(session_id)
    owner_identity = runtime._sessions.get(session_id)
    if owner_user is None and owner_identity is None:
        return unknown_ok
    if owner_user is not None and owner_user != principal.user_id:
        return False
    if owner_identity is not None and principal.identities and owner_identity not in principal.identities:
        return False
    return True


def require_session(request: Request, runtime, session_id: str) -> None:
    """Refuse a caller-supplied session owned by another principal.

    A not-yet-registered session id is allowed: ``/process`` is how a caller
    creates its own session. Only an existing foreign session is refused.
    """
    if session_id and not session_allowed(request, runtime, session_id, unknown_ok=True):
        raise HTTPException(status_code=404, detail="Session not found")
