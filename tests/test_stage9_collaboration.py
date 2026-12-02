import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from conftest import create_task
from pentora.agents.llm_context import llm_call
from pentora.agents.providers.base import LLMResponse
from pentora.agents.providers.recording import RecordingProvider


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


class _FakeProvider:
    model = "fake-model"

    def complete(self, system_prompt, user_prompt, tools=None):
        return LLMResponse(content="fake", tool_calls=[])


def test_skills_and_side_questions(client):
    skill = client.post("/api/skills", json={
        "key": "basic-recon",
        "name": "基础资产发现",
        "description": "先用 DNS 和 HTTP 基础信息建立资产视图",
        "content": "只做只读检查，不执行破坏性操作。",
    })
    assert skill.status_code == 201, skill.text
    assert client.get("/api/skills").json()[0]["key"] == "basic-recon"
    assert client.post("/api/skills/basic-recon/use", json={}).status_code == 200

    task = create_task(client)
    assert client.post(f"/api/tasks/{task['id']}/control", json={"action": "start"}).status_code == 200
    notifications = client.get(f"/api/notifications?task_id={task['id']}").json()
    assert any(item["kind"] == "task_status" for item in notifications)
    question = client.post(
        f"/api/tasks/{task['id']}/side-questions",
        json={"question": "当前任务应该先做什么？"},
    )
    assert question.status_code == 201, question.text
    assert question.json()["answer"]
    listed = client.get(f"/api/tasks/{task['id']}/side-questions").json()
    assert listed[0]["question"] == "当前任务应该先做什么？"


def test_report_archive_and_notifications(client):
    task = create_task(client)
    finding = client.post(
        f"/api/tasks/{task['id']}/findings",
        json={
            "vulnclass": "manual_case",
            "name": "报告中的候选发现",
            "severity": "medium",
            "summary": "人工候选",
            "confidence": 50,
        },
    )
    assert finding.status_code == 201, finding.text
    report = client.post(f"/api/tasks/{task['id']}/reports", json={})
    assert report.status_code == 201, report.text
    assert "报告中的候选发现" in report.json()["content"]
    assert client.get(f"/api/tasks/{task['id']}/reports").json()[0]["id"] == report.json()["id"]

    archive = client.post(f"/api/tasks/{task['id']}/archive", json={})
    assert archive.status_code == 200, archive.text
    assert archive.json()["archive"]["state"] == "ready"
    assert archive.json()["snapshot"]["findings"]
    loaded = client.get(f"/api/tasks/{task['id']}/archive").json()
    assert loaded["snapshot"]["task"]["id"] == task["id"]

    notifications = client.get("/api/notifications").json()
    kinds = {item["kind"] for item in notifications}
    assert {"report", "archive"} <= kinds
    unread = client.get("/api/notifications?unread_only=true").json()
    assert unread
    marked = client.post(f"/api/notifications/{unread[0]['id']}/read", json={})
    assert marked.status_code == 200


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


def test_llm_recorder(client):
    task = create_task(client)
    database = client.app.state.database
    provider = RecordingProvider(database, _FakeProvider())
    with llm_call(task["id"], "unit-test"):
        assert provider.complete("system", "user").content == "fake"
    calls = client.get(f"/api/llm/calls?task_id={task['id']}").json()
    assert calls[0]["purpose"] == "unit-test"
    assert calls[0]["status"] == "success"
    assert calls[0]["model"] == "fake-model"


def test_enrichment_job_and_mcp_local_registry(client, lab_url):
    task = create_task(client)
    client.post(f"/api/tasks/{task['id']}/control", json={"action": "start"})
    client.post(f"/api/tasks/{task['id']}/targets/import", json={"targets": [lab_url]})
    asset = client.post("/api/assets", json={"type": "url", "identifier": lab_url}).json()
    client.put(f"/api/tasks/{task['id']}/assets/{asset['id']}", json={"source_summary": "enrich"})
    job = client.post(
        f"/api/tasks/{task['id']}/assets/{asset['id']}/enrich",
        json={"tool_key": "http_probe"},
    )
    assert job.status_code == 200, job.text
    for _ in range(20):
        jobs = client.get(f"/api/tasks/{task['id']}/enrichment-jobs").json()
        if jobs and jobs[0]["status"] in ("success", "error"):
            break
        time.sleep(0.1)
    assert jobs[0]["status"] == "success", jobs[0]

    bad = client.post("/api/mcp/servers", json={"name": "bad", "url": "http://example.com/mcp"})
    assert bad.status_code == 422
    good = client.post("/api/mcp/servers", json={"name": "lab", "url": "http://127.0.0.1:9/mcp"})
    assert good.status_code == 201, good.text
    assert any(item["name"] == "lab" for item in client.get("/api/mcp/servers").json())
