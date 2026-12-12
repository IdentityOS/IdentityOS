"""Public SDK memory-import durability, ownership, replay and write failure."""
import subprocess
import sys

import pytest
from identityos import Identity


def test_file_import_survives_fresh_process(tmp_path, monkeypatch):
    source = Identity.create("Mara", identity_id="mara", storage_path=str(tmp_path / "source"))
    mid = source.remember("approved report row 2025")
    archive = tmp_path / "identity.json"
    source.export(str(archive))
    destination = tmp_path / "destination"
    monkeypatch.setenv("IDENTITY_STORE_PATH", str(destination))
    restored = Identity.from_file(str(archive))
    assert any(m["id"] == mid for m in restored.memories())
    code = "from identityos import Identity; import sys; a=Identity.load('mara',sys.argv[1]); assert any(m['id']==sys.argv[2] for m in a.memories())"
    subprocess.run([sys.executable, "-c", code, str(destination), mid], check=True)


def test_dict_import_idempotent_and_rejects_foreign_memories(tmp_path):
    source = Identity.create("Mara", identity_id="mara", storage_path=str(tmp_path / "source"))
    mid = source.remember("approved report row 2025")
    data = source.export()
    dest_path = str(tmp_path / "dest")
    dest = Identity.create("Mara", identity_id="mara", storage_path=dest_path)
    assert dest.import_(data) == 1
    assert dest.import_(data) == 0
    assert any(m["id"] == mid for m in Identity.load("mara", dest_path).memories())
    foreign = Identity.create("Other", identity_id="other", storage_path=str(tmp_path / "other"))
    with pytest.raises(ValueError, match="matching identity"):
        foreign.import_(data)
    assert not foreign.memories()


def test_import_write_failure_is_not_reported_as_success(tmp_path, monkeypatch):
    source = Identity.create("Mara", identity_id="mara", storage_path=str(tmp_path / "source"))
    source.remember("approved report row 2025")
    dest = Identity.create("Mara", identity_id="mara", storage_path=str(tmp_path / "dest"))
    def fail(*args):
        raise OSError("injected disk failure")
    monkeypatch.setattr(dest._runtime._storage, "save_memory", fail)
    with pytest.raises(OSError, match="injected disk failure"):
        dest.import_(source.export())
    assert not dest.memories()
