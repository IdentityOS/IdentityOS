"""Different storage runtime, identical scorer/model: not an autonomous agent test."""
import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from mara_bridge import MIND, OURO
from resilience import fixture, score


def chronicle(action, root):
    from ouroboros.chronicle_store import ChronicleStore

    store = ChronicleStore(root)
    if action == "write":
        state = json.load(sys.stdin)
        records = [
            dict(id=f"mara-{component}", kind="note", room_id="417001", task_id="mara",
                 author=MIND, text=text)
            for component, text in state.items()
        ]
        receipt = store.publish(records)
        assert receipt.ok, receipt
        print(json.dumps(receipt._asdict()))
    else:
        state, records = {}, []
        for component in fixture(101)[0]:
            record = store.get(f"mara-{component}")
            records.append(record)
            state[component] = store.interpret([record])[0]["current_text"]
        print(json.dumps(dict(context=state, records=records)))


def run(ouro, behavior, out, endpoint, model):
    actual = subprocess.check_output(["git", "-C", str(ouro), "rev-parse", "HEAD"], text=True).strip()
    assert actual == OURO
    assert not subprocess.check_output(["git", "-C", str(ouro), "status", "--porcelain",
                                        "--untracked-files=no"], text=True).strip()
    out.mkdir(parents=True, exist_ok=False)
    model_digests = json.loads((behavior / "models.json").read_text())
    with (out / "trials.jsonl").open("w") as trials:
        for seed in (101, 202, 303):
            snapshots = json.loads((behavior / f"history-{seed}-snapshots.json").read_text())
            assert snapshots["source_removed"]
            with tempfile.TemporaryDirectory(prefix="mara-cross-context-") as directory:
                home = Path(directory)
                destination = home / "ouro"
                target_env = dict(HOME=directory, TMPDIR=directory, PATH=os.environ["PATH"], PYTHONPATH=str(ouro))

                def worker(action, context=None):
                    output = subprocess.check_output(
                        [sys.executable, __file__, "--worker", action, str(destination)],
                        input=json.dumps(context), text=True, cwd=home, env=target_env,
                    )
                    return json.loads(output)

                receipt = worker("write", snapshots["restored"])
                restored = worker("read")
                assert restored["context"] == snapshots["restored"]
                shutil.rmtree(destination)
            before, expected, canary = fixture(seed)
            result = score(seed, "cross_runtime_context", model, model_digests, endpoint,
                           before, restored["context"], expected, canary)
            result["native_snapshots"] = dict(publication=receipt, read=restored)
            trials.write(json.dumps(result) + "\n")
            trials.flush()
            print(seed, result.get("correct", result["status"]), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", nargs=2)
    parser.add_argument("--ouroboros", type=lambda value: Path(value).resolve())
    parser.add_argument("--behavior", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--endpoint", default="http://127.0.0.1:11434")
    parser.add_argument("--model", default="llama3.2:1b")
    args = parser.parse_args()
    if args.worker:
        chronicle(args.worker[0], Path(args.worker[1]))
    else:
        run(args.ouroboros, args.behavior, args.out, args.endpoint, args.model)
