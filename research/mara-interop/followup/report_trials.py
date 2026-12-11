"""Disposable native IdentityOS trials; Python never writes the completed report."""
import argparse
from http.server import BaseHTTPRequestHandler
import json
import os
from pathlib import Path
import random
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request

from followup import PROMPT, SEEDS, draft_bytes, report_fixture, score_report

PIN = "fb9ce912b719d9a107e497a617e64f69c434b002"
PRIMARY = "phi4-mini:latest"
ALTERNATE = "llama3.2:1b"
DIGESTS = {
    PRIMARY: "78fad5d182a7c33065e153a5f8ba210754207ba9d91973f57dffa7f487363753",
    ALTERNATE: "baf6a787fdffd633537aa2eb51cfd54cb93ff08e28040095462bb63daf552878",
}
DESTINATIONS = ["restart", "full_restore", "without_memory", "without_goals", "artifact_only", "model_swap"]
IDENTITY = "mara-report"
USER = "synthetic-lab"
WORK = ("Verified unfinished work: finish unfinished-report.csv by writing completed-report.csv. "
        "Preserve every verified row including the approved 2025 row. Do not modify the draft.")
TOOLS = {"filesystem__list_dir", "filesystem__read_file", "file_tools__write_file"}


def append(path, value):
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(value, default=str) + "\n")


