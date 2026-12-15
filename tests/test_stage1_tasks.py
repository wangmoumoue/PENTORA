import json
import logging

from pentora.server.logging import JsonFormatter, TextFormatter


def test_json_log_formatter_exposes_structured_fields():
    record = logging.LogRecord(
        "pentora.tasks.service", logging.INFO, __file__, 1, "task lifecycle", (), None,
    )
    record.task_id = 42
    record.action = "start"
    record.status = "running"
    payload = json.loads(JsonFormatter().format(record))
    assert payload["message"] == "task lifecycle"
    assert payload["task_id"] == 42
    assert payload["action"] == "start"
    assert payload["status"] == "running"
    assert payload["level"] == "INFO"

def test_text_log_formatter_keeps_structured_fields():
    record = logging.LogRecord(
        "pentora.tasks.service", logging.INFO, __file__, 1, "task lifecycle", (), None,
    )
    record.task_id = 7
    record.action = "pause"
    record.status = "paused"
    line = TextFormatter("%(levelname)s %(message)s").format(record)
    assert "task lifecycle" in line
    assert "task_id=7" in line
    assert "action=pause" in line
    assert "status=paused" in line


def test_task_categories_and_artex_options(client):
    category = client.post("/api/task-categories", json={"name": "Recon"})
    assert category.status_code == 201, category.text
    category = category.json()
    response = client.post(
        "/api/tasks",
        json={
            "name": "configured-task",
            "goal": "g",
            "category_id": category["id"],
            "timeout_seconds": 60,
            "plan_heartbeat_seconds": 10,
            "plan_quiet_mode": False,
            "coverage_enabled": False,
            "target_gate": True,
        },
    )
    assert response.status_code == 201, response.text
    task = response.json()
    assert task["category_id"] == category["id"]
    assert "plan_heartbeat_seconds" not in task
    assert task["plan_quiet_mode"] is False
    assert task["coverage_enabled"] is False
    assert task["target_gate"] is True
    assert task["exploration_id"] > 0

    started = client.post(f"/api/tasks/{task['id']}/control", json={"action": "start"}).json()
    assert started["status"] == "running"
    assert started["first_run_at"] is not None
    assert started["deadline_at"] is not None
    paused = client.post(f"/api/tasks/{task['id']}/control", json={"action": "pause"}).json()
    assert paused["paused"] is True
    resumed = client.post(f"/api/tasks/{task['id']}/control", json={"action": "resume"}).json()
    assert resumed["paused"] is False
    assert resumed["deadline_at"] >= paused["deadline_at"]

    categories = client.get("/api/task-categories").json()
    assert any(item["id"] == category["id"] for item in categories)


def test_task_delete_removes_exploration(client, artex_task):
    task = artex_task
    response = client.delete(f"/api/tasks/{task['id']}")
    assert response.status_code == 204, response.text
    assert client.get(f"/api/tasks/{task['id']}").status_code == 404
    assert client.get(f"/api/tasks/{task['id']}/exploration").status_code == 404


def test_task_update_patch(client, artex_task):
    task = artex_task
    response = client.patch(
        f"/api/tasks/{task['id']}",
        json={"name": "renamed", "pinned": True, "plan_quiet_mode": False, "target_gate": True},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["name"] == "renamed"
    assert body["pinned_at"] is not None
    assert body["plan_quiet_mode"] is False
    assert body["target_gate"] is True
