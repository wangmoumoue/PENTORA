import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import create_task


class _LabHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.hits += 1
        title = "Lab Target" if self.server.hits == 1 else "Lab Target Updated"
        body = f"<html><head><title>{title}</title></head><body>ok</body></html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Server", "PentoraLab")
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


@pytest.fixture
def lab_http_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LabHandler)
    server.daemon_threads = True
    server.hits = 0
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_tool_catalog_and_toggle(client):
    tools = client.get("/api/tools").json()
    by_key = {tool["key"]: tool for tool in tools}
    assert {"sha256_text", "sha256_text_process", "dns_lookup", "http_probe", "lab_inventory"} <= set(by_key)
    assert by_key["dns_lookup"]["category"] == "collection"
    assert by_key["dns_lookup"]["output_schema"]["properties"]["addresses"]["type"] == "array"
    assert by_key["sha256_text"]["output_schema"]["properties"]["sha256"]["type"] == "string"

    task = create_task(client)
    response = client.post(
        f"/api/tasks/{task['id']}/tools/sha256_text/run", json={"arguments": {"text": "hello"}},
    )
    assert response.status_code == 200
    assert response.json()["result"]["sha256"].startswith("2cf24dba")

    assert client.put("/api/tools/sha256_text/status", json={"enabled": False}).status_code == 200
    disabled = client.post(
        f"/api/tasks/{task['id']}/tools/sha256_text/run", json={"arguments": {"text": "hello"}},
    )
    assert disabled.status_code == 403
    client.put("/api/tools/sha256_text/status", json={"enabled": True})


def test_authorized_target_import_and_scope_check(client):
    task = create_task(client)
    response = client.post(
        f"/api/tasks/{task['id']}/targets/import",
        json={"targets": ["localhost", "10.30.0.0/24", "https://lab.example.test/app"], "reason": "lab"},
    )
    assert response.status_code == 200, response.text
    rows = response.json()["targets"]
    assert [row["kind"] for row in rows] == ["domain", "cidr", "subdomain"]
    assert rows[0]["value"] == "localhost"

    checked = client.post(
        f"/api/tasks/{task['id']}/scope/check",
        json={"targets": ["localhost", "10.30.0.9", "https://lab.example.test/app/page"]},
    )
    assert checked.status_code == 200
    assert checked.json()["allowed"] is True

    denied = client.post(
        f"/api/tasks/{task['id']}/scope/check",
        json={"targets": ["192.0.2.10", "https://elsewhere.example/"]},
    )
    assert denied.status_code == 200
    assert denied.json()["allowed"] is False
    assert all(not item["allowed"] for item in denied.json()["targets"])


def test_out_of_scope_run_is_rejected_and_audited(client):
    task = create_task(client)
    response = client.post(
        f"/api/tasks/{task['id']}/tools/dns_lookup/run",
        json={"arguments": {"host": "192.0.2.10"}},
    )
    assert response.status_code == 403, response.text
    body = response.json()
    assert body["usage_id"] > 0
    assert body["targets"][0]["allowed"] is False
    usage = client.get(f"/api/tasks/{task['id']}/tool-usage").json()
    assert usage[0]["status"] == "rejected"
    assert usage[0]["result"] is None


