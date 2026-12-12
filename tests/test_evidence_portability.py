"""Evidence-graph ownership: export verifiable scope or quarantine explicitly."""

from __future__ import annotations

import json

import pytest

from core.identity import create_identity
from identityos.adoption import initialize
from identityos.paths import get_paths
from identityos.portability import (
    PortabilityError,
    audit_evidence_graph,
    export_identity,
    import_identity,
)
from runtime.orchestrator import IdentityRuntime
from runtime.persistence import JSONFileBackend


@pytest.fixture
def source_home(monkeypatch, tmp_path):
    monkeypatch.setenv("IDENTITYOS_HOME", str(tmp_path / "source"))
    paths = get_paths().ensure()
    initialize(paths)
    backend = JSONFileBackend(str(paths.identity_store))
    runtime = IdentityRuntime(storage=backend)
    runtime.register(create_identity(name="Evidence Owner", identity_id="evidence-owner"))
    runtime.shutdown()
    backend.save("evidence-owner", "fact_store", {"facts": [
        {"fact_id": "fact-1", "domain": "experience", "key": "status", "value": "active",
         "source_ids": {"memory": ["memory-1"], "prompt": ["event-1"]}},
    ]})
    backend.save_memory("evidence-owner", {
        "id": "memory-1", "identity_id": "evidence-owner", "user_id": "alice",
        "session_id": "s", "content": "the report is unfinished", "timestamp": 1.0,
        "source_ids": [],
    })
    return paths, backend


def test_resolved_graph_exports_with_references_preserved(source_home, tmp_path):
    paths, backend = source_home
    backend.save("evidence-owner", "fact_store", {"facts": [
        {"fact_id": "fact-1", "value": "active", "source_ids": {"memory": ["memory-1"]}},
    ]})
    archive = tmp_path / "ok.identityos.json"
    result = export_identity("evidence-owner", archive, paths=paths)
    assert result["evidence_graph"]["status"] == "complete"
    payload = json.loads(archive.read_text())
    assert payload["evidence_graph"]["unresolved_source_ids"] == []
    assert payload["namespaces"]["fact_store"]["facts"][0]["source_ids"] == {"memory": ["memory-1"]}


def test_unresolved_foreign_reference_is_refused_or_explicitly_quarantined(source_home, tmp_path):
    paths, _ = source_home
    archive = tmp_path / "quarantine.identityos.json"
    with pytest.raises(PortabilityError):
        export_identity("evidence-owner", archive, paths=paths)

    result = export_identity("evidence-owner", archive, paths=paths, allow_quarantine=True)
    graph = result["evidence_graph"]
    assert graph["status"] == "quarantined"
    assert "event-1" in graph["unresolved_source_ids"]
    payload = json.loads(archive.read_text())
    # The reference is preserved; no foreign record is fetched or invented.
    assert payload["namespaces"]["fact_store"]["facts"][0]["source_ids"]["prompt"] == ["event-1"]
    assert "event-1" not in archive.read_text().split('"unresolved_source_ids"')[0]


def test_tampered_archive_is_rejected_even_with_quarantined_refs(source_home, tmp_path):
    paths, _ = source_home
    archive = tmp_path / "tampered.identityos.json"
    export_identity("evidence-owner", archive, paths=paths, allow_quarantine=True)
    payload = json.loads(archive.read_text())
    payload["namespaces"]["fact_store"]["facts"][0]["value"] = "forged"
    archive.write_text(json.dumps(payload))
    with pytest.raises(PortabilityError):
        import_identity(archive, paths=paths, replace=True)


def test_quarantined_graph_survives_import_and_restart(source_home, tmp_path, monkeypatch):
    paths, _ = source_home
    archive = tmp_path / "portable.identityos.json"
    export_identity("evidence-owner", archive, paths=paths, allow_quarantine=True)

    monkeypatch.setenv("IDENTITYOS_HOME", str(tmp_path / "destination"))
    destination = get_paths().ensure()
    initialize(destination)
    imported = import_identity(archive, paths=destination)
    assert imported["verified_after_restart"] is True

    backend = JSONFileBackend(str(destination.identity_store))
    fact_store = backend.load("evidence-owner", "fact_store")
    assert fact_store["facts"][0]["source_ids"] == {"memory": ["memory-1"], "prompt": ["event-1"]}
    graph = audit_evidence_graph({"fact_store": fact_store}, backend.load_memories("evidence-owner"))
    # Re-exporting the imported scope remains explicit about the unresolved
    # foreign reference instead of silently dropping it.
    assert graph["status"] == "quarantined"
    assert "event-1" in graph["unresolved_source_ids"]
