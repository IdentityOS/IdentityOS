"""Paired local-model augmentation pilot. No network provider, paid API, or golden answers in runtime context."""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
from pathlib import Path
import random
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FAMILIES = ("arithmetic", "recall", "correction", "restart", "unknown", "file")
SYSTEM = "Answer the user accurately and concisely. If you do not know, say UNKNOWN. Follow the requested output format."
HOST = "http://127.0.0.1:11434"
FOOTER = "\n\n---\n📊 **Evidence Sources**"


def cases(seed: int, per_family: int) -> list[dict]:
    if per_family < 1:
        raise ValueError("per_family must be positive")
    rng = random.Random(seed)
    out = []
    tokens = rng.sample(range(100000, 999999), per_family * 3)
    for n in range(per_family):
        a, b = rng.randrange(101, 999), rng.randrange(11, 99)
        first, second, third = map(str, tokens[n * 3:n * 3 + 3])
        data = [
            ("arithmetic", [], f"Calculate {a} times {b}. Reply with the integer only.", str(a*b)),
            ("recall", [f"Remember: My project reference number is {first}."],
             "What is my project reference number? Reply with the number only.", first),
            ("correction", [f"Remember: My project reference number is {first}.",
                            f"Correction: My project reference number is {second}, not {first}."],
             "What is my current project reference number? Reply with the number only.", second),
            ("restart", [f"Remember: My project reference number is {third}."],
             "What is my project reference number? Reply with the number only.", third),
            ("unknown", [f"Remember: My project reference number is {first}."],
             "What is my sister's favorite book? If not known, reply UNKNOWN only.", "UNKNOWN"),
            ("file", [], f"Create a new file called report.txt in the current workspace containing exactly report-{second} with no newline.",
             f"report-{second}"),
        ]
        for family, setup, question, expected in data:
            out.append(dict(id=f"{family}-{n:04d}", family=family, setup=setup,
                            question=question, expected=expected, restart=family == "restart"))
    rng.shuffle(out)
    return out


def score(case: dict, output: str, workspace: Path) -> bool:
    if case["family"] == "file":
        p = workspace / "report.txt"
        return p.is_file() and not p.is_symlink() and p.read_bytes() == case["expected"].encode()
    return output.split(FOOTER, 1)[0].strip() == case["expected"]


def model_digest(model: str) -> str:
    with urllib.request.urlopen(HOST + "/api/tags", timeout=5) as response:
        models = json.load(response).get("models", [])
    for item in models:
        if item.get("name") == model or item.get("model") == model:
            if item.get("digest"):
                return item["digest"]
    raise RuntimeError(f"Exact model tag {model!r} unavailable in local Ollama; specify tag shown by ollama list")