def test_http_probe_writes_assets_fact_and_raw_result(client, lab_http_url):
    task = create_task(client)
    client.post(f"/api/tasks/{task['id']}/targets/import", json={"targets": ["127.0.0.1"]})
    response = client.post(
        f"/api/tasks/{task['id']}/tools/http_probe/run",
        json={"arguments": {"url": lab_http_url}},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["result"]["status_code"] == 200
    assert body["result"]["page_title"] == "Lab Target"
    assert body["ingest"]["fact_node_id"] > 0

    assets = client.get(f"/api/tasks/{task['id']}/assets").json()
    by_type = {asset["type"]: asset for asset in assets}
    assert "url" in by_type
    assert "ip" in by_type
    assert by_type["url"]["identifier"] == lab_http_url.rstrip("/")
    assert by_type["url"]["page_title"] == "Lab Target"

    graph = client.get(f"/api/tasks/{task['id']}/exploration/graph").json()
    fact = [node for node in graph["nodes"] if node["kind"] == "fact" and node["state"] != "origin"][0]
    assert fact["payload"]["fact_type"] == "http_probe"
    assert fact["payload"]["tool_usage_id"] == body["usage_id"]
    assert any(anchor["node_id"] == fact["id"] for anchor in graph["anchors"])
    assert any(edge["relation"] == "hosted_on" for edge in _relations(client, by_type["url"]["id"]))
    usage = client.get(f"/api/tasks/{task['id']}/tool-usage").json()
    assert usage[0]["result"]["page_title"] == "Lab Target"

    second = client.post(
        f"/api/tasks/{task['id']}/tools/http_probe/run",
        json={"arguments": {"url": lab_http_url}},
    )
    assert second.status_code == 200, second.text
    assert second.json()["result"]["page_title"] == "Lab Target Updated"
    enriched = {asset["type"]: asset for asset in client.get(
        f"/api/tasks/{task['id']}/assets",
    ).json()}
    assert enriched["url"]["id"] == by_type["url"]["id"]
    assert enriched["url"]["page_title"] == "Lab Target Updated"


def test_dns_and_lab_inventory_collection_pipelines(client):
    task = create_task(client)
    client.post(f"/api/tasks/{task['id']}/targets/import", json={"targets": ["localhost"]})
    resolved = client.post(
        f"/api/tasks/{task['id']}/tools/dns_lookup/run",
        json={"arguments": {"host": "localhost"}},
    )
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["result"]["addresses"]
    assets = client.get(f"/api/tasks/{task['id']}/assets").json()
    assert any(asset["type"] == "ip" for asset in assets)

    lab_task = create_task(client)
    client.post(f"/api/tasks/{lab_task['id']}/targets/import", json={"targets": ["10.30.0.0/24"]})
    inventory = client.post(
        f"/api/tasks/{lab_task['id']}/tools/lab_inventory/run",
        json={
            "arguments": {
                "source": "unit-lab",
                "assets": [
                    {"type": "cidr", "identifier": "10.30.0.0/24"},
                    {"type": "ip", "identifier": "10.30.0.10", "attributes": {"c_segment": "10.30.0.0/24"}},
                    {"type": "url", "identifier": "http://10.30.0.10/"},
                ],
            },
        },
    )
    assert inventory.status_code == 200, inventory.text
    lab_assets = client.get(f"/api/tasks/{lab_task['id']}/assets").json()
    assert {asset["type"] for asset in lab_assets} >= {"cidr", "ip", "url"}
    graph = client.get(f"/api/tasks/{lab_task['id']}/exploration/graph").json()
    fact = [node for node in graph["nodes"] if node["kind"] == "fact" and node["state"] != "origin"][0]
    assert fact["payload"]["fact_type"] == "lab_inventory"
    assert fact["payload"]["asset_count"] == 3
    usage = client.get(f"/api/tasks/{lab_task['id']}/tool-usage").json()
    assert usage[0]["result"]["source"] == "unit-lab"


def test_out_of_scope_lab_inventory_is_rejected_before_execution(client):
    task = create_task(client)
    client.post(f"/api/tasks/{task['id']}/targets/import", json={"targets": ["10.40.0.0/24"]})
    response = client.post(
        f"/api/tasks/{task['id']}/tools/lab_inventory/run",
        json={"arguments": {"assets": [{"type": "ip", "identifier": "10.41.0.1"}]}},
    )
    assert response.status_code == 403
    assert client.get(f"/api/tasks/{task['id']}/assets").json() == []


def _relations(client, asset_id):
    return client.get(f"/api/assets/{asset_id}/relations").json()
