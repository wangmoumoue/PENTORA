from pentora.database import Database


def test_task_dto_and_list_shape(client):
    created = client.post("/api/tasks", json={"goal": "shape review"})
    assert created.status_code == 201, created.text
    task = created.json()
    assert isinstance(task["id"], str)
    for key in (
        "created_unix", "last_activity_unix", "goals_total", "goals_met", "in_flight",
        "tokens", "findings", "source_task_ids", "company_ids", "coverage_enabled",
    ):
        assert key in task, key
    assert task["source_task_ids"] == []
    assert task["company_ids"] is None
    assert task["tokens"] == {
        "input_tokens": 0, "output_tokens": 0, "cache_read_tokens": 0, "cache_write_tokens": 0,
    }
    assert task["findings"] == {"critical": 0, "high": 0, "medium": 0, "low": 0}

    listing = client.get("/api/tasks")
    assert listing.status_code == 200, listing.text
    body = listing.json()
    assert isinstance(body, dict) and isinstance(body["tasks"], list)
    assert body["active"] == task["id"]
    assert any(item["id"] == task["id"] for item in body["tasks"])

    detail = client.get(f"/api/tasks/{task['id']}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["id"] == task["id"]


def test_task_relations_and_scope_sources(client):
    source = client.post("/api/tasks", json={"goal": "source"}).json()
    company = client.post("/api/companies", json={"name": "Task DTO Co"}).json()
    created = client.post("/api/tasks", json={
        "goal": "child",
        "source_task_ids": [source["id"]],
        "company_ids": [company["id"]],
    })
    assert created.status_code == 201, created.text
    child = created.json()
    assert child["source_task_ids"] == [source["id"]]
    assert child["company_ids"] == [company["id"]]

    client.post(
        f"/api/tasks/{source['id']}/scope",
        json={"kind": "root_domain", "value": "source.example.org"},
    )
    scopes = client.get(f"/api/tasks/{child['id']}/scope")
    assert scopes.status_code == 200, scopes.text
    rows = [row for row in scopes.json()["scope"] if row["kind"] == "root_domain"]
    assert [row["task_id"] for row in rows] == [int(source["id"])]
    assert rows[0]["domain"] == "example.org"

    filtered = client.get("/api/tasks", params={"company": str(company["id"])})
    assert [item["id"] for item in filtered.json()["tasks"]] == [child["id"]]
    assert client.get("/api/tasks", params={"company": "not-a-number"}).json()["tasks"] == []


def test_task_metrics_match_artex_dto(client, database_dsn):
    task = client.post("/api/tasks", json={"goal": "metrics review"}).json()
    with Database(database_dsn).connect() as conn:
        exploration_id = task["exploration_id"]
        conn.execute(
            """
            INSERT INTO activity(exploration_id, kind, input_tokens, output_tokens,
                                 cache_read_tokens, cache_write_tokens)
            VALUES (%s, 'result', 10, 5, 3, 2),
                   (%s, 'result', 4, 1, 0, 0),
                   (%s, 'note', 100, 100, 100, 100)
            """, (exploration_id, exploration_id, exploration_id),
        )
        conn.execute(
            """
            INSERT INTO exploration_nodes(exploration_id, kind, state)
            VALUES (%s, 'goal', 'met'), (%s, 'goal', 'open'),
                   (%s, 'intent', 'running'), (%s, 'intent', 'running'),
                   (%s, 'intent', 'done')
            """, (exploration_id, exploration_id, exploration_id, exploration_id, exploration_id),
        )
        conn.execute(
            "INSERT INTO findings(task_id, severity) VALUES (%s, 'critical'), (%s, 'high'), (%s, 'high')",
            (task["id"], task["id"], task["id"]),
        )

    detail = client.get(f"/api/tasks/{task['id']}").json()
    assert detail["tokens"] == {
        "input_tokens": 14, "output_tokens": 6, "cache_read_tokens": 3, "cache_write_tokens": 2,
    }
    assert detail["goals_total"] == 2
    assert detail["goals_met"] == 1
    assert detail["in_flight"] == 2
    assert detail["findings"] == {"critical": 1, "high": 2, "medium": 0, "low": 0}
    assert detail["last_activity_unix"] > 0

    listed = next(
        item for item in client.get("/api/tasks").json()["tasks"] if item["id"] == task["id"]
    )
    assert listed["tokens"] == detail["tokens"]
    assert listed["goals_total"] == detail["goals_total"]
    assert listed["findings"] == detail["findings"]
