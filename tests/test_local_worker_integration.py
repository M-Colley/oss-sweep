"""Real CLI and loopback transport with a simulated model, without inference."""

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest

from oss_sweep.config import update_config


class LocalWorkerIntegrationTests(unittest.TestCase):
    def test_queue_budget_and_local_model_transport(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config, state = root / "worker.toml", root / "state"
            prefix = [sys.executable, "-m", "oss_sweep", "--json", "--config", str(config), "--state-dir", str(state)]
            def command(*args):
                result = subprocess.run(prefix + list(args), capture_output=True, text=True, timeout=20)
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                return json.loads(result.stdout)
            demo = command("demo")
            proposal = Path(demo["result"]).read_text(encoding="utf-8")
            requests = []
            class ModelFixture(BaseHTTPRequestHandler):
                def log_message(self, *args):
                    pass
                def reply(self, data):
                    body = json.dumps(data).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                def do_GET(self):
                    requests.append(("GET", self.path))
                    self.reply({"models": [{"name": "fixture-model:latest"}]})
                def do_POST(self):
                    body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                    requests.append(("POST", self.path, body))
                    self.reply({"done": True, "message": {"role": "assistant", "content": proposal},
                                "prompt_eval_count": 30, "eval_count": 10})
            server = ThreadingHTTPServer(("127.0.0.1", 0), ModelFixture)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                command("init", "--provider", "ollama", "--model", "fixture-model", "--weekly-usd", "0")
                update_config(config, {"provider": {"base_url": f"http://127.0.0.1:{server.server_port}"}})
                enqueued = command("enqueue", demo["task"])
                preview = command("worker", "--dry-run")
                self.assertEqual(preview["calls_made"], 0)
                self.assertEqual(requests, [])
                outcome = command("worker")
                self.assertEqual(outcome["counts"]["completed"], 1)
                self.assertEqual(outcome["results"][0]["id"], enqueued["tasks"][0]["id"])
                report = json.loads(Path(outcome["results"][0]["report"]).read_text())
                self.assertEqual(report["diff_check"]["status"], "matches_snapshot")
                self.assertEqual(report["tests"], "not_run")
                self.assertFalse(report["commands_executed"])
                self.assertEqual(command("budget")["used"], {"tokens": 40, "microusd": 0, "jobs": 1})
                self.assertEqual([(item[0], item[1]) for item in requests], [("GET", "/api/tags"), ("POST", "/api/chat")])
                self.assertEqual(command("worker")["processed"], 0)
                self.assertEqual(len(requests), 2)
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)


if __name__ == "__main__":
    unittest.main()
