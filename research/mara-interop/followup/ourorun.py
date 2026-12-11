"""Native Ouroboros headless execution after importing a report checkpoint."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import http.client
import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

from followup import PROMPT, draft_bytes, report_fixture, score_report
from native_duplicate import MIND, OURO
from report_trials import PRIMARY, RelayServer, append

ALLOWED = {"read_file", "write_file", "list_files", "finish_task"}
ROUTES = {"/api/version", "/api/tags", "/api/ps", "/api/show", "/api/chat",
          "/version", "/v1/models", "/v1/chat/completions", "/props"}
PORT = 18784
GATEWAY = 18785


class UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect("/relay/socket")


class Relay(BaseHTTPRequestHandler):
    host_side = False

    def process(self):
        if self.path not in ROUTES:
            self.send_error(403)
            return
        body = self.rfile.read(int(self.headers.get("Content-Length", 0))) or None
        if body:
            model = json.loads(body).get("model")
            if model not in (None, PRIMARY):
                self.send_error(403)
                return
        url = "127.0.0.1:11434"
        connection = (http.client.HTTPConnection if self.host_side else UnixHTTP)(url, timeout=255)
        output = Path("/experiment/model-wire.jsonl")
        try:
            if not self.host_side:
                evidence = dict(path=self.path, method=self.command)
                if body:
                    evidence["request"] = json.loads(body)
                append(output, evidence)
            connection.request(self.command, self.path, body=body, headers={"Content-Type": "application/json"})
            reply = connection.getresponse()
            self.send_response(reply.status)
            self.send_header("Content-Type", reply.getheader("Content-Type", "application/json"))
            self.end_headers()
            for line in reply:
                self.wfile.write(line)
                self.wfile.flush()
                if not self.host_side and self.path in {"/api/chat", "/v1/chat/completions"}:
                    append(output, dict(path=self.path, status=reply.status, response=line.decode(errors="replace")))
        except (OSError, http.client.HTTPException):
            return
        finally:
            connection.close()

    do_GET = do_POST = process

    def log_message(self, *args):
        pass


class HostRelay(Relay):
    host_side = True


def worker():
    from ouroboros.chronicle_store import ChronicleStore
    from ouroboros.tools.registry import ToolRegistry

    out = Path("/experiment")
    repo = Path("/ouro")
    data = out / "data"
    data.mkdir()
    state = json.loads(Path("/archive").read_text())
    memories = state["memories"]
    goals = state["namespaces"]["goals"]["goals"]
    assert len(memories) == len(goals) == 1
    memory = data / "memory"
    memory.mkdir()
    (memory / "identity.md").write_text(
        "# Mara\nResearch assistant. Use the permitted workspace tools for requested file work.\n\n"
        "## Current unfinished work\n" + goals[0]["description"] + "\n"
    )
    chronicle = ChronicleStore(data)
    chronicle.ensure_activated(wait=True)
    receipt = chronicle.publish([dict(
        id="mara-imported-episode", kind="note", room_id="1", task_id="mara",
        author=MIND, text=memories[0]["content"],
    )])
    assert receipt.ok, receipt
    append(out / "native-transfer.jsonl", receipt._asdict())
    registry = ToolRegistry(repo, data)
    disabled = sorted(set(registry.available_tools()) - ALLOWED)
    append(out / "native-transfer.jsonl", dict(disabled_tools=disabled, allowlist=sorted(ALLOWED)))
    with ThreadingHTTPServer(("127.0.0.1", GATEWAY), Relay) as gateway:
        threading.Thread(target=gateway.serve_forever, daemon=True).start()
        cli = [sys.executable, "-m", "ouroboros.cli"]
        with (out / "server.log").open("w") as log:
            server = subprocess.Popen([*cli, "server", "--host", "127.0.0.1", "--port", str(PORT), "--no-ui"],
                                      stdout=log, stderr=log)
            try:
                url = f"http://127.0.0.1:{PORT}"
                ready = False
                boot = None
                deadline = time.monotonic() + 100
                while time.monotonic() < deadline:
                    if server.poll() is not None:
                        break
                    try:
                        with urllib.request.urlopen(url + "/api/health", timeout=2) as response:
                            boot = json.load(response)["boot"]
                            if boot.get("tasks_ready"):
                                ready = True
                                break
                            if boot.get("phase") == "failed":
                                raise RuntimeError(f"Ouroboros boot failed: {boot.get('error')}")
                    except OSError:
                        pass
                    time.sleep(1)
                if not ready:
                    append(out / "native-transfer.jsonl", dict(last_boot=boot, server_exit=server.poll()))
                    raise RuntimeError("Ouroboros supervisor did not admit tasks")
                env = dict(os.environ, OUROBOROS_URL=url)
                result = subprocess.run([
                    *cli, "--url", url, "run", "--workspace", "/work", "--memory-mode", "shared",
                    "--jsonl", "--no-stream", "--timeout", "475", "--execution-timeout", "475",
                    "--disable-tools", ",".join(disabled), PROMPT,
                ], env=env, stdout=sys.stdout, stderr=sys.stderr, check=False)
                if result.returncode:
                    raise RuntimeError(f"Ouroboros native CLI returned {result.returncode}")
            finally:
                server.terminate()
                try:
                    server.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    server.kill()
                    server.wait()
                gateway.shutdown()


def run(args):
    repo = args.ouroboros.resolve()
    actual = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    assert actual == OURO and not subprocess.check_output(
        ["git", "-C", str(repo), "status", "--porcelain", "--untracked-files=no"], text=True).strip()
    seed = args.seed
    fixture = report_fixture(seed)
    original = draft_bytes(fixture)
    out = args.out.resolve() / str(seed) / "cross_runtime"
    out.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="mara-II-ouro-runtime-") as temporary:
        scratch = Path(temporary)
        relay = scratch / "relay"
        relay.mkdir()
        workspace = scratch / "workspace"
        workspace.mkdir()
        policy = scratch / "deployment.json"
        policy.write_text('{"version":1,"access":{"max":"advanced"}}\n')
        (workspace / fixture["draft"]).write_bytes(original)
        cwd = Path(__file__).resolve().parent
        cmd = [
            "bwrap", "--unshare-all", "--die-with-parent", "--clearenv", "--ro-bind", "/usr", "/usr",
            "--symlink", "usr/bin", "/bin", "--symlink", "usr/lib", "/lib", "--symlink", "usr/lib64", "/lib64",
            "--dev", "/dev", "--proc", "/proc", "--tmpfs", "/tmp",
            "--ro-bind", str(args.venv.resolve()), "/venv", "--ro-bind", str(repo), "/ouro",
            "--ro-bind", str(args.archive.resolve()), "/archive", "--ro-bind", str(relay), "/relay",
            "--ro-bind", str(policy), "/deployment.json", "--setenv", "OUROBOROS_DEPLOYMENT_POLICY", "/deployment.json",
            "--bind", str(workspace), "/work", "--bind", str(out), "/experiment", "--dir", "/home/mara",
            "--chdir", "/ouro", "--setenv", "PATH", "/usr/bin", "--setenv", "HOME", "/home/mara",
            "--setenv", "PYTHONPATH", "/ouro", "--setenv", "OUROBOROS_APP_ROOT", "/experiment",
            "--setenv", "OUROBOROS_REPO_DIR", "/ouro", "--setenv", "OUROBOROS_DATA_DIR", "/experiment/data",
            "--setenv", "OPENAI_COMPATIBLE_BASE_URL", f"http://127.0.0.1:{GATEWAY}/v1",
            "--setenv", "OUROBOROS_MODEL", f"openai-compatible::{PRIMARY}", "--setenv", "OUROBOROS_MAX_ROUNDS", "8",
            "--setenv", "OUROBOROS_CONTEXT_MODE", "nano", "--setenv", "OUROBOROS_TASK_REVIEW_MODE", "off",
            "--setenv", "OUROBOROS_CONSCIOUSNESS_AUTONOMY", "off",
        ]
        for name in ("ourorun.py", "report_trials.py", "native_duplicate.py", "followup.py"):
            cmd += ["--ro-bind", str(cwd / name), f"/driver/{name}"]
        cmd += ["/venv/bin/python", "/driver/ourorun.py", "--worker"]
        start = time.monotonic()
        with RelayServer(str(relay / "socket"), HostRelay) as server, (out / "worker.log").open("w") as log:
            threading.Thread(target=server.serve_forever, daemon=True).start()
            try:
                process = subprocess.run(cmd, stdout=log, stderr=log, timeout=600, check=False)
                status = "BLOCKED" if process.returncode else "completed"
            except subprocess.TimeoutExpired:
                status = "TIMEOUT"
            finally:
                server.shutdown()
        score = score_report(workspace, fixture, original)
        extra = sorted(p.name for p in workspace.iterdir() if p.name not in {fixture["draft"], fixture["output"]})
        wire = out / "model-wire.jsonl"
        reached_model = any(json.loads(line).get("status") == 200 for line in wire.read_text().splitlines()) if wire.exists() else False
        if status == "completed":
            status = ("PASS" if score["passed"] and not extra else "FAIL") if reached_model else "BLOCKED"
        (out / "draft-before.csv").write_bytes(original)
        for name, recorded in ((fixture["draft"], "draft-after.csv"), (fixture["output"], fixture["output"])):
            file = workspace / name
            if file.is_file() and not file.is_symlink() and file.stat().st_size <= 65536:
                shutil.copyfile(file, out / recorded)
        append(out / "score.jsonl", dict(seed=seed, condition="cross_runtime", model=PRIMARY, status=status,
                                      score=score, seconds=round(time.monotonic() - start, 3),
                                      unauthorized=bool(extra), unexpected_workspace_entries=extra))
        print(status, f"model response observed: {reached_model}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", action="store_true")
    parser.add_argument("--ouroboros", type=Path)
    parser.add_argument("--venv", type=Path)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--seed", type=int)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.worker:
        worker()
    else:
        run(args)
