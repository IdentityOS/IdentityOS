"""Authenticated principal bindings: spoofing, revocation, and legacy mode."""

from __future__ import annotations

import asyncio
import json

import httpx
import pytest

from core.principal_auth import PrincipalBindingStore, peek_user_id


def test_binding_persists_and_revocation_survives_a_new_store(tmp_path):
    path = tmp_path / "bindings.json"
    store = PrincipalBindingStore(path)
    store.bind("secret-key", "alice", identities=["lab"], capability_grants=["filesystem:write"])
    assert store.resolve("secret-key", "alice", "lab") == (True, "bound")
    assert store.grants("secret-key") == ["filesystem:write"]

    reopened = PrincipalBindingStore(path)
    assert reopened.resolve("secret-key", "alice")[0]
    assert reopened.revoke("secret-key")
    assert not reopened.revoke("secret-key")

    after_restart = PrincipalBindingStore(path)
    allowed, reason = after_restart.resolve("secret-key", "alice")
    assert not allowed
    assert reason == "forbidden"
    assert after_restart.grants("secret-key") == []
    # The raw credential never appears on disk.
    assert "secret-key" not in path.read_text()


def test_unknown_and_mismatched_subjects_are_indistinguishable(tmp_path):
    store = PrincipalBindingStore(tmp_path / "bindings.json")
    store.bind("key-one", "alice")
    store.revoke("key-two")  # no such binding
    assert store.resolve("missing", "alice") == (False, "forbidden")
    assert store.resolve("key-one", "bob") == (False, "forbidden")
    assert store.resolve("key-one", "", "foreign-identity") == (True, "bound")
    store.bind("key-three", "carol", identities=["lab"])
    assert store.resolve("key-three", "carol", "other") == (False, "forbidden")


def test_readding_a_revoked_credential_cannot_restore_prior_grants(tmp_path):
    store = PrincipalBindingStore(tmp_path / "bindings.json")
    store.bind("key", "alice", capability_grants=["email:send"])
    store.revoke("key")
    store.bind("key", "alice")
    assert store.resolve("key", "alice")[0]
    assert store.grants("key") == []


def test_malformed_binding_file_fails_closed(tmp_path):
    path = tmp_path / "bindings.json"
    path.write_text("{not json")
    store = PrincipalBindingStore(path)
    assert store.enabled
    assert store.resolve("anything", "alice") == (False, "forbidden")


def test_legacy_local_mode_is_explicitly_unauthenticated(tmp_path):
    store = PrincipalBindingStore(tmp_path / "absent.json")
    assert not store.enabled
    assert store.resolve("", "anyone") == (True, "legacy_local_unauthenticated")


def test_peek_user_id_only_reads_a_string_field():
    assert peek_user_id(b'{"user_id": " alice "}') == "alice"
    assert peek_user_id(b'{"user_id": 7}') == ""
    assert peek_user_id(b"not json") == ""


@pytest.fixture()
def bound_api(tmp_path, monkeypatch):
    from runtime import main as runtime_main
    from core.evaluation import register_default_criteria
    from runtime.orchestrator import IdentityRuntime
    from runtime.persistence import JSONFileBackend

    bindings_path = tmp_path / "bindings.json"
    PrincipalBindingStore(bindings_path).bind("api-secret", "alice", identities=["bound-api"])

    previous_runtime = runtime_main.runtime
    previous_storage = runtime_main.storage
    storage = JSONFileBackend(root_dir=str(tmp_path / "store"))
    runtime = IdentityRuntime(storage=storage, adapter=None)
    register_default_criteria(runtime.evaluation_engine)
    monkeypatch.setenv("IDENTITY_STORE_PATH", str(tmp_path / "store"))
    monkeypatch.setenv("IDENTITY_API_KEY", "api-secret")
    monkeypatch.setenv("IDENTITY_PRINCIPAL_BINDINGS", str(bindings_path))
    monkeypatch.setenv("IDENTITY_RATE_LIMIT_PER_MINUTE", "120")
    runtime_main.runtime = runtime
    runtime_main.storage = storage
    runtime_main._rate_limiter.reset()
    try:
        yield runtime_main.app
    finally:
        runtime_main._rate_limiter.reset()
        runtime_main.runtime = previous_runtime
        runtime_main.storage = previous_storage


def _request(app, method, path, data=None, headers=None):
    async def request():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            return await client.request(method, path, json=data, headers=headers)

    return asyncio.run(request())


def test_http_caller_cannot_spoof_another_bound_user(bound_api):
    app = bound_api
    headers = {"X-API-Key": "api-secret"}
    created = _request(app, "POST", "/identity", {
        "identity_id": "bound-api", "name": "Bound", "persona": "test",
    }, headers=headers)
    assert created.status_code == 200, created.text

    spoofed = _request(app, "POST", "/chat", {
        "identity_id": "bound-api", "user_id": "bob", "message": "hello",
    }, headers=headers)
    assert spoofed.status_code == 403
    assert "forbidden" in spoofed.text

    allowed = _request(app, "POST", "/chat", {
        "identity_id": "bound-api", "user_id": "alice", "message": "hello",
    }, headers=headers)
    assert allowed.status_code == 200, allowed.text


def test_http_revocation_is_enforced_after_restart(bound_api, tmp_path):
    app = bound_api
    headers = {"X-API-Key": "api-secret"}
    PrincipalBindingStore(tmp_path / "bindings.json").revoke("api-secret")

    response = _request(app, "POST", "/chat", {
        "identity_id": "bound-api", "user_id": "alice", "message": "hello",
    }, headers=headers)
    assert response.status_code == 403
