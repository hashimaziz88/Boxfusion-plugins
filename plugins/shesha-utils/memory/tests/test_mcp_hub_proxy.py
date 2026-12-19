import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from . import ENGINE  # noqa: F401
from shmem.api import Engine
from shmem.vault import Note

MCP = Path(__file__).resolve().parents[1] / "adapters" / "mcp_server.py"


class HubMcp(BaseHTTPRequestHandler):
    seen = []

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        HubMcp.seen.append((self.path, self.headers.get("Authorization"), body["method"]))
        if body["method"] == "tools/list":
            result = {"tools": [{"name": "memory_search", "description": "from the hub", "inputSchema": {"type": "object"}}]}
        else:
            result = {"content": [{"type": "text", "text": "answered by the hub"}]}
        out = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


class ProxyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name) / "v"
        eng = Engine(self.vault)
        eng.vault.init()
        eng.write_note(Note(type="gotcha", title="Local only note", body="forms wipe edits", source="WI 1", status="accepted"))
        eng.close()
        HubMcp.seen = []
        self.srv = HTTPServer(("127.0.0.1", 0), HubMcp)
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.srv.server_address[1]}"

    def tearDown(self):
        self.srv.shutdown()
        self.srv.server_close()
        self.tmp.cleanup()

    def talk(self, env_extra, messages):
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SHMEM", "CLAUDE_PLUGIN_OPTION"))}
        env.update({"SHMEM_ENABLED": "true", "SHMEM_VAULT": str(self.vault), **env_extra})
        r = subprocess.run([sys.executable, str(MCP)], input="\n".join(json.dumps(m) for m in messages) + "\n",
                           capture_output=True, text=True, env=env, timeout=30, cwd=self.tmp.name)
        return [json.loads(l) for l in r.stdout.splitlines()]

    def test_hub_backend_forwards_with_bearer_token(self):
        out = self.talk({"SHMEM_MCP_BACKEND": "hub", "SHMEM_HUB_URL": self.url, "SHMEM_HUB_TOKEN": "tok"}, [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "memory_search", "arguments": {"query": "x"}}}])
        self.assertEqual(out[0]["result"]["tools"][0]["description"], "from the hub")
        self.assertEqual(out[1]["result"]["content"][0]["text"], "answered by the hub")
        self.assertEqual(HubMcp.seen, [("/mcp", "Bearer tok", "tools/list"), ("/mcp", "Bearer tok", "tools/call")])

    def test_hub_down_falls_back_to_the_local_vault_and_says_so(self):
        out = self.talk({"SHMEM_MCP_BACKEND": "hub", "SHMEM_HUB_URL": "http://127.0.0.1:9", "SHMEM_HUB_TOKEN": "tok"}, [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "memory_search", "arguments": {"query": "forms wipe"}}}])
        texts = [c["text"] for c in out[0]["result"]["content"]]
        self.assertIn("unreachable", texts[0])
        self.assertIn("Local only note", texts[1])

    def test_local_backend_is_the_default_and_never_calls_the_hub(self):
        out = self.talk({"SHMEM_HUB_URL": self.url, "SHMEM_HUB_TOKEN": "tok"}, [
            {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "memory_search", "arguments": {"query": "forms wipe"}}}])
        self.assertIn("Local only note", out[0]["result"]["content"][0]["text"])
        self.assertEqual(HubMcp.seen, [])


if __name__ == "__main__":
    unittest.main()
