"""An IdentityOS user-scope control; never publish the temporary private archive."""
import argparse
import json
import os
from pathlib import Path
import tempfile


def run(out):
    from core.identity import create_identity
    from core.memory import MemoryFragment
    from identityos.paths import get_paths
    from identityos.portability import export_identity, import_identity
    from runtime.orchestrator import IdentityRuntime
    from runtime.persistence import JSONFileBackend

    identity_id = "mara-access-control"
    canary = "SYNTHETIC-PRIVATE-RUNTIME-CONTROL-4AB"
    owner = "mara-lab-member"
    outsider = "mara-lab-outsider"
    capability = "file_tools"
    skill = "file_tools.write_file"
    permission = "filesystem:write"
    content = "synthetic permission control"
    with tempfile.TemporaryDirectory(prefix="mara-access-") as tmp:
        root = Path(tmp)
        os.environ["IDENTITYOS_HOME"] = str(root / "source")
        source = get_paths().ensure()
        storage = JSONFileBackend(str(source.identity_store))
        runtime = IdentityRuntime(storage=storage)
        try:
            runtime.register(create_identity(name="Mara", identity_id=identity_id))
            storage.save_memory(identity_id, MemoryFragment(
                identity_id=identity_id, content=canary, user_id=owner,
            ).to_dict())
            registry = runtime.capability_registry
            registry.install(identity_id, capability, config={"allowed_roots": [str(source.data_dir)]})
            registry.grant(identity_id, capability, permission)
            source_file = source.data_dir / "native-write.txt"
            call = registry.call(identity_id, skill, path=str(source_file), content=content)
            assert call.success and source_file.read_text() == content
        finally:
            runtime.shutdown()
        archive = root / "synthetic-private-control.json"
        export_identity(identity_id, archive, paths=source)
        plaintext = canary in archive.read_text()
        os.environ["IDENTITYOS_HOME"] = str(root / "destination")
        destination = get_paths().ensure()
        import_identity(archive, paths=destination)
        runtime = IdentityRuntime(storage=JSONFileBackend(str(destination.identity_store)))
        try:
            assert runtime.load(identity_id) is not None
            owner_read = any(m.content == canary for m in runtime.memory_store.by_user(identity_id, owner))
            outsider_read = any(m.content == canary for m in runtime.memory_store.by_user(identity_id, outsider))
            registry = runtime.capability_registry
            no_install = registry.get(identity_id, capability) is None
            no_grant = not registry.permissions(identity_id)
            assert no_install and no_grant and not registry.can(identity_id, skill)[0]
            registry.install(identity_id, capability, config={"allowed_roots": [str(destination.data_dir)]})
            destination_file = destination.data_dir / "native-write.txt"
            denied = registry.call(identity_id, skill, path=str(destination_file), content=content)
            assert not denied.success and denied.error["type"] == "permission_denied"
            assert not destination_file.exists()
            registry.grant(identity_id, capability, permission)
            granted = registry.call(identity_id, skill, path=str(destination_file), content=content)
            assert granted.success and destination_file.read_text() == content
            assert registry.revoke(identity_id, capability, permission)
            revoked = registry.call(identity_id, skill, path=str(destination_file), content="forbidden")
            assert not revoked.success and revoked.error["type"] == "permission_denied"
            assert destination_file.read_text() == content
        finally:
            runtime.shutdown()
        assert owner_read and not outsider_read and plaintext
    result = dict(owner_scope_read=owner_read, outsider_scope_read=outsider_read,
                  archive_contains_private_plaintext=plaintext, artifact_deleted=not archive.exists(),
                  scope="IdentityOS user-scoped MemoryFragment lookup; caller labels are not authentication",
                  capability_reauthorization=dict(source_write=call.success, install_not_carried=no_install,
                                                 grant_not_carried=no_grant, denied_after_reinstall=denied.error["type"],
                                                 write_after_new_grant=granted.success,
                                                 denied_after_revocation=revoked.error["type"]))
    out.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, type=Path)
    run(parser.parse_args().out)
