"""HTTP authorization across every principal-bearing endpoint.

The API key authenticates the caller; the persisted binding decides which user
and identity scope that caller may act as. These tests exercise the actual
FastAPI app with two synthetic principals and cover body, path, query, session
and capability-grant enforcement.
"""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from core.principal_auth import PrincipalBindingStore, capability_granted
from core.identity import create_identity
from runtime.orchestrator import IdentityRuntime, InteractionRequest


ALICE = {"X-API-Key": "alice-key"}
BOB = {"X-API-Key": "bob-key"}


@pytest.fixture()
def api(tmp_path, monkeypatch):
    from runtime import main as runtime_main
    from core.evaluation import register_default_criteria
    from runtime.persistence import JSONFileBackend

    bindings_path = tmp_path / "bindings.json"
    store = PrincipalBindingStore(bindings_path)
    store.bind("alice-key", "alice", identities=["alice-id"],
               capability_grants=["process:execute"])
    store.bind("bob-key", "bob", identities=["bob-id"])

    previous_runtime = runtime_main.runtime
    previous_storage = runtime_main.storage
    storage_path = tmp_path / "store"
    storage = JSONFileBackend(root_dir=str(storage_path))
    runtime = IdentityRuntime(storage=storage, adapter=None)
    register_default_criteria(runtime.evaluation_engine)
    monkeypatch.setenv("IDENTITY_STORE_PATH", str(storage_path))
    monkeypatch.setenv("IDENTITY_API_KEY", "alice-key,bob-key")
    monkeypatch.setenv("IDENTITY_API_KEYS", "alice-key,bob-key")
    monkeypatch.setenv("IDENTITY_PRINCIPAL_BINDINGS", str(bindings_path))
    monkeypatch.setenv("IDENTITY_RATE_LIMIT_PER_MINUTE", "10000")
    runtime_main.runtime = runtime
    runtime_main.storage = storage
    runtime_main._rate_limiter.reset()
    try:
        yield runtime_main.app
    finally:
        runtime_main._rate_limiter.reset()
        runtime_main.runtime = previous_runtime
        runtime_main.storage = previous_storage


def request(app, method, path, data=None, headers=None):
    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, path, json=data, headers=headers)

    return asyncio.run(run())


def _create(app, identity_id, headers):
    response = request(app, "POST", "/identity", {
        "identity_id": identity_id, "name": identity_id, "persona": "test",
    }, headers=headers)
    assert response.status_code == 200, response.text


def test_every_identity_scoped_endpoint_refuses_a_foreign_identity(api):
    _create(api, "alice-id", ALICE)
    _create(api, "bob-id", BOB)

    # Creating an identity outside the binding list is refused before creation.
    refused_create = request(api, "POST", "/identity", {
        "identity_id": "bob-id", "name": "spoof",
    }, headers=ALICE)
    assert refused_create.status_code == 403

    cases = [
        ("POST", "/memory", {"identity_id": "bob-id", "content": "x"}),
        ("POST", "/goal", {"identity_id": "bob-id", "title": "x"}),
        ("POST", "/relationship", {"identity_id": "bob-id", "entity_id": "e"}),
        ("POST", "/timeline", {"identity_id": "bob-id", "title": "x"}),
        ("POST", "/constitution", {"identity_id": "bob-id"}),
        ("POST", "/export", {"identity_id": "bob-id"}),
        ("POST", "/context", {"identity_id": "bob-id", "message": "x"}),
        ("POST", "/evaluate", {"identity_id": "bob-id", "message": "x",
                               "response": "y"}),
        ("POST", "/chat", {"identity_id": "bob-id", "message": "x"}),
        ("POST", "/process", {"identity_id": "bob-id", "message": "x"}),
    ]
    for method, path, payload in cases:
        response = request(api, method, path, payload, headers=ALICE)
        assert response.status_code == 403, (path, response.status_code, response.text)

    assert request(api, "GET", "/identity/bob-id", headers=ALICE).status_code == 403
    assert request(api, "GET", "/memories/bob/bob-id", headers=ALICE).status_code == 403
    assert request(api, "DELETE", "/memories/bob/bob-id", headers=ALICE).status_code == 403


