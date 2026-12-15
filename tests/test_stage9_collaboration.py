import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import create_task


class _LabHandler(BaseHTTPRequestHandler):
    def do_GET(self):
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


def test_report_includes_findings(client):
    response = client.post("/api/tasks", json={"goal": "report review", "description": "report fixture"})
    assert response.status_code == 201, response.text
    task = response.json()
    with client.app.state.database.connect() as conn:
        conn.execute(
            "INSERT INTO findings (task_id, name, severity, summary) VALUES (%s, %s, %s, %s)",
            (task["id"], "报告中的候选发现", "medium", "人工候选"),
        )
    report = client.post(f"/api/tasks/{task['id']}/reports", json={})
    assert report.status_code == 201, report.text
    assert "报告中的候选发现" in report.json()["content"]
    assert client.get(f"/api/tasks/{task['id']}/reports").json()[0]["id"] == report.json()["id"]



def test_retester_reproduces_finding(client, lab_url):
    task = create_task(client)
    client.post(f"/api/tasks/{task['id']}/control", json={"action": "start"})
    client.post(f"/api/tasks/{task['id']}/targets/import", json={"targets": [lab_url]})
    asset = client.post("/api/assets", json={"type": "url", "identifier": lab_url}).json()
    client.put(
        f"/api/tasks/{task['id']}/assets/{asset['id']}",
        json={"source_summary": "retester target"},
    )
    finding = client.post(
        f"/api/tasks/{task['id']}/findings",
        json={
            "vulnclass": "information_disclosure",
            "name": "目录列表暴露",
            "severity": "medium",
            "summary": "候选目录列表",
            "trigger": "GET /",
            "confidence": 75,
            "asset_ids": [asset["id"]],
        },
    ).json()

    response = client.post(f"/api/tasks/{task['id']}/findings/{finding['id']}/retest", json={})
    assert response.status_code == 200, response.text
    retest = response.json()
    assert retest["status"] == "completed"
    assert retest["verdict"] == "reproduced"
    retests = client.get(f"/api/tasks/{task['id']}/findings/{finding['id']}/retests").json()
    assert retests[0]["verdict"] == "reproduced"
