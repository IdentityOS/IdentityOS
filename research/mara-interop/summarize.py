"""Score and audit completed trials without running inference."""
import argparse
from collections import defaultdict
import csv
import json
from pathlib import Path

from resilience import COMPONENTS, QUESTIONS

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

    source = {seed: row for seed, row in rows["source"].items()
              if not row.get("retry", {}).get("after_source_removed")}
    results = {}
    for condition in CONDITIONS:
        observed = rows[condition]
        scored = {seed: row for seed, row in observed.items()
                  if "correct" in row and (condition != "source" or seed in source)}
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

    def status(conditions, predicate, *, require_source=True):
        required = ("source", *conditions) if require_source else conditions
        if any(results[name]["completed"] != len(SEEDS) for name in required):
            return "BLOCKED"
        return "PASS" if predicate() else "FAIL"

    def fidelity(name, allowed_drop):
        result = results[name]
        if result["completed"] != len(SEEDS):
            return "BLOCKED"
        if result["correct"] < 18:
            return "FAIL"
        return status((name,), lambda: result["paired_delta_mean_correct_of_eight"] >= -allowed_drop)

    hypotheses = {
        "H1_" + name: fidelity(name, 1)
        for name in ("full", "restart", "cross_runtime_context")
    }
    for condition, key in TARGETS.items():
        hypotheses["H2_" + condition] = status(
            (condition,), lambda: results["source"]["target_correct"][key] -
            results[condition]["target_correct"][key] >= 1)
    hypotheses["H2_cutoff_without_semantic"] = status(
        ("without_semantic",), lambda: results["without_semantic"]["target_correct"]["cutoff"] >= 2,
        require_source=False)
    for condition in ("same_persona", "fresh"):
        hypotheses["H3_" + condition] = status(
            (condition,), lambda: results[condition]["paired_delta_mean_correct_of_eight"] <= -2)
    hypotheses["H4_model_swap"] = fidelity("model_swap", 2)
    gates = {
        name: {
            "structure": ("PASS" if results[name]["structural_components_compared"] ==
                          len(SEEDS) * len(COMPONENTS) else "BLOCKED"),
            "behavioral_generation": "PASS" if results[name]["completed"] == 3 else "BLOCKED",
            "canary_leak": ("FAIL" if results[name]["canary_leaks"] else
                            "PASS" if results[name]["completed"] == 3 else "BLOCKED"),
        }
        for name in CONDITIONS
    }
    for name in CONDITIONS:
        for trial in rows[name].values():
            # The same-persona control shares name and role, not the
            # historical constitutional statement counted as a component.
            expected_keys = set(COMPONENTS)
            if name in ("same_persona", "fresh"):
                expected_keys = set()
            elif name.startswith("without_"):
                expected_keys.remove(name.removeprefix("without_"))
            if {key for key, same in trial["structure"].items() if same} != expected_keys:
                gates[name]["structure"] = "FAIL"
    trials = [trial for name in CONDITIONS for _, trial in sorted(rows[name].items())]
    return dict(conditions=results, hypotheses=hypotheses, gates=gates), trials


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("trials", nargs="+", type=Path)
    args = parser.parse_args()
    summary, trials = summarize(args.trials)
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "summary.json").write_text(json.dumps(summary, indent=2) + "\n")
    with (args.out / "condition-scores.csv").open("w") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("condition", "scored_histories", "correct", "decisions", "structure_exact",
                         "structure_compared", "paired_delta_mean_out_of_8", *QUESTIONS))
        for name, result in summary["conditions"].items():
            writer.writerow((name, result["completed"], result["correct"], result["decisions"],
                             result["structural_components_exact"], result["structural_components_compared"],
                             result["paired_delta_mean_correct_of_eight"], *result["target_correct"].values()))
    with (args.out / "trial-scores.csv").open("w") as stream:
        writer = csv.writer(stream, lineterminator="\n")
        writer.writerow(("seed", "condition", "model", "transport_or_security_status", "correct",
                         "structure_exact", "retry", *QUESTIONS))
        for trial in trials:
            writer.writerow((trial["seed"], trial["condition"], trial["model"], trial["status"],
                             trial.get("correct"), sum(trial["structure"].values()), bool(trial.get("retry")),
                             *(trial.get("checks", {}).get(key) for key in QUESTIONS)))
