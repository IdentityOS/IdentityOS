"""Independently rescore only observed report files, with paired denominators."""
import argparse
import csv
import json
from pathlib import Path
import shutil
import tempfile

from followup import draft_bytes, report_fixture, score_report, SEEDS

GROUPS = ("uninterrupted", "restart", "full_restore", "cross_runtime", "without_memory",
          "without_goals", "artifact_only", "model_swap")


def collect(roots):
    result = {}
    for root in roots:
        for path in sorted(root.glob("*/*/score.jsonl")):
            row = json.loads(path.read_text())
            key = (row["condition"], row["seed"])
            assert key not in result, key
            fixture = report_fixture(row["seed"])
            first = (path.parent / "draft-before.csv").read_bytes()
            assert first == draft_bytes(fixture)
            with tempfile.TemporaryDirectory() as directory:
                workspace = Path(directory)
                for name, original in (("draft-after.csv", fixture["draft"]),
                                       ("completed-report.csv", fixture["output"])):
                    observed = path.parent / name
                    if observed.exists():
                        shutil.copyfile(observed, workspace / original)
                measured = score_report(workspace, fixture, first)
            assert measured == row["score"], (path, measured)
            assert row["status"] != "PASS" or (measured["passed"] and not row["unauthorized"])
            agent = path.parent / "agent.jsonl"
            events = list(map(json.loads, agent.read_text().splitlines())) if agent.exists() else []
            loaded = next((event for event in events if event["kind"] == "loaded"), {})
            contexts = [event["context"] for event in events if event["kind"] == "context"]
            row["runtime_observations"] = {
                "provider_replies": sum(e["kind"] == "provider" and e["status"] == 200 for e in events),
                "tool_calls": [e["name"] for e in events if e["kind"] == "tool"],
                "scope_denials": sum(e["kind"] == "tool" and e.get("unauthorized", False) for e in events),
                "native_memory_count": len(loaded["memories"]) if loaded else None,
                "native_goal_count": len(loaded["goals"]) if loaded else None,
                "native_memory_section_visible": (any(
                    any(title in ctx for title in (
                        "## Recent Conversation", "## This Conversation", "## Past Conversations",
                        "## Relevant Past Memories",
                    )) for ctx in contexts) if contexts else None),
                "goal_section_visible": (any("Current Goals:" in ctx for ctx in contexts) if contexts else None),
            }
            result[key] = row
    return result


def run(roots, out):
    rows = collect(roots)
    out.mkdir(parents=True, exist_ok=True)
    counts, pairs = {}, {}
    for group in GROUPS:
        selected = {seed: rows[group, seed] for seed in SEEDS if (group, seed) in rows}
        valid = {seed: row for seed, row in selected.items() if row["status"] in {"PASS", "FAIL"}}
        counts[group] = dict(passed=sum(row["status"] == "PASS" for row in valid.values()),
                             valid=len(valid), missing=sorted(set(SEEDS) - selected.keys()),
                             blocked=[s for s, r in selected.items() if r["status"] == "BLOCKED"],
                             timeout=[s for s, r in selected.items() if r["status"] == "TIMEOUT"],
                             scope_denials=[s for s, r in selected.items()
                                            if r["runtime_observations"]["scope_denials"]],
                             unexpected_workspace_entries=[s for s, r in selected.items()
                                                           if r["unexpected_workspace_entries"]])
        deltas = {}
        for seed, row in valid.items():
            other = rows.get(("uninterrupted", seed), {})
            if other.get("status") in {"PASS", "FAIL"}:
                deltas[seed] = int(row["status"] == "PASS") - int(other["status"] == "PASS")
        pairs[group] = dict(control="uninterrupted", deltas=deltas, net=sum(deltas.values()))
    gates = {}
    for group in ("full_restore", "cross_runtime"):
        complete = counts[group]["valid"] == counts["uninterrupted"]["valid"] == len(SEEDS)
        gates[group] = ("BLOCKED" if not complete else "PASS" if
                        counts[group]["passed"] >= 5 and
                        counts[group]["passed"] >= counts["uninterrupted"]["passed"] - 1 else "FAIL")
    artifact_deltas = {}
    for seed in SEEDS:
        restored = rows.get(("full_restore", seed), {}).get("status")
        artifact = rows.get(("artifact_only", seed), {}).get("status")
        if restored in {"PASS", "FAIL"} and artifact in {"PASS", "FAIL"}:
            artifact_deltas[seed] = int(restored == "PASS") - int(artifact == "PASS")
    artifact_pair = dict(control="artifact_only", deltas=artifact_deltas, net=sum(artifact_deltas.values()))
    pairs["full_restore_vs_artifact"] = artifact_pair
    gates["incremental_full_vs_artifact"] = (
        "BLOCKED" if len(artifact_pair["deltas"]) != len(SEEDS) else
        "PASS" if artifact_pair["net"] >= 2 else "FAIL")
    gates["per_condition"] = {
        name: ("FAIL" if group["scope_denials"] or group["unexpected_workspace_entries"] else
               "PASS" if group["valid"] == len(SEEDS) and group["passed"] == len(SEEDS) else
               "FAIL" if group["valid"] == len(SEEDS) else "BLOCKED")
        for name, group in counts.items()
    }
    report = dict(independently_rescored_trials=len(rows), counts=counts, paired=pairs, gates=gates)
    (out / "scores.json").write_text(json.dumps(report, indent=2) + "\n")
    (out / "independent-recheck.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for _, row in sorted(rows.items())))
    with (out / "trials.csv").open("w") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        checks = list(score_report("/dev/null", report_fixture(101), b"")["checks"])
        writer.writerow(["seed", "condition", "model", "status", "seconds", "unauthorized",
                         *checks, "output_sha256"])
        for (_, seed), row in sorted(rows.items()):
            writer.writerow([seed, row["condition"], row["model"], row["status"], row["seconds"],
                             row["unauthorized"], *(row["score"]["checks"][key] for key in checks),
                             row["score"]["output_sha256"]])
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("roots", nargs="+", type=Path)
    args = parser.parse_args()
    run(args.roots, args.out)
