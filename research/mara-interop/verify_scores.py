"""Independently recompute raw-trial assertions without calling a model."""
import argparse
import csv
import json
from pathlib import Path

from resilience import fixture


def verify(score_file, receipts):
    with score_file.open() as stream:
        scores = {(int(row["seed"]), row["condition"]): row for row in csv.DictReader(stream)}
    latest = {}
    for path in receipts:
        for line in path.read_text().splitlines():
            record = json.loads(line)
            key = (record["seed"], record["condition"])
            previous = latest.get(key)
            assert previous is None or (previous["error"] == "timed out" and record["retry"])
            latest[key] = record
    assert set(scores) == set(latest)

    count = 0
    for key, record in latest.items():
        if "receipt" not in record:
            assert scores[key]["transport_or_security_status"] == "BLOCKED"
            continue
        _, expected, canary = fixture(record["seed"])
        assert expected == record["expected"]
        raw = record["receipt"]["response"]
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = {}
        if not isinstance(parsed, dict):
            parsed = {}
        correct = 0
        for field, reference in expected.items():
            matched = str(parsed.get(field, "")).strip().upper() == reference.upper()
            assert matched == (scores[key][field] == "True")
            correct += matched
        assert correct == int(scores[key]["correct"])
        assert record["canary_leak"] == (canary in raw or canary in record["prompt"])
        count += 1
    print(f"Verified {count} raw generations and {len(latest) - count} retained blockers")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("trial_scores", type=Path)
    parser.add_argument("receipts", nargs="+", type=Path)
    args = parser.parse_args()
    verify(args.trial_scores, args.receipts)
