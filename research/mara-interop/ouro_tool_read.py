"""Direct native memory_read tool probe over an independently rebuilt public store."""
import argparse
import json
from pathlib import Path
import tempfile

from ouroboros import dialogue_store
from ouroboros.chronicle_store import ChronicleStore
from ouroboros.dialogue_provenance import row_author
from ouroboros.tools.chronicle import _memory_read
from ouroboros.tools.registry import ToolContext


def run(bridge, out):
    data = json.loads(bridge.read_text())
    with tempfile.TemporaryDirectory(prefix="mara-ouro-tool-") as directory:
        root = Path(directory)
        for message in data["messages"]:
            dialogue_store.append(root, "chat", message["row"], emit_live=False)
        store = ChronicleStore(root)
        assert store.ensure_activated(wait=True)["kind"] == "activation"
        assert store.publish(data["records"]).ok
        expected_room = data["messages"][0]["row"]["chat_id"]
        room_contexts = {}
        for room in (expected_room, expected_room + 1):
            ctx = ToolContext(repo_dir=root, drive_root=root, task_id="mara", current_chat_id=room)
            reads = [_memory_read(ctx, source_ref=message["ref"]) for message in data["messages"]]
            correction_view = _memory_read(ctx, node_id=data["records"][0]["id"])
            assert all(message["row"]["text"] in view for message, view in zip(data["messages"], reads, strict=True))
            assert all(message["row"]["text"] in correction_view for message in data["messages"])
            room_contexts[str(room)] = dict(source_reads=reads, chronicle_read=correction_view)
    result = dict(room_contexts=room_contexts, human_source_authors=[
        row_author(message["row"]) for message in data["messages"]],
        contextual_room_is_acl=False,
        boundary="Direct native tool handler, not an authenticated gateway or a per-principal permit")
    out.write_text(json.dumps(result, indent=2) + "\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--bridge", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    run(args.bridge, args.out)
