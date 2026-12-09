from conftest import create_company
from pentora.database import Database


def test_task_api_uses_native_tables_and_connects_both_graphs(client):
    company = create_company(client)
    category = client.post("/api/task-categories", json={"name": "Manual inventory"})
    assert category.status_code == 201, category.text
    category_id = category.json()["id"]
    response = client.post("/api/tasks", json={
        "name": "Inventory review",
        "goal": "Review inventory",
        "category_id": category_id,
        "company_id": company["id"],
        "plan_heartbeat_seconds": 10,
    })
    assert response.status_code == 201, response.text
    task = response.json()
    task_id = task["id"]
    url = f"/api/tasks/{task_id}"
    assert task["status"] == "created"
    assert "plan_heartbeat_seconds" not in task
    assert task["description"] == "Unnamed task"
    detail = client.get(url).json()
    assert {key: value for key, value in detail.items() if key != "last_activity_unix"} == {
        key: value for key, value in task.items() if key != "last_activity_unix"
    }
    listed = next(item for item in client.get("/api/tasks").json()["tasks"] if item["id"] == task_id)
    assert {key: value for key, value in listed.items() if key != "last_activity_unix"} == {
        key: value for key, value in task.items() if key != "last_activity_unix"
    }
    assert client.get("/api/system").status_code == 200

    patched = client.patch(url, json={"name": "Reviewed inventory", "category_id": None, "pinned": True})
    assert patched.status_code == 200, patched.text
    assert patched.json()["name"] == "Reviewed inventory"
    assert patched.json()["pinned"] is True and "category_id" not in patched.json()
    assert client.patch(url, json={"plan_quiet_mode": None}).status_code == 422

    asset = client.post("/api/assets", json={
        "task_id": int(task_id),
        "assets": [{"type": "root_domain", "domain": "task-inventory.example.org"}],
    }).json()
    assert asset["errors"] is None
    asset_id = asset["results"][0]["id"]
    node = client.post(f"{url}/exploration/nodes", json={
        "kind": "fact", "state": "confirmed", "payload": {"summary": "Inventory verified"}, "anchor_asset_ids": [asset_id],
    })
    assert node.status_code == 201, node.text
    graph = client.get(f"{url}/exploration/graph").json()
    assert any(record["state"] == "origin" for record in graph["nodes"])
    assert graph["anchors"][0]["asset_id"] == asset_id
    context = client.get(f"{url}/context").json()
    assert context["exploration"]["id"] == task["exploration_id"]
    assert context["assets"] == {"total": 1, "by_type": {"root_domain": 1}}
    assert client.get(f"{url}/dashboard").json()["asset_counts"] == {"root_domain": 1}
    assert any(event["kind"] == "task_lifecycle" for event in client.get(f"{url}/timeline").json())

    assert client.delete(url).status_code == 204
    assert client.get(url).status_code == 404
    assert client.get(f"{url}/exploration/graph").status_code == 404
    remaining_assets = client.get("/api/assets", params={"dsl": "domain==task-inventory.example.org"}).json()
    assert remaining_assets["assets"][0]["id"] == asset_id
    assert remaining_assets["assets"][0]["task_ids"] == []


def test_manual_task_status_and_activity_follow_native_constraints(client, artex_task, database_dsn):
    url = f"/api/tasks/{artex_task['id']}"
    for action, status in (("start", "running"), ("pause", "paused"), ("resume", "running"), ("stop", "done")):
        response = client.post(f"{url}/control", json={"action": action})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == status
    assert "end_reason" not in response.json()
    with Database(database_dsn).connect() as conn:
        assert conn.execute(
            "SELECT end_reason FROM tasks WHERE id = %s", (artex_task["id"],),
        ).fetchone()["end_reason"] == "operator_stop"
    assert response.json()["completed_at"]
    assert client.post(f"{url}/control", json={"action": "start"}).status_code == 409
    activity = client.get(f"{url}/activity").json()
    assert [entry["action"] for entry in activity] == ["create", "start", "pause", "resume", "stop"]
    assert activity[-1]["status"] == "done"


def test_task_responses_include_persisted_relationships_in_order(client, database_dsn, artex_task):
    task_id = artex_task["id"]
    url = f"/api/tasks/{task_id}"
    empty = client.get(url).json()
    assert empty["llm_failover_state"] == "default"
    assert empty["source_task_ids"] == []
    assert empty["company_ids"] is None
    assert empty["llm_profile_ids"] == []
    assert not {"updated_at", "end_reason", "company_id"} & empty.keys()

    sources = [
        client.post("/api/tasks", json={"goal": f"Review record {index}"}).json()["id"]
        for index in (1, 2)
    ]
    companies = [create_company(client)["id"] for _ in range(3)]
    category = client.post("/api/task-categories", json={"name": "Relationship review"}).json()
    with Database(database_dsn).connect() as conn:
        profiles = [
            conn.execute(
                "INSERT INTO llm_profiles(name, format, model) VALUES (%s, 'openai', 'fixture') RETURNING id",
                (f"Task relationship fixture {index}",),
            ).fetchone()["id"]
            for index in (1, 2)
        ]
        conn.execute(
            """
            INSERT INTO task_relations(task_id, source_task_id, created_at)
            VALUES (%s, %s, now() - interval '1 minute'), (%s, %s, now())
            """,
            (task_id, sources[1], task_id, sources[0]),
        )
        conn.execute(
            """
            INSERT INTO task_scope(task_id, kind, company_id, approved_by_operator)
            VALUES (%s, 'company', %s, true), (%s, 'company', %s, false), (%s, 'company', %s, true)
            """,
            (task_id, companies[1], task_id, companies[2], task_id, companies[0]),
        )
        conn.execute(
            "INSERT INTO task_llm_profiles(task_id, profile_id, position) VALUES (%s, %s, 1), (%s, %s, 0)",
            (task_id, profiles[0], task_id, profiles[1]),
        )
        conn.execute(
            "UPDATE tasks SET active_llm_profile_id = %s WHERE id = %s", (profiles[1], task_id),
        )
        conn.execute(
            """
            UPDATE task_llm_profiles
            SET status = 'quota_exhausted', exhausted_at = now(), last_error = 'Saved quota status'
            WHERE task_id = %s AND profile_id = %s
            """, (task_id, profiles[0]),
        )

    patch = client.patch(url, json={"category_id": category["id"]})
    detail = client.get(url)
    listing = client.get("/api/tasks")
    context = client.get(f"{url}/context")
    assert patch.status_code == detail.status_code == listing.status_code == context.status_code == 200
    list_task = next(task for task in listing.json()["tasks"] if task["id"] == str(task_id))
    detail_task = detail.json()
    expected = {
        "category_name": category["name"],
        "source_task_ids": [str(value) for value in sources[::-1]],
        "company_ids": [companies[1], companies[2], companies[0]],
        "llm_profile_ids": profiles[::-1],
        "llm_failover_state": "ready",
        "llm_failover_reason": "Saved quota status",
    }
    assert {key: detail_task[key] for key in expected} == expected
    assert {key: list_task[key] for key in expected} == expected
    legacy_expected = dict(expected, source_task_ids=[int(value) for value in sources[::-1]])
    for task in (patch.json(), context.json()["task"]):
        assert {key: task[key] for key in legacy_expected} == legacy_expected

    with Database(database_dsn).connect() as conn:
        conn.execute("UPDATE tasks SET active_llm_profile_id = NULL WHERE id = %s", (task_id,))
    assert client.get(url).json()["llm_failover_state"] == "chain_exhausted"