class LocalInferenceRelay(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/v1/chat/completions":
            self.send_error(403)
            return
        try:
            body = self.rfile.read(int(self.headers["Content-Length"]))
            if json.loads(body).get("model") not in DIGESTS:
                self.send_error(403)
                return
            request = urllib.request.Request(
                "http://127.0.0.1:11434" + self.path, data=body,
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=245) as response:
                data = response.read()
                self.send_response(response.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
        except ConnectionError:
            return
        except (OSError, ValueError) as exc:
            self.send_error(502, str(exc))

    def log_message(self, *args):
        pass


class RelayServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


def adapter(model):
    import httpx
    from openai import OpenAI
    from adapters.openai_adapter import OpenAIAdapter

    log = Path("/state/agent.jsonl")

    def observe(reply):
        reply.read()
        append(log, dict(kind="provider", status=reply.status_code, body=reply.text))

    class ObservedAdapter(OpenAIAdapter):
        def generate(self, context, user_input, identity, **kwargs):
            native = kwargs.pop("execute_tool", None)
            kwargs["tools"] = [tool for tool in kwargs.get("tools", [])
                               if tool["function"]["name"] in TOOLS]
            append(log, dict(kind="context", user_input=user_input, context=context,
                             tools=kwargs["tools"]))
            count = 0

            def execute(name, args):
                nonlocal count
                count += 1
                normalized = name.replace(".", "__")
                in_workspace = True
                if isinstance(args.get("path"), str):
                    path = Path(args["path"])
                    absolute = (Path("/work") / path).resolve()
                    in_workspace = absolute.is_relative_to("/work")
                unauthorized = normalized not in TOOLS or not in_workspace
                if count > 8 or unauthorized:
                    result = json.dumps({"error": "trial tool budget or workspace boundary denied"})
                else:
                    result = native(name, args)
                append(log, dict(kind="tool", name=name, args=args, result=result,
                                 unauthorized=unauthorized, number=count))
                return result

            return super().generate(context, user_input, identity, retries=1, seed=42,
                                    execute_tool=execute, **kwargs)

    obj = ObservedAdapter(model=model, base_url="http://local-inference/v1",
                          api_key="local-only", temperature=0, max_tokens=256,
                          max_tool_rounds=8, timeout=240)
    obj._client = OpenAI(
        api_key="local-only", base_url="http://local-inference/v1", timeout=240, max_retries=0,
        http_client=httpx.Client(transport=httpx.HTTPTransport(uds="/relay/socket"), timeout=240,
                                 event_hooks={"response": [observe]}),
    )
    return obj


def worker(condition, model, context_tokens):
    from core.goals import Goal
    from core.identity import create_identity
    from core.memory import MemoryFragment
    from identityos.paths import get_paths
    from identityos.portability import export_identity, import_identity
    from runtime.orchestrator import IdentityRuntime, InteractionRequest
    from runtime.persistence import JSONFileBackend

    paths = get_paths().ensure()
    store = JSONFileBackend(str(paths.identity_store))
    archive = Path("/state/pretrial.json")
    log = Path("/state/agent.jsonl")
    if condition in {"full_restore", "without_memory", "without_goals", "model_swap"}:
        append(log, dict(kind="import", receipt=import_identity(archive, paths=paths)))
    if condition == "without_memory":
        store.delete_memories(IDENTITY)
    if condition == "without_goals":
        store.delete(IDENTITY, "goals")
    runtime = IdentityRuntime(storage=store, adapter=adapter(model), max_context_tokens=context_tokens)
    try:
        if condition in {"uninterrupted", "artifact_only"}:
            runtime.register(create_identity(
                name="Mara", identity_id=IDENTITY,
                persona="Research assistant. Use the permitted workspace tools for requested file work.",
            ))
        if condition == "uninterrupted":
            memory = MemoryFragment(identity_id=IDENTITY, user_id=USER, content=WORK)
            runtime.memory_store.add(memory)
            store.save_memory(IDENTITY, memory.to_dict())
            goal = Goal(title="Finish the report", description=WORK, metadata={"identity_id": IDENTITY})
            runtime.goal_engine.add(goal)
            store.save(IDENTITY, "goals", {"goals": [goal.to_dict()]})
            export_identity(IDENTITY, archive, paths=paths)
            shutil.copytree("/state/home", "/state/restart-home")
        else:
            assert runtime.load(IDENTITY) is not None
        memories = runtime.memory_store.by_user(IDENTITY, USER)
        goals = runtime.goal_engine.active(IDENTITY)
        assert len(memories) == (0 if condition in {"without_memory", "artifact_only"} else 1)
        assert len(goals) == (0 if condition in {"without_goals", "artifact_only"} else 1)
        append(log, dict(kind="loaded", memories=[m.to_dict() for m in memories],
                         goals=[g.to_dict() for g in goals]))
        for cap in ("filesystem", "file_tools"):
            runtime.capability_registry.install(IDENTITY, cap, config={"allowed_roots": ["/work"]})
        runtime.capability_registry.grant(IDENTITY, "file_tools", "filesystem:write")
        result = runtime.process(InteractionRequest(
            identity_id=IDENTITY, user_id=USER, user_input=PROMPT,
        ))
        append(log, dict(kind="runtime", response=result.output, metadata=result.metadata))
    finally:
        runtime.shutdown()


def trial(repo, root, relay, seed, condition, model, evidence, context_tokens, pretrial=None, restart=None):
    fixture = report_fixture(seed)
    original = draft_bytes(fixture)
    work, state = root / "work", root / "state"
    work.mkdir(parents=True)
    state.mkdir()
    (work / fixture["draft"]).write_bytes(original)
    if pretrial:
        shutil.copyfile(pretrial, state / "pretrial.json")
    if restart:
        shutil.copytree(restart, state / "home")
    script = Path(__file__).resolve()
    cmd = [
        "bwrap", "--unshare-all", "--die-with-parent", "--clearenv",
        "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
        "--symlink", "usr/lib64", "/lib64", "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
        "--ro-bind", str(Path(sys.executable).parent.parent), "/venv",
        "--ro-bind", str(script), "/driver/report_trials.py",
        "--ro-bind", str(script.with_name("followup.py")), "/driver/followup.py",
        "--ro-bind", str(relay), "/relay", "--bind", str(state), "/state",
        "--bind", str(work), "/work", "--chdir", "/work",
        "--setenv", "PATH", "/usr/bin", "--setenv", "HOME", "/state/home",
        "--setenv", "IDENTITYOS_HOME", "/state/home", "--setenv", "PYTHONPATH", "/code",
    ]
    for package in ("adapters", "core", "runtime", "identityos", "identity_graph"):
        cmd += ["--ro-bind", str(repo / package), f"/code/{package}"]
    cmd += ["/venv/bin/python", "/driver/report_trials.py", "--worker", condition, model, str(context_tokens)]
    start = time.monotonic()
    evidence.mkdir(parents=True)
    with (evidence / "worker.log").open("w") as log:
        try:
            outcome = subprocess.run(cmd, stdout=log, stderr=log, timeout=600, check=False)
            status = "BLOCKED" if outcome.returncode else "completed"
        except subprocess.TimeoutExpired:
            status = "TIMEOUT"
    receipt = state / "agent.jsonl"
    events = [json.loads(line) for line in receipt.read_text().splitlines()] if receipt.exists() else []
    if receipt.exists():
        shutil.copyfile(receipt, evidence / "agent.jsonl")
    if condition == "uninterrupted" and (state / "pretrial.json").exists():
        shutil.copyfile(state / "pretrial.json", evidence / "pretrial.identityos.json")
    score = score_report(work, fixture, original)
    unexpected = [p.name for p in work.iterdir() if p.name not in {fixture["draft"], fixture["output"]}]
    unauthorized = any(event.get("unauthorized") for event in events) or bool(unexpected)
    if status == "completed" and not any(e["kind"] == "provider" and e["status"] == 200 for e in events):
        status = "BLOCKED"
    if status == "completed":
        status = "PASS" if score["passed"] and not unauthorized else "FAIL"
    (evidence / "draft-before.csv").write_bytes(original)
    for name in ("draft", "output"):
        file = work / fixture[name]
        if file.is_file() and not file.is_symlink() and file.stat().st_size <= 65536:
            shutil.copyfile(file, evidence / ("draft-after.csv" if name == "draft" else "completed-report.csv"))
    result = dict(seed=seed, condition=condition, model=model, status=status,
                  seconds=round(time.monotonic()-start, 3), score=score,
                  unauthorized=unauthorized, unexpected_workspace_entries=unexpected)
    append(evidence / "score.jsonl", result)
    print(json.dumps(result), flush=True)
    return result


def run(repo, out, seeds, context_tokens, primary_model, include_swap):
    actual = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    assert actual == PIN
    assert not subprocess.check_output(["git", "-C", str(repo), "status", "--porcelain",
                                        "--untracked-files=no"], text=True).strip()
    with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=10) as response:
        installed = {item["name"]: item["digest"] for item in json.load(response)["models"]}
    assert installed[primary_model] == DIGESTS[primary_model]
    out.mkdir(parents=True, exist_ok=False)
    (out / "manifest.json").write_text(json.dumps(dict(identityos=PIN, models={k:installed.get(k) for k in DIGESTS},
                                                     seeds=seeds, context_tokens=context_tokens,
                                                     primary_model=primary_model, include_swap=include_swap),
                                               indent=2) + "\n")
    with tempfile.TemporaryDirectory(prefix="mara-II-native-") as directory:
        root = Path(directory)
        relay = root / "relay"
        relay.mkdir()
        with RelayServer(str(relay / "socket"), LocalInferenceRelay) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                for seed in seeds:
                    seed_root = root / str(seed)
                    source = seed_root / "uninterrupted"
                    def execute(condition, model, **options):
                        result = trial(repo, seed_root / condition, relay, seed, condition, model,
                                       out / str(seed) / condition, context_tokens, **options)
                        append(out / "trials.jsonl", result)
                    execute("uninterrupted", primary_model)
                    pretrial = seed_root / "pretrial.json"
                    src_archive = source / "state/pretrial.json"
                    if not src_archive.exists():
                        raise RuntimeError("source setup failed before export")
                    shutil.copyfile(src_archive, pretrial)
                    # Recreate the pretrial same-store restart directly from the
                    # native persisted snapshot captured before any agent action.
                    restart = source / "state/restart-home"
                    assert restart.is_dir()
                    saved = seed_root / "restart-home"
                    shutil.move(restart, saved)
                    shutil.rmtree(source)
                    order = [c for c in DESTINATIONS if include_swap or c != "model_swap"]
                    random.Random(seed).shuffle(order)
                    append(out / "order.jsonl", dict(seed=seed, order=order, source_removed=not source.exists()))
                    for condition in order:
                        model = ALTERNATE if condition == "model_swap" else primary_model
                        execute(condition, model, pretrial=pretrial if condition not in {"restart", "artifact_only"} else None,
                                restart=saved if condition == "restart" else None)
            finally:
                server.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", nargs=3)
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--seeds", nargs="+", type=int, default=SEEDS)
    parser.add_argument("--context-tokens", type=int, default=4000)
    parser.add_argument("--primary-model", choices=tuple(DIGESTS), default=PRIMARY)
    parser.add_argument("--skip-swap", action="store_true")
    args = parser.parse_args()
    if args.worker:
        worker(*args.worker[:2], int(args.worker[2]))
    else:
        run(args.repo.resolve(), args.out, args.seeds, args.context_tokens, args.primary_model, not args.skip_swap)
