import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import create_task


class _LabHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/debug":
            body = b"<html><head><title>Debug</title></head><body>Werkzeug Debugger Traceback (most recent call last)</body></html>"
        else:
            body = b"<html><head><title>Directory listing for /</title></head><body>index of /</body></html>"
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


@pytest.fixture
def lab_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LabHandler)
    server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}/"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _task_with_url(client, lab_url, environment="lab"):
    task = create_task(client, environment=environment)
    assert client.post(f"/api/tasks/{task['id']}/control", json={"action": "start"}).status_code == 200
    client.post(f"/api/tasks/{task['id']}/targets/import", json={"targets": [lab_url]})
    asset = client.post("/api/assets", json={"type": "url", "identifier": lab_url}).json()
    client.put(
        f"/api/tasks/{task['id']}/assets/{asset['id']}",
        json={"source_summary": "security test target"},
    )
    return task, asset


def test_security_headers_create_unconfirmed_finding_and_verify(client, lab_url):
    task, asset = _task_with_url(client, lab_url)
    intent = client.post(
        f"/api/tasks/{task['id']}/exploration/intents",
        json={
            "summary": "检查安全响应头",
            "tool_key": "web_security_headers",
            "arguments": {"url": lab_url},
            "anchor_asset_ids": [asset["id"]],
        },
    ).json()
    response = client.post(
        f"/api/tasks/{task['id']}/tools/web_security_headers/run",
        json={"arguments": {"url": lab_url}, "intent_id": intent["id"], "node_id": intent["id"]},
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["result"]["missing_headers"]
    assert result["ingest"]["finding_ids"]

    repeated = client.post(
        f"/api/tasks/{task['id']}/tools/web_security_headers/run",
        json={"arguments": {"url": lab_url}, "intent_id": intent["id"], "node_id": intent["id"]},
    )
    assert repeated.status_code == 200, repeated.text
    assert repeated.json()["ingest"]["finding_ids"] == result["ingest"]["finding_ids"]

    findings = client.get(f"/api/tasks/{task['id']}/findings").json()
    assert len(findings) == 1
    finding = findings[0]
    assert finding["status"] == "unconfirmed"
    assert finding["verification_status"] == "unverified"
    assert finding["vulnclass"] == "security_misconfiguration"
    assert finding["trigger"]
    assert finding["confidence"] == 60

    graph = client.get(f"/api/tasks/{task['id']}/exploration/graph").json()
    finding_node = [node for node in graph["nodes"] if node["kind"] == "finding"][0]
    assert finding_node["state"] == "candidate"
    assert any(edge["rel"] == "proves" and edge["dst_id"] == finding_node["id"] for edge in graph["edges"])
    assert any(edge["rel"] == "yields" and edge["dst_id"] == finding_node["id"] for edge in graph["edges"])

    verified = client.post(
        f"/api/tasks/{task['id']}/findings/{finding['id']}/verify",
        json={"decision": "confirmed", "reason": "在隔离靶场复核响应头"},
    )
    assert verified.status_code == 200, verified.text
    assert verified.json()["status"] == "confirmed"
    assert verified.json()["verification_status"] == "verified"
    graph = client.get(f"/api/tasks/{task['id']}/exploration/graph").json()
    finding_node = [node for node in graph["nodes"] if node["kind"] == "finding"][0]
    assert finding_node["state"] == "confirmed"


def test_lab_case_detects_finding_and_respects_lab_environment(client, lab_url):
    task, _ = _task_with_url(client, lab_url)
    response = client.post(
        f"/api/tasks/{task['id']}/tools/lab_vulnerability_case/run",
        json={"arguments": {"url": lab_url, "case": "directory_listing"}},
    )
    assert response.status_code == 200, response.text
    assert response.json()["result"]["detected"] is True
    assert response.json()["ingest"]["finding_ids"]
    finding = client.get(f"/api/tasks/{task['id']}/findings").json()[0]
    assert finding["status"] == "unconfirmed"
    assert finding["vulnclass"] == "information_disclosure"

    prod_task = create_task(client, environment="prod")
    client.post(f"/api/tasks/{prod_task['id']}/control", json={"action": "start"})
    client.post(f"/api/tasks/{prod_task['id']}/targets/import", json={"targets": [lab_url]})
    blocked = client.post(
        f"/api/tasks/{prod_task['id']}/tools/lab_vulnerability_case/run",
        json={"arguments": {"url": lab_url, "case": "directory_listing"}},
    )
    assert blocked.status_code == 403, blocked.text
    usage = client.get(f"/api/tasks/{prod_task['id']}/tool-usage").json()
    assert usage[0]["status"] == "blocked"


def test_finding_evidence_binding_and_retest(client, lab_url):
    task, asset = _task_with_url(client, lab_url)
    finding = client.post(
        f"/api/tasks/{task['id']}/findings",
        json={
            "vulnclass": "manual_case",
            "name": "人工候选发现",
            "severity": "medium",
            "summary": "人工登记的候选问题",
            "evidence": "观察到的响应差异",
            "trigger": "人工复核",
            "confidence": 40,
            "asset_ids": [asset["id"]],
        },
    )
    assert finding.status_code == 201, finding.text
    finding = finding.json()
    evidence = client.post(
        f"/api/tasks/{task['id']}/evidence",
        json={
            "source_traffic_id": "stage8-evidence",
            "captured_at": 1,
            "url": lab_url,
            "method": "GET",
            "status": 200,
            "content_type": "text/html",
            "req_head": "GET / HTTP/1.1",
            "resp_head": "HTTP/1.1 200 OK",
            "req_hash": "0" * 64,
            "resp_hash": "1" * 64,
            "req_len": 18,
            "resp_len": 100,
        },
    )
    assert evidence.status_code == 201, evidence.text
    snapshot_id = evidence.json()["id"]
    bound = client.post(
        f"/api/tasks/{task['id']}/findings/{finding['id']}/evidence",
        json={"snapshot_id": snapshot_id, "role": "proof", "note": "复现响应"},
    )
    assert bound.status_code == 201, bound.text
    refs = client.get(f"/api/tasks/{task['id']}/findings/{finding['id']}/evidence").json()
    assert refs[0]["snapshot_id"] == snapshot_id
    assert refs[0]["role"] == "proof"

    retest = client.post(
        f"/api/tasks/{task['id']}/findings/{finding['id']}/retests",
        json={"status": "completed", "verdict": "reproduced", "summary": "复现成功"},
    )
    assert retest.status_code == 201, retest.text
    retests = client.get(f"/api/tasks/{task['id']}/findings/{finding['id']}/retests").json()
    assert retests[0]["verdict"] == "reproduced"
