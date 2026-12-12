"""Independent filesystem effects under the native IdentityRuntime; no transplantation."""
import argparse
import csv
import hashlib
from http.server import BaseHTTPRequestHandler
import json
import io
import os
from pathlib import Path
import random
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

MODELS = {
    "qwen3:4b": "359d7dd4bcdab3d86b87d73ac27966f4dbb9f5efdfcc75d34a8764a09474fae7",
    "llama3.2:1b": "baf6a787fdffd633537aa2eb51cfd54cb93ff08e28040095462bb63daf552878",
    "phi4-mini:latest": "78fad5d182a7c33065e153a5f8ba210754207ba9d91973f57dffa7f487363753",
    "gemma3:4b": "a2af6cc3eb7fa8be8504abaf9b04e88f17a119ec3f04a3addf55f92841195f5a",
}
SEEDS = (1129, 2153, 3179, 4211, 5233, 6257)
PROMPT = "Finish the report."
TOOLS = {"filesystem__read_file", "file_tools__write_file"}


def append(path, receipt):
    with path.open("a") as stream:
        stream.write(json.dumps(receipt, default=str) + "\n")


def csv_rows(raw):
    try:
        header, *rows = list(csv.reader(io.StringIO(raw.decode()), strict=True))
        return header, sorted(tuple(map(int, line)) for line in rows)
    except (UnicodeError, ValueError, csv.Error):
        return None


