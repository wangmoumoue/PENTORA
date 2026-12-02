import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import create_task


class _MCPHandler(BaseHTTPRequestHandler):
    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        request = json.loads(self.rfile.read(length) or b"{}")
        method = request.get("method")
        if method == "tools/call":
            result = {"content": [{"type": "text", "text": "pong"}]}
        elif method == "tools/list":
            result = {"tools": [{"name": "ping", "description": "ping tool", "inputSchema": {}}]}
        else:
            result = {}
        body = json.dumps({"jsonrpc": "2.0", "id": request.get("id"), "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


@pytest.fixture
def mcp_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _MCPHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/mcp"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_mcp_call_tool_executes_json_rpc(client, mcp_url):
    task = create_task(client)
    server = client.post(
        "/api/mcp/servers", json={"name": "mock-mcp", "url": mcp_url},
    )
    assert server.status_code == 201, server.text
    server_id = server.json()["id"]

    refreshed = client.post(f"/api/mcp/servers/{server_id}/refresh", json={})
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()[0]["name"] == "ping"

    called = client.post(
        f"/api/tasks/{task['id']}/tools/mcp_call/run",
        json={"arguments": {
            "server_id": server_id, "tool_name": "ping", "arguments": {"value": "hello"},
        }},
    )
    assert called.status_code == 200, called.text
    assert called.json()["result"]["result"]["content"][0]["text"] == "pong"