def test_path_and_query_subjects_cannot_be_spoofed(api):
    _create(api, "alice-id", ALICE)
    _create(api, "bob-id", BOB)

    # Path user id is authoritative and mismatched to the binding.
    assert request(api, "GET", "/memories/bob/alice-id", headers=ALICE).status_code == 403
    assert request(api, "DELETE", "/memories/bob/alice-id", headers=ALICE).status_code == 403
    # Query user id is checked by the middleware as well.
    spoof = request(api, "GET", "/memories/alice/alice-id?user_id=bob", headers=ALICE)
    assert spoof.status_code == 403
    query_identity = request(api, "GET", "/memories/alice/alice-id?identity_id=bob-id",
                             headers=ALICE)
    assert query_identity.status_code == 403


def test_omitted_user_is_bound_to_the_authenticated_principal(api):
    _create(api, "alice-id", ALICE)
    _create(api, "bob-id", BOB)

    stored = request(api, "POST", "/memory", {
        "identity_id": "alice-id", "content": "remember this",
    }, headers=ALICE)
    assert stored.status_code == 200, stored.text
    assert stored.json()["memory"]["user_id"] == "alice"

    listed = request(api, "GET", "/memories/alice/alice-id", headers=ALICE)
    assert listed.status_code == 200
    assert listed.json()["total"] == 1

    chatted = request(api, "POST", "/chat", {
        "identity_id": "alice-id", "message": "hello",
    }, headers=ALICE)
    assert chatted.status_code == 200, chatted.text
    assert chatted.json()["user_id"] == "alice"

    # The same omitted-user call under Bob's credential resolves to Bob.
    bob = request(api, "POST", "/memory", {
        "identity_id": "bob-id", "content": "bob only",
    }, headers=BOB)
    assert bob.status_code == 200
    assert bob.json()["memory"]["user_id"] == "bob"


def test_identity_listing_is_scoped_to_the_binding(api):
    _create(api, "alice-id", ALICE)
    _create(api, "bob-id", BOB)

    alice = request(api, "GET", "/identity", headers=ALICE)
    bob = request(api, "GET", "/identity", headers=BOB)
    assert alice.status_code == 200 and bob.status_code == 200
    assert alice.json()["identities"] == ["alice-id"]
    assert bob.json()["identities"] == ["bob-id"]


def test_session_reads_and_reuse_are_scoped(api):
    _create(api, "alice-id", ALICE)
    _create(api, "bob-id", BOB)

    started = request(api, "POST", "/chat", {
        "identity_id": "alice-id", "message": "hello", "session_id": "alice-session",
    }, headers=ALICE)
    assert started.status_code == 200, started.text

    assert request(api, "GET", "/session/alice-session", headers=ALICE).status_code == 200
    # Foreign and unknown sessions are indistinguishable for Bob.
    assert request(api, "GET", "/session/alice-session", headers=BOB).status_code == 404
    assert request(api, "GET", "/session/never-existed", headers=BOB).status_code == 404

    reuse = request(api, "POST", "/chat", {
        "identity_id": "bob-id", "message": "hijack", "session_id": "alice-session",
    }, headers=BOB)
    assert reuse.status_code == 404


def test_revocation_survives_restart_for_every_endpoint(api, tmp_path):
    _create(api, "alice-id", ALICE)
    PrincipalBindingStore(tmp_path / "bindings.json").revoke("alice-key")

    for method, path, payload in [
        ("POST", "/memory", {"identity_id": "alice-id", "content": "x"}),
        ("GET", "/identity/alice-id", None),
        ("GET", "/memories/alice/alice-id", None),
        ("POST", "/export", {"identity_id": "alice-id"}),
    ]:
        response = request(api, method, path, payload, headers=ALICE)
        assert response.status_code == 403, (path, response.status_code)


