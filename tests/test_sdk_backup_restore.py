import json
import os
import subprocess
import sys

import pytest

from core.identity_facts import FactSource
from identityos import Identity


def test_sdk_backup_restores_typed_state_in_independent_installations(tmp_path):
    source, destination, archive = (tmp_path / name for name in ("source", "destination", "backup.json"))
    script = """
from identityos import Identity
from core.identity_facts import FactSource
import sys
action, source, destination, archive = sys.argv[1:]
if action == "backup":
    agent = Identity.create("Backup", identity_id="sample", storage_path=source)
    agent.remember("Approved synthetic report", user_id="alice")
    agent.observe("My name is Alice.", user_id="alice")
    agent.observe("My name is Bob.", user_id="bob")
    facts = agent._runtime._fact_stores["sample"]
    facts.merge_or_reinforce("user.dataset", 2024, .9, [], FactSource.IMPORTED, evidence_id="source-a")
    facts.merge_or_reinforce("user.dataset", 2025, .9, [], FactSource.IMPORTED, evidence_id="source-b")
    agent.goal("Close the report")
    agent.intention("Check the approval")
    agent.relationship("alice", trust_level=.8, context="fictional reviewer")
    agent.record_event("milestone", "Review accepted")
    agent.export(archive)
elif action == "restore":
    Identity.from_file(archive)
else:
    agent = Identity.load("sample", storage_path=destination)
    assert agent.recall("approved report", user_id="alice")
    assert not agent.recall("approved report", user_id="bob")
    assert agent.user_facts("alice")[0]["value"] == "Alice"
    assert agent.user_facts("bob")[0]["value"] == "Bob"
    facts = agent._runtime._fact_stores["sample"]
    assert facts.find("user.dataset").value == 2025
    assert facts.find("user.dataset").evidence_ids == ["source-b"]
    assert len(facts.all_versions_for_field("user.dataset")) == 2
    assert agent.goals("all")[0]["title"] == "Close the report"
    assert agent.intentions("all")[0]["description"] == "Check the approval"
    assert agent._runtime.identity_graph.get_edge("sample", "alice").metadata["context"] == "fictional reviewer"
    assert any(event["title"] == "Review accepted" for event in agent.timeline())
"""
    for action in ("backup", "restore", "verify"):
        subprocess.run(
            [sys.executable, "-c", script, action, str(source), str(destination), str(archive)],
            env={**os.environ, "IDENTITY_STORE_PATH": str(destination)},
            check=True, timeout=30,
        )
    assert archive.stat().st_mode & 0o777 == 0o600


def test_backup_rejects_cross_scope_and_existing_installation(tmp_path, monkeypatch):
    source = Identity.create("Backup", identity_id="sample", storage_path=str(tmp_path / "source"))
    source.remember("safe")
    archive = tmp_path / "backup.json"
    original = source.export(str(archive))
    monkeypatch.setenv("IDENTITY_STORE_PATH", str(tmp_path / "destination"))
    corrupt = json.loads(archive.read_text())
    corrupt["relationships"] = [{"source_id": "another", "target_id": "alice", "id": "foreign"}]
    archive.write_text(json.dumps(corrupt))
    with pytest.raises(ValueError, match="relationship"):
        Identity.from_file(str(archive))
    archive.write_text(json.dumps(original, default=str))
    Identity.from_file(str(archive))
    with pytest.raises(ValueError, match="already exists"):
        Identity.from_file(str(archive))
