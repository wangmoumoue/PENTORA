import time

from conftest import create_task
from fake_agent_provider import FakeAgentProvider
from pentora.agents.engine import TaskSupervisor
from pentora.agents.engine.inbox import TaskInbox
from pentora.agents.store import AgentStore

TERMINAL = ("done", "paused", "failed", "stopped", "interrupted")


def _started_task(client, targets=("localhost",)):
    task = create_task(client)
    assert client.post(
        f"/api/tasks/{task['id']}/control", json={"action": "start"},
    ).status_code == 200
    assert client.post(
        f"/api/tasks/{task['id']}/targets/import", json={"targets": list(targets)},
    ).status_code == 200
    return task


def _wait_run(client, task_id, run_id, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline:
        runs = client.get(f"/api/tasks/{task_id}/agents/runs").json()
        run = next((item for item in runs if item["id"] == run_id), None)
        if run and run["state"] in TERMINAL:
            return run
        time.sleep(0.05)
    raise AssertionError(f"run {run_id} did not reach a terminal state")


def test_run_returns_202_and_runs_in_background(client):
    task = _started_task(client)
    started = time.perf_counter()
    response = client.post(
        f"/api/tasks/{task['id']}/agents/run",
        json={"max_rounds": 10, "max_workers": 1},
    )
    elapsed = time.perf_counter() - started

    assert response.status_code == 202, response.text
    assert elapsed < 2.0
    body = response.json()
    assert body["accepted"] is True

    run = _wait_run(client, task["id"], body["run"]["id"])
    assert run["state"] in ("done", "paused"), run
    assert run["checkpoint"]["rounds"] >= 1


def test_run_requires_running_task(client):
    task = create_task(client)
    response = client.post(f"/api/tasks/{task['id']}/agents/run", json={})
    assert response.status_code == 409


def test_supervisor_recovers_stale_run(client):
    task = _started_task(client)
    database = client.app.state.database
    stale = AgentStore(database).start_run(task["id"], 1, 10)

    supervisor = TaskSupervisor(
        database, FakeAgentProvider(), max_tasks=2, heartbeat_seconds=5,
    )
    try:
        supervisor.recover()
        runs = client.get(f"/api/tasks/{task['id']}/agents/runs").json()
        old = next(item for item in runs if item["id"] == stale["id"])
        assert old["state"] == "interrupted"
        assert any(
            item["id"] != stale["id"] and item["state"] in ("running", "done", "paused")
            for item in runs
        )
    finally:
        supervisor.shutdown()


def test_task_inbox_debounces_a_burst():
    inbox = TaskInbox()
    inbox.publish("worker.result", {"intent": 1})
    inbox.publish("finding.created", {"intent": 1})
    inbox.publish("asset.discovered", {"intent": 1})

    batch = inbox.wait(timeout=1, debounce=0.05)

    assert [event.kind for event in batch] == [
        "worker.result",
        "finding.created",
        "asset.discovered",
    ]
    assert inbox.wait(timeout=0.01) == []


def test_worker_event_wakes_planner_between_rounds(client):
    task = _started_task(client)
    response = client.post(
        f"/api/tasks/{task['id']}/agents/run",
        json={"max_rounds": 10, "max_workers": 1},
    )
    assert response.status_code == 202, response.text
    _wait_run(client, task["id"], response.json()["run"]["id"])

    events = client.get(f"/api/tasks/{task['id']}/agents/events").json()
    kinds = [event["kind"] for event in events]
    assert kinds.count("plan.completed") >= 2
    first_plan = kinds.index("plan.completed")
    worker_done = kinds.index("worker.result")
    second_plan = kinds.index("plan.completed", first_plan + 1)
    assert first_plan < worker_done < second_plan


def test_run_lets_existing_intent_execute_before_planning(client):
    task = _started_task(client)
    intent = client.post(
        f"/api/tasks/{task['id']}/exploration/intents",
        json={
            "summary": "先执行已有 Intent",
            "tool_key": "sha256_text",
            "arguments": {"text": "seed"},
        },
    ).json()

    response = client.post(
        f"/api/tasks/{task['id']}/agents/run",
        json={"max_rounds": 10, "max_workers": 1},
    )
    assert response.status_code == 202, response.text
    _wait_run(client, task["id"], response.json()["run"]["id"])

    events = client.get(f"/api/tasks/{task['id']}/agents/events").json()
    kinds = [event["kind"] for event in events]
    assert "worker.result" in kinds
    assert "plan.completed" in kinds
    assert kinds.index("worker.result") < kinds.index("plan.completed")

    updated = client.get(
        f"/api/tasks/{task['id']}/exploration/intents/{intent['id']}",
    ).json()
    assert updated["state"] == "done"
