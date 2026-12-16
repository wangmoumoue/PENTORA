def test_manual_task_dashboard_and_timeline(client, artex_task):
    task_id = artex_task["id"]
    assert client.get(f"/api/tasks/{task_id}").json()["status"] == "created"

    dashboard = client.get(f"/api/tasks/{task_id}/dashboard")
    assert dashboard.status_code == 200, dashboard.text
    assert dashboard.json()["task"]["id"] == int(task_id)
    assert dashboard.json()["intent_counts"] == {}

    timeline = client.get(f"/api/tasks/{task_id}/timeline")
    assert timeline.status_code == 200, timeline.text
    assert any(item["kind"] == "task_lifecycle" for item in timeline.json())
