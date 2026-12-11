from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Thread
import time
from types import SimpleNamespace

from adapters.chain import ChainAdapter
from adapters.openai_adapter import OpenAIAdapter
from core.identity import create_identity
from runtime.orchestrator import IdentityRuntime, InteractionRequest


def test_runtime_falls_through_http_rate_limit_to_working_provider():
    root = Path(__file__).resolve().parents[1]
    subprocess.run([sys.executable, __file__], env={**os.environ, "PYTHONPATH": str(root)},
                   cwd=root, check=True, timeout=45)


def run_probe():
    from adapters import openai_adapter

    delays = []
    openai_adapter._time = SimpleNamespace(monotonic=time.monotonic, sleep=delays.append)
    calls = []

    class Provider(BaseHTTPRequestHandler):
        def do_POST(self):
            model = json.loads(self.rfile.read(int(self.headers["Content-Length"])))["model"]
            calls.append(model)
            if model == "exhausted":
                status = 429
                payload = {"error": {"message": "rate limit reached"}}
            else:
                status = 200
                payload = {"choices": [{"message": {"content": "local failover succeeded"}}]}
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(payload).encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Provider) as server:
        Thread(target=server.serve_forever, daemon=True).start()
        try:
            endpoint = f"http://127.0.0.1:{server.server_port}/v1"
            chain = ChainAdapter([OpenAIAdapter(model=m, base_url=endpoint, api_key="local", timeout=2)
                                  for m in ("exhausted", "working")])
            runtime = IdentityRuntime(adapter=chain)
            runtime.register(create_identity(name="Provider test", identity_id="provider-test"))
            try:
                response = runtime.process(InteractionRequest(identity_id="provider-test", user_input="Hello."))
                assert "local failover succeeded" in response.output
                assert response.metadata["generation_provenance"]["model"] == "working"
                assert calls == ["exhausted", "exhausted", "working"]
                assert delays == [1.0]
            finally:
                runtime.shutdown()
        finally:
            server.shutdown()


if __name__ == "__main__":
    run_probe()
