"""File writes must preserve the last complete version on failure."""

from unittest.mock import patch

from core.capabilities.file_tools import FileToolsCapability


def test_write_reports_encoded_bytes_and_replace(tmp_path):
    tool = FileToolsCapability({"allowed_roots": [str(tmp_path)]})
    target = tmp_path / "note.txt"
    first = tool._write_file(str(target), "é")
    assert first["status"] == "created"
    assert first["bytes_written"] == 2
    second = tool._write_file(str(target), "new")
    assert second["status"] == "created"  # Existing response contract.
    assert second["operation"] == "replaced"
    assert target.read_text(encoding="utf-8") == "new"


def test_failed_replace_keeps_original_and_cleans_temporary_file(tmp_path):
    tool = FileToolsCapability({"allowed_roots": [str(tmp_path)]})
    target = tmp_path / "note.txt"
    target.write_text("original", encoding="utf-8")
    with patch("core.capabilities.file_tools.os.replace", side_effect=OSError("disk failure")):
        result = tool.call("file_tools.write_file", path=str(target), content="new")
    assert not result.success
    assert target.read_text(encoding="utf-8") == "original"
    assert list(tmp_path.iterdir()) == [target]


def test_failed_flush_keeps_original_and_cleans_temporary_file(tmp_path):
    tool = FileToolsCapability({"allowed_roots": [str(tmp_path)]})
    target = tmp_path / "note.txt"
    target.write_text("original", encoding="utf-8")
    with patch("core.capabilities.file_tools.os.fsync", side_effect=OSError("disk full")):
        result = tool.call("file_tools.write_file", path=str(target), content="new")
    assert not result.success
    assert target.read_text(encoding="utf-8") == "original"
    assert list(tmp_path.iterdir()) == [target]


def test_guarded_write_rejects_wrong_path_and_content_then_verifies_output(tmp_path):
    import hashlib
    from core.capabilities.registry import CapabilityRegistry
    from runtime.persistence import JSONFileBackend

    draft = tmp_path / "unfinished-report.csv"
    output = tmp_path / "completed-report.csv"
    content = "year,observations\n2025,123\n"
    draft.write_bytes(content.encode())
    expected = hashlib.sha256(draft.read_bytes()).hexdigest()
    registry = CapabilityRegistry(JSONFileBackend(root_dir=str(tmp_path / "store")))
    registry.install("mara", "file_tools", config={
        "allowed_roots": [str(tmp_path)],
        "write_contract": {"target": str(output), "sha256": expected},
    })
    registry.grant("mara", "file_tools", "filesystem:write")
    # Exercise the actual registry after reload. The model's success prose
    # is not involved in any assertion.
    registry = CapabilityRegistry(JSONFileBackend(root_dir=str(tmp_path / "store")))
    wrong_path = registry.call("mara", "file_tools.write_file",
                               path=str(draft), content="incorrect")
    wrong_value = registry.call("mara", "file_tools.write_file",
                                path=str(output), content="invented report")
    append = registry.call("mara", "file_tools.append_file",
                           path=str(draft), content="incorrect")
    mkdir = registry.call("mara", "file_tools.create_directory", path=str(tmp_path / "extra"))
    assert not any(r.success for r in (wrong_path, wrong_value, append, mkdir))
    assert not output.exists() and not (tmp_path / "extra").exists()
    assert draft.read_bytes() == content.encode()
    good = registry.call("mara", "file_tools.write_file", path=str(output), content=content)
    assert good.success and good.data["verified_sha256"] == expected
    assert hashlib.sha256(output.read_bytes()).hexdigest() == expected
    assert draft.read_bytes() == output.read_bytes()
    replay = registry.call("mara", "file_tools.write_file", path=str(output), content=content)
    assert not replay.success
    assert output.read_bytes() == content.encode()


def test_guarded_write_does_not_clobber_competing_destination(tmp_path):
    import hashlib
    import os

    output = tmp_path / "completed-report.csv"
    content = "verified"
    tool = FileToolsCapability({
        "allowed_roots": [str(tmp_path)],
        "write_contract": {"target": str(output), "sha256": hashlib.sha256(content.encode()).hexdigest()},
    })
    real_link = os.link
    def competing_link(source, destination):
        output.write_text("competing write", encoding="utf-8")
        return real_link(source, destination)
    with patch("core.capabilities.file_tools.os.link", side_effect=competing_link):
        result = tool.call("file_tools.write_file", path=str(output), content=content)
    assert not result.success
    assert output.read_text(encoding="utf-8") == "competing write"
    assert list(tmp_path.iterdir()) == [output]


def test_guarded_write_rejects_alias(tmp_path):
    import hashlib
    draft = tmp_path / "draft.csv"
    draft.write_text("original", encoding="utf-8")
    output = tmp_path / "output.csv"
    tool = FileToolsCapability({
        "allowed_roots": [str(tmp_path)],
        "write_contract": {"target": str(output), "sha256": hashlib.sha256(b"original").hexdigest()},
    })
    output.symlink_to(draft)
    result = tool.call("file_tools.write_file", path=str(output), content="original")
    assert not result.success
    assert draft.read_text(encoding="utf-8") == "original" and output.is_symlink()
