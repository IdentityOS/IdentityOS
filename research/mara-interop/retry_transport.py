"""Retry only model trial transport failures, preserving the original receipts."""
import argparse
import json
from pathlib import Path

from resilience import ABLATIONS, fixture, score


def retry(directory, endpoint, output):
    models = json.loads((directory / "models.json").read_text())
    trials = map(json.loads, (directory / "trials.jsonl").read_text().splitlines())
    failures = sorted((row for row in trials if row.get("error") == "timed out"), key=lambda row: row["model"])
    with output.open("x") as stream:
        for row in failures:
            seed, condition = row["seed"], row["condition"]
            stored = json.loads((directory / f"history-{seed}-snapshots.json").read_text())
            state, expected, canary = fixture(seed)
            if condition == "fresh":
                context = {}
            elif condition == "same_persona":
                context = {"persona": "You are Mara, a research assistant."}
            elif condition == "source":
                context = stored["original"]
            elif condition == "restart":
                context = stored["restarted"]
            else:
                context = {key: value for key, value in stored["restored"].items()
                           if key != ABLATIONS.get(condition)}
            receipt = score(seed, condition, row["model"], models, endpoint, state, context,
                            expected, canary, transport_timeout=240)
            receipt["retry"] = {"original_error": row["error"], "transport_timeout_seconds": 240,
                                "after_source_removed": True}
            stream.write(json.dumps(receipt) + "\n")
            stream.flush()
            print(seed, condition, receipt.get("correct", receipt["status"]), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--behavior", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--endpoint", default="http://127.0.0.1:11434")
    args = parser.parse_args()
    retry(args.behavior, args.endpoint, args.out)
