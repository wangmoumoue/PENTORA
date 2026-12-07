import json
import time

from conftest import create_task
from pentora.agents.llm_utils import extract_json
from fake_agent_provider import FakeAgentProvider
from pentora.agents.service import AgentService


def _started_task(client, targets=("localhost",)):
    task = create_task(client)
    assert client.post(f"/api/tasks/{task['id']}/control", json={"action": "start"}).status_code == 200
    assert client.post(
        f"/api/tasks/{task['id']}/targets/import", json={"targets": list(targets)},
    ).status_code == 200
    return task


def test_llm_goals_planner_worker_and_main_agent(client):
    task = _started_task(client)
    database = client.app.state.database
    service = AgentService(database, FakeAgentProvider())

    goals = service.goals(task["id"])
    assert len(goals["created_goal_ids"]) == 1
    assert len(goals["created_constraint_ids"]) == 1

    plan = service.plan(task["id"])
    assert len(plan.created_intent_ids) == 1

    worked = service.worker(task["id"], owner="llm-worker")
    assert worked.state == "done"
    assert worked.tool_key == "dns_lookup"

    message = service.message(task["id"], "下一步做什么？")
    assert "localhost" in message["reply"]
    activity = client.get(f"/api/tasks/{task['id']}/exploration/activity").json()
    assert any(item["kind"] == "main_message" for item in activity)


def test_engine_run_writes_runs_and_events(client):
    task = _started_task(client)
    response = client.post(
        f"/api/tasks/{task['id']}/agents/run",
        json={"max_rounds": 10, "max_workers": 2, "retries": 1},
    )
    assert response.status_code == 202, response.text
    body = response.json()
    run_id = body["run"]["id"]

    deadline = time.time() + 15
    run = None
    while time.time() < deadline:
        runs = client.get(f"/api/tasks/{task['id']}/agents/runs").json()
        run = next((item for item in runs if item["id"] == run_id), None)
        if run and run["state"] in ("done", "paused", "failed", "stopped", "interrupted"):
            break
        time.sleep(0.05)

    assert run is not None, body
    assert run["state"] in ("done", "paused"), run
    assert run["checkpoint"]
    events = client.get(f"/api/tasks/{task['id']}/agents/events").json()
    kinds = {item["kind"] for item in events}
    assert "plan.completed" in kinds
    assert "worker.result" in kinds


def test_target_gate_blocks_unapproved_intent(client):
    task = _started_task(client)
    assert client.patch(f"/api/tasks/{task['id']}", json={"target_gate": True}).status_code == 200
    intent = client.post(
        f"/api/tasks/{task['id']}/exploration/intents",
        json={
            "summary": "需要审批的目标",
            "tool_key": "dns_lookup",
            "arguments": {"host": "localhost"},
        },
    ).json()
    response = client.post(
        f"/api/tasks/{task['id']}/agents/worker",
        json={"owner": "gate-worker", "intent_id": intent["id"]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["state"] == "blocked"
    usage = client.get(f"/api/tasks/{task['id']}/tool-usage").json()
    assert usage[0]["status"] == "blocked"


def test_tool_rate_limit_returns_429(client, monkeypatch):
    task = _started_task(client)
    monkeypatch.setenv("PENTORA_TOOL_RATE_LIMIT", "1")
    first = client.post(
        f"/api/tasks/{task['id']}/tools/dns_lookup/run",
        json={"arguments": {"host": "localhost"}},
    )
    assert first.status_code == 200, first.text
    second = client.post(
        f"/api/tasks/{task['id']}/tools/dns_lookup/run",
        json={"arguments": {"host": "localhost"}},
    )
    assert second.status_code == 429, second.text
    assert second.json()["usage_id"] > 0
    usage = client.get(f"/api/tasks/{task['id']}/tool-usage").json()
    assert any(item["status"] == "rate_limited" for item in usage)


def test_extract_json_accepts_code_fences():
    assert extract_json('```json\n{"ok": true}\n```') == {"ok": True}

def test_intent_dependencies_block_claim_until_done(client):
    task = _started_task(client)
    first = client.post(
        f"/api/tasks/{task['id']}/exploration/intents",
        json={"summary": "前置解析", "tool_key": "dns_lookup", "arguments": {"host": "localhost"}},
    ).json()
    second = client.post(
        f"/api/tasks/{task['id']}/exploration/intents",
        json={
            "summary": "依赖前置解析",
            "tool_key": "dns_lookup",
            "arguments": {"host": "localhost"},
            "depends_on": [first["id"]],
        },
    ).json()

    blocked = client.post(
        f"/api/tasks/{task['id']}/agents/worker",
        json={"intent_id": second["id"]},
    )
    assert blocked.status_code == 200
    assert blocked.json()["state"] == "idle"
    assert client.get(
        f"/api/tasks/{task['id']}/exploration/intents/{second['id']}",
    ).json()["state"] == "open"

    assert client.post(
        f"/api/tasks/{task['id']}/agents/worker",
        json={"intent_id": first["id"]},
    ).json()["state"] == "done"
    assert client.post(
        f"/api/tasks/{task['id']}/agents/worker",
        json={"intent_id": second["id"]},
    ).json()["state"] == "done"
def test_run_pauses_when_round_budget_leaves_open_intents(client):
    task = _started_task(client, ["localhost", "http://127.0.0.1:18081/"])
    response = client.post(
        f"/api/tasks/{task['id']}/agents/run",
        json={"max_rounds": 1, "max_workers": 1},
    )
    assert response.status_code == 202, response.text
    run_id = response.json()["run"]["id"]
    deadline = time.time() + 15
    run = None
    while time.time() < deadline:
        runs = client.get(f"/api/tasks/{task['id']}/agents/runs").json()
        run = next((item for item in runs if item["id"] == run_id), None)
        if run and run["state"] in ("done", "paused", "failed", "stopped", "interrupted"):
            break
        time.sleep(0.05)
    assert run is not None
    assert run["state"] == "paused", run
    status = client.get(f"/api/tasks/{task['id']}/agents/status").json()
    assert status["open_intents"] >= 1
