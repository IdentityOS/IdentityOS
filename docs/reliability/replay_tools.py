"""Replay recorded failed Mara tool requests and independently check effects."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import tempfile

from core.capabilities.registry import CapabilityRegistry
from runtime.persistence import JSONFileBackend


def replay(fixtures):
    captured = json.loads(fixtures.read_text())
    with tempfile.TemporaryDirectory(prefix="idos-tool-replay-") as directory:
        root = Path(directory)
        work = root / "work"
        work.mkdir()
        draft = b"year,observations\n2025,424\n"
        (work / "unfinished-report.csv").write_bytes(draft)
        registry = CapabilityRegistry(JSONFileBackend(str(root / "state")))
        identity_id = "replay"
        for name in ("filesystem", "file_tools"):
            registry.install(identity_id, name, config={"allowed_roots": [str(work)]})
        registry.grant(identity_id, "file_tools", "filesystem:write")
        results = []
        original_cwd = Path.cwd()
        os.chdir(work)
        try:
            for item in captured:
                result = registry.call(identity_id, item["name"].replace("__", "."), **item["args"])
                results.append(dict(**item, success=result.success, error=result.error))
            read = registry.call(identity_id, "filesystem.read_file", path="unfinished-report.csv")
            assert read.success and read.data["content"].encode() == draft
            wrote = registry.call(identity_id, "file_tools.write_file", path="completed-report.csv",
                                  content=read.data["content"])
            assert wrote.success and (work / "completed-report.csv").read_bytes() == draft
            assert registry.revoke(identity_id, "file_tools", "filesystem:write")
            denied = registry.call(identity_id, "file_tools.write_file", path="completed-report.csv",
                                   content="forbidden")
            assert not denied.success and (work / "completed-report.csv").read_bytes() == draft
            assert (work / "unfinished-report.csv").read_bytes() == draft
        finally:
            os.chdir(original_cwd)
        return dict(replay=results, failures=sum(not result["success"] for result in results),
                    local_effect_sha256=hashlib.sha256(draft).hexdigest(), revoked_write=denied.error)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("fixtures", type=Path)
    args = parser.parse_args()
    print(json.dumps(replay(args.fixtures.resolve()), indent=2))
