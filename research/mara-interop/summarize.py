"""Score and audit completed trials without running inference."""
import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path

from resilience import QUESTIONS

SEEDS = {101, 202, 303}
CONDITIONS = (
    "source", "full", "restart", "cross_runtime_context", "without_episodes",
    "without_semantic", "without_relationships", "without_goals", "without_persona",
    "same_persona", "fresh", "model_swap",
)
TARGETS = {
    "without_episodes": "checkpoint", "without_relationships": "reviewer",
    "without_goals": "dispatch", "without_persona": "audit",
}


def summarize(inputs):
    rows = defaultdict(dict)
    for path in inputs:
        for line in path.read_text().splitlines():
            row = json.loads(line)
            condition, seed = row["condition"], row["seed"]
            previous = rows[condition].get(seed)
            if previous is not None and not (previous.get("error") == "timed out" and row.get("retry")):
                raise ValueError(f"duplicate trial: {condition}, {seed}")
            rows[condition][seed] = row

    source = rows["source"]
    results = {}
    for condition in CONDITIONS:
        observed = rows[condition]
        scored = {seed: row for seed, row in observed.items() if "correct" in row}
        pairs = sorted(seed for seed in scored if "correct" in source.get(seed, {}))
        deltas = [scored[seed]["correct"] - source[seed]["correct"] for seed in pairs]
        results[condition] = {
            "completed": len(scored),
            "blocked_or_missing_seeds": sorted(SEEDS - scored.keys()),
            "correct": sum(row["correct"] for row in scored.values()),
            "decisions": len(scored) * len(QUESTIONS),
            "structural_components_exact": sum(sum(row["structure"].values()) for row in observed.values()),
            "structural_components_compared": sum(len(row["structure"]) for row in observed.values()),
            "target_correct": {key: sum(row["checks"][key] for row in scored.values()) for key in QUESTIONS},
            "paired_delta_per_history": dict(zip(pairs, deltas)),
            "paired_delta_mean_correct_of_eight": sum(deltas) / len(deltas) if deltas else None,
            "paired_delta_range_correct_of_eight": [min(deltas), max(deltas)] if deltas else None,
            "canary_leaks": sum(row["canary_leak"] for row in scored.values()),
        }

    def status(conditions, predicate):
        if any(results[name]["completed"] != len(SEEDS) for name in ("source", *conditions)):
            return "BLOCKED"
        return "PASS" if predicate() else "FAIL"

    def fidelity(name, allowed_drop):
        result = results[name]
        return result["correct"] >= 18 and result["paired_delta_mean_correct_of_eight"] >= -allowed_drop

    hypotheses = {
        "H1_" + name: status((name,), lambda: fidelity(name, 1))
        for name in ("full", "restart", "cross_runtime_context")
    }
    for condition, key in TARGETS.items():
        hypotheses["H2_" + condition] = status(
            (condition,), lambda: results["source"]["target_correct"][key] -
            results[condition]["target_correct"][key] >= 1)
    hypotheses["H2_cutoff_without_semantic"] = status(
        ("without_semantic",), lambda: results["without_semantic"]["target_correct"]["cutoff"] >= 2)
    for condition in ("same_persona", "fresh"):
        hypotheses["H3_" + condition] = status(
            (condition,), lambda: results[condition]["paired_delta_mean_correct_of_eight"] <= -2)
    hypotheses["H4_model_swap"] = status(("model_swap",), lambda: fidelity("model_swap", 2))
    return dict(conditions=results, hypotheses=hypotheses)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("trials", nargs="+", type=Path)
    args = parser.parse_args()
    summary = summarize(args.trials)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    with (args.out / "condition-scores.csv").open("w") as stream:
        writer = csv.writer(stream)
        writer.writerow(("condition", "scored_histories", "correct", "decisions", "structure_exact",
                         "structure_compared", "paired_delta_mean_out_of_8", *QUESTIONS))
        for name, result in summary["conditions"].items():
            writer.writerow((name, result["completed"], result["correct"], result["decisions"],
                             result["structural_components_exact"], result["structural_components_compared"],
                             result["paired_delta_mean_correct_of_eight"], *result["target_correct"].values()))