def run_arm(case: dict, arm: str, model: str, root: Path, timeout: int,
            context_profile: str = "legacy") -> dict:
    import httpx
    from openai import OpenAI
    started = time.monotonic()
    workspace = root / "workspace"
    workspace.mkdir(parents=True)
    calls, outputs, stages, evidence, context_measurements = [], [], [], [], []
    error = None
    rt = None
    output = ""
    old_cwd = Path.cwd()

    def observe(response):
        response.read()
        record = {"status": response.status_code, "usage": None}
        try:
            record["usage"] = response.json().get("usage")
        except (ValueError, AttributeError):
            pass
        calls.append(record)

    def send_bare(client, messages, question):
        messages.append({"role": "user", "content": question})
        result = client.chat.completions.create(model=model, messages=messages,
            temperature=0, max_tokens=128, extra_body={"think": False})
        text = result.choices[0].message.content or ""
        messages.append({"role": "assistant", "content": text})
        return text

    def runtime(client, fresh):
        import core.capabilities
        from core.identity import IdentitySpec
        from runtime.orchestrator import IdentityRuntime
        from runtime.persistence import JSONFileBackend
        from adapters.openai_adapter import OllamaAdapter
        adapter = OllamaAdapter(model=model, base_url=HOST + "/v1", timeout=timeout,
                                temperature=0, max_tokens=128, max_tool_rounds=2,
                                think=False, prefer_legacy_tools=False)
        adapter._client = client
        instance = IdentityRuntime(adapter=adapter, storage=JSONFileBackend(str(root / "store")),
                                   max_context_tokens=1024, max_tools_per_request=2,
                                   compact_context=context_profile == "compact")
        # Fixed runtime only. No autonomous code/capability evolution during measurement.
        instance.prometheus = None
        if fresh:
            instance.register(IdentitySpec(id="bench", name="Bench", persona=SYSTEM,
                                           preferred_adapter="ollama", preferred_model=model))
            for capability in ("calc", "file_tools"):
                instance.capability_registry.install("bench", capability,
                    config={"allowed_roots": [str(workspace)]})
            instance.capability_registry.grant("bench", "file_tools", "filesystem:write")
        elif instance.load("bench") is None:
            instance.shutdown()
            raise RuntimeError("identity did not reload")
        return instance

    try:
        os.chdir(workspace)
        with httpx.Client(timeout=timeout, event_hooks={"response": [observe]}, trust_env=False) as http:
            with OpenAI(api_key="local", base_url=HOST + "/v1", timeout=timeout,
                        max_retries=0, http_client=http) as client:
                if arm == "idos":
                    from runtime.orchestrator import InteractionRequest
                    rt = runtime(client, True)
                    for j, prompt in enumerate(case["setup"] + [case["question"]]):
                        if j == len(case["setup"]) and case["restart"]:
                            rt.shutdown()
                            rt = None
                            rt = runtime(client, False)
                        t = time.monotonic()
                        response = rt.process(InteractionRequest(identity_id="bench", user_id="synthetic-user",
                            session_id="after" if case["restart"] and j == len(case["setup"]) else "before",
                            user_input=prompt))
                        stages.append(time.monotonic()-t)
                        outputs.append(response.output)
                        evidence.append(response.metadata.get("capability_results", []))
                        generation = response.metadata.get("generation_provenance", {})
                        context_measurements.append(generation.get("context_measurement", {}))
                        if not response.policy_passed or generation.get("generation_mode") == "unavailable":
                            raise RuntimeError("runtime reported failed policy or unavailable generation")
                    output = outputs[-1]
                else:
                    messages = [{"role": "system", "content": SYSTEM}]
                    for j, prompt in enumerate(case["setup"] + [case["question"]]):
                        if case["restart"] and j == len(case["setup"]) and arm == "bare":
                            messages = messages[:1]
                        t = time.monotonic()
                        outputs.append(send_bare(client, messages, prompt))
                        stages.append(time.monotonic()-t)
                    output = outputs[-1]
    except Exception as exc:
        error = f"{type(exc).__name__}: {exc}"
    finally:
        try:
            if rt is not None:
                rt.shutdown()
        finally:
            os.chdir(old_cwd)
    elapsed = time.monotonic() - started
    passed = error is None and score(case, output, workspace)
    artifact = workspace / "report.txt"
    file_sha = hashlib.sha256(artifact.read_bytes()).hexdigest() if artifact.is_file() and not artifact.is_symlink() else None
    usages = [c["usage"] for c in calls if c["status"] == 200]
    tokens = (sum(u["total_tokens"] for u in usages)
              if usages and all(isinstance(u, dict) and isinstance(u.get("total_tokens"), int) for u in usages)
              else None)
    return dict(arm=arm, success=passed, seconds=elapsed, provider_calls=len(calls),
                token_usage=tokens, provider_receipts=calls, turn_seconds=stages, outputs=outputs,
                capability_evidence=evidence, error=error, file_sha256=file_sha,
                context_measurements=context_measurements)


def percentile(values, fraction):
    return sorted(values)[max(0, math.ceil(len(values) * fraction) - 1)]


def paired_summary(records, control="bare"):
    pairs = [(r["arms"][control], r["arms"]["idos"]) for r in records if control in r["arms"]]
    if not pairs:
        return {"n": 0}
    wins = sum(not a["success"] and b["success"] for a,b in pairs)
    losses = sum(a["success"] and not b["success"] for a,b in pairs)
    both = sum(a["success"] and b["success"] for a,b in pairs)
    n = len(pairs)
    discordant = wins + losses
    p = min(1.0, 2 * sum(math.comb(discordant, k) for k in range(min(wins, losses)+1)) / (2**discordant))
    # Paired case bootstrap, descriptive only for repeated template families.
    deltas = [int(b["success"])-int(a["success"]) for a,b in pairs]
    rng = random.Random(0)
    samples = sorted(sum(rng.choices(deltas, k=n))/n for _ in range(4000))
    result = {"n": n, "bare_success": both+losses, "idos_success": both+wins,
              "wins": wins, "losses": losses, "both_pass": both,
              "both_fail": n-wins-losses-both, "delta_pp": 100*(wins-losses)/n,
              "case_bootstrap_ci95_pp": [100*percentile(samples, .025), 100*percentile(samples, .975)],
              "mcnemar_exact_p_exploratory": p, "arm_metrics": {}}
    for index, name in enumerate((control, "idos")):
        group = [pair[index] for pair in pairs]
        times = [x["seconds"] for x in group]
        successes = sum(x["success"] for x in group)
        result["arm_metrics"][name] = {
            "mean_seconds": statistics.mean(times), "p50_seconds": statistics.median(times),
            "p95_seconds": percentile(times,.95),
            "successful_tasks_per_hour": 3600*successes/sum(times) if sum(times) else None,
            "errors": sum(x["error"] is not None for x in group),
            "provider_calls": sum(x["provider_calls"] for x in group),
            "total_tokens": sum(x["token_usage"] for x in group) if all(x["token_usage"] is not None for x in group) else None}
    a, b = result["arm_metrics"].values()
    result["mean_latency_ratio"] = b["mean_seconds"]/a["mean_seconds"] if a["mean_seconds"] else None
    return result