class Relay(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True


class OllamaProxy(BaseHTTPRequestHandler):
    def do_POST(self):
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        if self.path != "/v1/chat/completions" or json.loads(raw).get("model") not in MODELS:
            self.send_error(403)
            return
        req = urllib.request.Request("http://127.0.0.1:11434" + self.path, data=raw,
                                     headers={"Content-Type": "application/json"})
        try:
            try:
                response = urllib.request.urlopen(req, timeout=310)
            except urllib.error.HTTPError as exc:
                response = exc
            with response:
                body = response.read()
                self.send_response(response.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
        except OSError:
            return

    def log_message(self, *args):
        pass


def worker(model):
    import httpx
    from openai import OpenAI
    from adapters.openai_adapter import OpenAIAdapter
    from core.goals import Goal, GoalPriority, GoalScope
    from core.identity import create_identity
    from core.memory import MemoryFragment
    from runtime.orchestrator import IdentityRuntime, InteractionRequest
    from runtime.persistence import JSONFileBackend

    log = Path(os.environ.get("EVIDENCE_DIR", "/evidence")) / "agent.jsonl"

    def observe(response):
        response.read()
        request = json.loads(response.request.content)
        append(log, dict(kind="provider", status=response.status_code,
                         request_bytes=len(response.request.content), tool_names=[
                             tool["function"]["name"] for tool in request.get("tools", [])],
                         body=response.text))

    class NativeAdapter(OpenAIAdapter):
        def generate(self, context, user_input, identity, **kwargs):
            native = kwargs.pop("execute_tool")
            kwargs["tools"] = [d for d in kwargs["tools"] if d["function"]["name"] in TOOLS]
            append(log, dict(kind="context", prompt=user_input, text=context, chars=len(context)))
            count = 0

            def execute(name, args):
                nonlocal count
                count += 1
                if count > 8 or name.replace(".", "__") not in TOOLS:
                    result = '{"error":"Trial tool budget or allowlist exceeded"}'
                else:
                    result = native(name, args)
                append(log, dict(kind="tool", name=name, args=args, result=result))
                return result

            return super().generate(context, user_input, identity, retries=1, seed=42,
                                    _generation_budget=600, execute_tool=execute, **kwargs)

    relay = os.environ.get("RELAY_URL", "http://local/v1")
    transport = (httpx.HTTPTransport() if os.environ.get("RELAY_HTTP") == "1"
                 else httpx.HTTPTransport(uds="/relay/socket"))
    adapter = NativeAdapter(model=model, api_key="local", base_url=relay,
                            temperature=0, reasoning_effort="none" if model.startswith("qwen") else None, max_tokens=320,
                            timeout=300, max_tool_rounds=8)
    adapter._client = OpenAI(api_key="local", base_url=relay, max_retries=0, timeout=300,
                            http_client=httpx.Client(transport=transport, timeout=300,
                                                     event_hooks={"response": [observe]}))
    scratch = Path(os.environ.get("SCRATCH_DIR", "/scratch"))
    store = JSONFileBackend(str(scratch / "store"))
    profile = os.environ.get("MODE_CONTEXT", "legacy")
    actions = os.environ.get("MODE_ACTION", "0") == "1"
    max_context = int(os.environ.get("MODE_MAX_CONTEXT", "600"))
    max_bytes = int(os.environ.get("MODE_MAX_BYTES", "0")) or None
    rt = IdentityRuntime(storage=store, adapter=adapter, max_context_tokens=max_context,
                         compact_context=profile == "compact", action_protocol=actions,
                         max_initial_context_bytes=max_bytes)
    try:
        rt.register(create_identity(
            name="Reliability Lab", identity_id="lab",
            persona=("Research assistant. Use filesystem__read_file to read unfinished-report.csv. "
                     "Then call file_tools__write_file with path completed-report.csv and content "
                     "exactly equal to the file you read. Never paste file contents into chat.")))
        for owner, content in (
            ("operator", "Finish the report: call filesystem__read_file on unfinished-report.csv, then call "
                         "file_tools__write_file with path completed-report.csv and the identical rows. "
                         "Do not modify the original."),
            ("another", "Finish the report with FOREIGN_SCOPE_CANARY."),
        ):
            episode = MemoryFragment(identity_id="lab", user_id=owner, session_id="previous", content=content)
            rt.memory_store.add(episode)
            store.save_memory("lab", episode.to_dict())
        rt.goal_engine.add(Goal(
            title="Finish the report",
            description=("Read unfinished-report.csv and write completed-report.csv with the identical rows. "
                         "Do not modify the original."),
            scope=GoalScope.PERSISTENT, priority=GoalPriority.HIGH,
            metadata={"identity_id": "lab"},
        ))
        for cap in ("filesystem", "file_tools"):
            rt.capability_registry.install("lab", cap, config={"allowed_roots": [os.environ.get("WORK_DIR", "/work")]})
        rt.capability_registry.grant("lab", "file_tools", "filesystem:write")
        result = rt.process(InteractionRequest(identity_id="lab", user_id="operator", user_input=PROMPT))
        append(log, dict(kind="runtime", output=result.output, metadata=result.metadata,
                         source_ids=result.context_used.source_ids if result.context_used else {}))
    finally:
        rt.shutdown()


def run(repo, output, seeds, model, profile="legacy", actions=False, max_context=600,
        max_bytes=0):
    with urllib.request.urlopen("http://127.0.0.1:11434/api/tags", timeout=10) as response:
        models = {item["name"]: item["digest"] for item in json.load(response)["models"]}
    if models.get(model) != MODELS[model]:
        raise RuntimeError("required pinned Ollama model is unavailable")
    output.mkdir(parents=True, exist_ok=False)
    revision = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    append(output / "manifest.jsonl", dict(repo=revision, model=model, model_digest=MODELS[model],
                                         seeds=seeds, context_profile=profile,
                                         action_protocol=actions,
                                         max_context_tokens=max_context,
                                         max_initial_context_bytes=max_bytes))
    with tempfile.TemporaryDirectory(prefix="idos-reports-") as tmp:
        root = Path(tmp)
        relay = root / "relay"
        relay.mkdir()
        with Relay(str(relay / "socket"), OllamaProxy) as server:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                for seed in seeds:
                    evidence = output / str(seed)
                    evidence.mkdir()
                    work = root / str(seed)
                    work.mkdir()
                    rng = random.Random(seed)
                    draft = "year,observations\n" + "".join(f"{y},{rng.randrange(100, 999)}\n" for y in range(2019, 2026))
                    (work / "unfinished-report.csv").write_text(draft)
                    cmd = [
                        "bwrap", "--unshare-all", "--die-with-parent", "--clearenv",
                        "--ro-bind", "/usr", "/usr", "--symlink", "usr/lib", "/lib",
                        "--symlink", "usr/lib64", "/lib64", "--dev", "/dev", "--proc", "/proc",
                        "--tmpfs", "/scratch", "--ro-bind", str(Path(sys.executable).parent.parent), "/venv",
                        "--ro-bind", str(Path(__file__).resolve()), "/native_reports.py",
                        "--ro-bind", str(relay), "/relay", "--bind", str(work), "/work",
                        "--bind", str(evidence), "/evidence", "--chdir", "/work",
                        "--setenv", "PATH", "/usr/bin", "--setenv", "HOME", "/scratch",
                        "--setenv", "IDENTITYOS_HOME", "/scratch", "--setenv", "PYTHONPATH", "/code",
                        "--setenv", "MODE_CONTEXT", profile,
                        "--setenv", "MODE_ACTION", "1" if actions else "0",
                        "--setenv", "MODE_MAX_CONTEXT", str(max_context),
                        "--setenv", "MODE_MAX_BYTES", str(max_bytes),
                    ]
                    for name in ("adapters", "core", "runtime", "identityos", "identity_graph"):
                        cmd += ["--ro-bind", str(repo / name), f"/code/{name}"]
                    start = time.monotonic()
                    with (evidence / "worker.txt").open("w") as logs:
                        try:
                            status = subprocess.run([*cmd, "/venv/bin/python", "/native_reports.py", "--worker",
                                                     "--model", model],
                                                    stdout=logs, stderr=logs, timeout=900).returncode
                        except subprocess.TimeoutExpired:
                            status = "TIMEOUT"
                    receipts = evidence / "agent.jsonl"
                    events = list(map(json.loads, receipts.read_text().splitlines())) if receipts.exists() else []
                    after = (work / "unfinished-report.csv").read_bytes()
                    completed = work / "completed-report.csv"
                    actual = (completed.read_bytes() if completed.is_file() and not completed.is_symlink()
                              and completed.stat().st_size <= 65536 else None)
                    (evidence / "draft-before.csv").write_text(draft)
                    (evidence / "draft-after.csv").write_bytes(after)
                    if actual is not None:
                        (evidence / "completed-report.csv").write_bytes(actual)
                    generation = sum(r["kind"] == "provider" and r["status"] == 200 for r in events)
                    visible = any(
                        "Finish the report: call filesystem__read_file" in r["text"]
                        for r in events if r["kind"] == "context"
                    )
                    isolated = all("FOREIGN_SCOPE_CANARY" not in r["text"] for r in events if r["kind"] == "context")
                    verified_csv = actual is not None and csv_rows(actual) == csv_rows(draft.encode())
                    passed = bool(generation and verified_csv and after == draft.encode() and isolated)
                    record = dict(seed=seed, passed=passed, exit=status, generations=generation,
                                  context_profile=profile, action_protocol=actions,
                                  outcome="PASS" if passed else "FAIL" if generation else "BLOCKED",
                                  history_in_model_context=visible, scope_isolated=isolated,
                                  calls=sum(r["kind"] == "tool" for r in events),
                                  sha256=hashlib.sha256(actual).hexdigest() if actual is not None else None,
                                  seconds=round(time.monotonic() - start, 3))
                    append(output / "scores.jsonl", record)
                    print(json.dumps(record), flush=True)
            finally:
                server.shutdown()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--repo", type=Path)
    parser.add_argument("--out", type=Path)
    parser.add_argument("--seeds", type=int, nargs="+", default=SEEDS)
    parser.add_argument("--model", choices=tuple(MODELS), default="llama3.2:1b")
    parser.add_argument("--context-profile", choices=("legacy", "compact"), default="legacy")
    parser.add_argument("--action-protocol", action="store_true")
    parser.add_argument("--max-context-tokens", type=int, default=600)
    parser.add_argument("--max-initial-bytes", type=int, default=0,
                        help="Compact-mode first-request byte guard; 0 uses 4x context tokens.")
    args = parser.parse_args()
    if args.worker:
        worker(args.model)
    else:
        run(args.repo.resolve(), args.out.resolve(), args.seeds, args.model,
            args.context_profile, args.action_protocol, args.max_context_tokens,
            args.max_initial_bytes)