def test_legacy_local_mode_keeps_explicit_single_user_compatibility(tmp_path, monkeypatch):
    from runtime import main as runtime_main
    from core.evaluation import register_default_criteria
    from runtime.persistence import JSONFileBackend

    previous_runtime = runtime_main.runtime
    previous_storage = runtime_main.storage
    storage = JSONFileBackend(root_dir=str(tmp_path / "store"))
    runtime = IdentityRuntime(storage=storage, adapter=None)
    register_default_criteria(runtime.evaluation_engine)
    monkeypatch.delenv("IDENTITY_API_KEY", raising=False)
    monkeypatch.delenv("IDENTITY_API_KEYS", raising=False)
    monkeypatch.setenv("IDENTITY_PRINCIPAL_BINDINGS", str(tmp_path / "absent.json"))
    monkeypatch.setenv("IDENTITY_STORE_PATH", str(tmp_path / "store"))
    runtime_main.runtime = runtime
    runtime_main.storage = storage
    runtime_main._rate_limiter.reset()
    try:
        _create(runtime_main.app, "local-id", {})
        response = request(runtime_main.app, "POST", "/memory", {
            "identity_id": "local-id", "content": "local", "user_id": "caller-chosen",
        }, {})
        assert response.status_code == 200, response.text
        assert response.json()["memory"]["user_id"] == "caller-chosen"
    finally:
        runtime_main._rate_limiter.reset()
        runtime_main.runtime = previous_runtime
        runtime_main.storage = previous_storage


def test_capability_grant_allowlist_semantics():
    assert capability_granted([], "browser", "browser:read") is True
    assert capability_granted(["*"], "browser", "browser:read") is True
    assert capability_granted(["browser"], "browser", "browser:read") is True
    assert capability_granted(["browser:read"], "browser", "browser:read") is True
    assert capability_granted(["browser:write"], "browser", "browser:read") is False
    assert capability_granted(["browser:*"], "browser", "browser:write") is True
    assert capability_granted(["filesystem:*"], "filesystem", "filesystem:write") is True
    assert capability_granted(["filesystem:*"], "browser", "browser:read") is False
    assert capability_granted(["process:execute"], "command_exec", "process:execute") is True
    assert capability_granted(["process:execute"], "browser", "browser:read") is False


class _CommandAdapter:
    model = "principal-grant-fixture"

    def __init__(self):
        self.results = []

    def generate(self, context, user_input, identity, **kwargs):
        execute = kwargs.get("execute_tool")
        if execute is None:
            self.results.append({"tools_offered": False})
            return "fixture complete"
        self.results.append(json.loads(execute("command_exec__run", {"command": "true"})))
        return "fixture complete"


def _run_with_grants(grants):
    import core.capabilities.command_exec  # noqa: F401

    adapter = _CommandAdapter()
    runtime = IdentityRuntime(adapter=adapter)
    runtime.register(create_identity(name="Grants", identity_id="grants"))
    runtime.capability_registry.install("grants", "command_exec")
    runtime.capability_registry.grant("grants", "command_exec", "process:execute")
    metadata = {} if grants is None else {"principal_capability_grants": grants}
    try:
        runtime.process(InteractionRequest(
            identity_id="grants",
            user_input="run true",
            user_id="alice",
            metadata=metadata,
        ))
    finally:
        runtime.shutdown()
    return adapter.results


def test_principal_capability_grants_filter_catalog_and_execution():
    denied = _run_with_grants(["filesystem:write"])
    allowed = _run_with_grants(["process:execute"])
    unrestricted = _run_with_grants(None)

    assert denied and denied[0] == {"tools_offered": False}
    assert allowed and allowed[0].get("exit_code") == 0
    assert unrestricted and unrestricted[0].get("exit_code") == 0