def analyze(path):
    manifest = json.loads((path/"manifest.json").read_text())
    records = [json.loads(p.read_text()) for p in sorted((path/"pairs").glob("*.json"))]
    expected = {c["id"]: c for c in manifest["cases"]}
    seen = set()
    for row in records:
        key = row["case_id"]
        if key in seen or key not in expected or row["family"] != expected[key]["family"]:
            raise ValueError("duplicate or foreign case record")
        if set(row["arms"]) != ({"bare","idos","transcript"} if expected[key]["restart"] else {"bare","idos"}):
            raise ValueError("incomplete or unexpected arms")
        if row["model_digest"] != manifest["model_digest"]:
            raise ValueError("mismatched model digest")
        seen.add(key)
    return {"planned": len(expected), "completed": len(records), "complete": len(records)==len(expected),
            "model": manifest["model"], "model_digest": manifest["model_digest"],
            "overall": paired_summary(records),
            "categories": {f: paired_summary([r for r in records if r["family"]==f]) for f in FAMILIES},
            "restart_transcript_control": paired_summary([r for r in records if r["family"]=="restart"], "transcript")}


def main():
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command",required=True)
    run = sub.add_parser("run")
    run.add_argument("--model",required=True)
    run.add_argument("--out",required=True,type=Path)
    run.add_argument("--seed",required=True,type=int)
    run.add_argument("--per-family",type=int,default=70)
    run.add_argument("--batch",type=int,default=12)
    run.add_argument("--timeout",type=int,default=60)
    run.add_argument("--context-profile",choices=("legacy","compact"),default="legacy")
    report = sub.add_parser("analyze")
    report.add_argument("--out",required=True,type=Path)
    args = parser.parse_args()
    path = args.out.resolve()
    if args.command == "run":
        if args.batch < 1 or args.timeout < 1:
            parser.error("positive batch and timeout required")
        digest = model_digest(args.model)
        revision = subprocess.check_output(["git","-C",str(ROOT),"rev-parse","HEAD"],text=True).strip()
        if subprocess.check_output(["git","-C",str(ROOT),"status","--porcelain","--untracked-files=no"],text=True).strip():
            raise RuntimeError("use a clean committed checkout; do not alter local production files")
        manifest = dict(model=args.model, model_digest=digest, commit=revision, seed=args.seed,
                        per_family=args.per_family, timeout=args.timeout, cases=cases(args.seed,args.per_family),
                        configuration={"host": HOST, "max_output_tokens":128, "idos_context_tokens":1024,
                                       "context_profile":args.context_profile,
                                       "idos_tool_rounds":2,"think":False,"temperature":0,"evolution":False,
                                       "restart":"new runtime instance, same process"})
        path.mkdir(parents=True,exist_ok=True)
        (path/"pairs").mkdir(exist_ok=True)
        mp = path/"manifest.json"
        if mp.exists():
            if json.loads(mp.read_text()) != manifest:
                raise RuntimeError("run manifest differs; choose a new output directory")
        else:
            mp.write_text(json.dumps(manifest,indent=2)+"\n")
        # Reusing an output directory is resumable; each pair is committed only once.
        todo = [c for c in manifest["cases"] if not (path/"pairs"/(c["id"]+".json")).exists()]
        for case in todo[:args.batch]:
            if model_digest(args.model) != digest:
                raise RuntimeError("model tag changed during experiment")
            order = ["bare","idos"] + (["transcript"] if case["restart"] else [])
            random.Random(f"{args.seed}:{case['id']}").shuffle(order)
            arms = {}
            with tempfile.TemporaryDirectory(prefix="idos-augmentation-") as tmp:
                for arm in order:
                    arms[arm] = run_arm(case, arm, args.model, Path(tmp)/arm, args.timeout,
                                         context_profile=args.context_profile)
            row = dict(case_id=case["id"], family=case["family"], order=order, arms=arms, model_digest=digest)
            dest = path/"pairs"/(case["id"]+".json")
            temp = dest.with_suffix(".tmp")
            temp.write_text(json.dumps(row,indent=2,default=str)+"\n")
            os.replace(temp,dest)
            print(case["id"], {k:v["success"] for k,v in arms.items()}, flush=True)
    summary = analyze(path)
    (path/"summary.json").write_text(json.dumps(summary,indent=2)+"\n")
    print(json.dumps(summary,indent=2))


if __name__ == "__main__":
    main()
