import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import create_task


class _TargetHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"<html><head><title>Agent Target</title></head><body>ok</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


@pytest.fixture
def target_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _TargetHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _started_task(client, targets):
    task = create_task(client)
    assert client.post(
        f"/api/tasks/{task['id']}/control", json={"action": "start"},
    ).status_code == 200
    response = client.post(f"/api/tasks/{task['id']}/targets/import", json={"targets": targets})
    assert response.status_code == 200, response.text
    return task


def test_planner_worker_dns_roundtrip(client):
    task = _started_task(client, ["localhost"])

    planned = client.post(f"/api/tasks/{task['id']}/agents/plan", json={})
    assert planned.status_code == 200, planned.text
    plan = planned.json()
    assert len(plan["created_intent_ids"]) == 1
    assert plan["completed"] is False

    graph = client.get(f"/api/tasks/{task['id']}/exploration/graph").json()
    intent = [node for node in graph["nodes"] if node["kind"] == "intent"][0]
    assert intent["payload"]["tool_key"] == "dns_lookup"
    assert intent["payload"]["arguments"] == {"host": "localhost"}
    assert any(node["kind"] == "goal" for node in graph["nodes"])

    worked = client.post(
        f"/api/tasks/{task['id']}/agents/worker", json={"owner": "worker-1"},
    )
    assert worked.status_code == 200, worked.text
    result = worked.json()
    assert result["state"] == "done"
    assert result["tool_key"] == "dns_lookup"
    assert result["usage_id"] > 0
    assert result["fact_node_id"] > 0

    graph = client.get(f"/api/tasks/{task['id']}/exploration/graph").json()
    intent = [node for node in graph["nodes"] if node["kind"] == "intent"][0]
    assert intent["state"] == "done"
    assert any(node["id"] == result["fact_node_id"] and node["kind"] == "fact" for node in graph["nodes"])
    assert any(edge["rel"] == "yields" and edge["src_id"] == intent["id"] for edge in graph["edges"])
    assets = client.get(f"/api/tasks/{task['id']}/assets").json()
    assert any(asset["type"] == "root_domain" for asset in assets)
    assert any(asset["type"] == "ip" for asset in assets)

    replanned = client.post(f"/api/tasks/{task['id']}/agents/plan", json={})
    assert replanned.status_code == 200
    assert replanned.json()["created_intent_ids"] == []
    assert replanned.json()["completed"] is False

    status = client.get(f"/api/tasks/{task['id']}/agents/status").json()
    assert status["open_intents"] == 0
    assert status["done_intents"] == 1
    assert status["origin_fact_id"] > 0


def test_worker_blocks_out_of_scope_intent(client):
    task = create_task(client)
    assert client.post(f"/api/tasks/{task['id']}/control", json={"action": "start"}).status_code == 200
    intent = client.post(
        f"/api/tasks/{task['id']}/exploration/intents",
        json={
            "summary": "越界测试",
            "tool_key": "dns_lookup",
            "arguments": {"host": "192.0.2.10"},
        },
    ).json()

    worked = client.post(
        f"/api/tasks/{task['id']}/agents/worker", json={"owner": "worker-1"},
    )
    assert worked.status_code == 200, worked.text
    assert worked.json()["state"] == "blocked"
    assert "scope" in worked.json()["error"]
    updated = client.get(
        f"/api/tasks/{task['id']}/exploration/intents/{intent['id']}",
    ).json()
    assert updated["state"] == "blocked"
    usage = client.get(f"/api/tasks/{task['id']}/tool-usage").json()
    assert usage[0]["status"] == "rejected"


def test_engine_round_with_http_asset(client, target_url):
    task = _started_task(client, [target_url])
    url_asset = client.post(
        "/api/assets", json={"type": "url", "identifier": target_url},
    )
    assert url_asset.status_code == 200, url_asset.text
    assert client.put(
        f"/api/tasks/{task['id']}/assets/{url_asset.json()['id']}",
        json={"source_summary": "agent test target"},
    ).status_code == 200

    response = client.post(
        f"/api/tasks/{task['id']}/agents/round", json={"max_workers": 2},
    )
    assert response.status_code == 200, response.text
    round_data = response.json()
    assert len(round_data["plan"]["created_intent_ids"]) >= 1
    states = [item["state"] for item in round_data["workers"]]
    assert "done" in states
    graph = client.get(f"/api/tasks/{task['id']}/exploration/graph").json()
    assert any(
        node["kind"] == "fact" and node["payload"].get("fact_type") == "http_probe"
        for node in graph["nodes"]
    )
    assert any(asset["type"] == "url" for asset in client.get(
        f"/api/tasks/{task['id']}/assets",
    ).json())


def test_agent_requires_running_task(client):
    task = create_task(client)
    response = client.post(f"/api/tasks/{task['id']}/agents/plan", json={})
    assert response.status_code == 409
