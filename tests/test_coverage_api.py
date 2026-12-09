from pentora.database import Database


def test_coverage_summary_and_graph(client, database_dsn):
    task = client.post("/api/tasks", json={"goal": "coverage review"}).json()
    task_id = int(task["id"])
    client.post(f"/api/tasks/{task['id']}/scope", json={
        "kind": "root_domain", "value": "coverage.test",
    })
    registered = client.post("/api/assets", json={"task_id": task_id, "assets": [
        {"type": "root_domain", "domain": "coverage.test"},
        {"type": "subdomain", "domain": "api.coverage.test"},
    ]})
    assert registered.status_code == 200, registered.text
    assert registered.json()["errors"] is None, registered.text
    root_id, sub_id = [item["id"] for item in registered.json()["results"]]

    with Database(database_dsn).connect() as conn:
        fact_id = conn.execute(
            "INSERT INTO exploration_nodes(exploration_id, kind, state) VALUES (%s, 'fact', 'confirmed') RETURNING id",
            (task["exploration_id"],),
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO exploration_anchors(node_id, asset_id) VALUES (%s, %s)",
            (fact_id, root_id),
        )

        conn.execute(
            """
            INSERT INTO exploration_nodes(exploration_id, kind, payload)
            VALUES (%s, 'goal', '{"vulnclass":"Area B"}')
            """, (task["exploration_id"],),
        )
        conn.execute(
            """
            INSERT INTO coverage_ledger(task_id, surface, risk_area, outcome)
            VALUES (%s, 'fixture page', 'area a', 'needs_follow_up')
            """, (task_id,),
        )

    summary = client.get(f"/api/tasks/{task['id']}/coverage")
    assert summary.status_code == 200, summary.text
    body = summary.json()
    assert body["enabled"] is True
    assert body["scope_rows"] == 1
    assert body["denominator"] == 2
    assert body["tested"] == 1
    assert body["pct"] == 1 / 2
    assert body["by_type"] == [
        {"type": "root_domain", "total": 1, "tested": 1},
        {"type": "subdomain", "total": 1, "tested": 0},
    ]

    assert body["entries"][0]["outcome"] == "needs_follow_up"
    assert body["unexamined"] == ["area b"]
    assert body["gaps"] == [
        {"kind": "unrecorded_risk_class", "risk_area": "area b"},
        {"kind": "needs_follow_up", "surface": "fixture page", "risk_area": "area a"},
    ]
    assert body["findings_by_class"] == {}
    assert body["completeness"]["state"] == "in_progress"

    graph = client.get(f"/api/tasks/{task['id']}/coverage-graph")
    assert graph.status_code == 200, graph.text
    graph = graph.json()
    assert {"nodes", "edges"} <= graph.keys()
    nodes = {node["key"]: node for node in graph["nodes"]}
    assert nodes[f"a:{root_id}"]["kind"] == "root_domain"
    assert nodes[f"a:{root_id}"]["tested"] is True
    assert nodes[f"a:{sub_id}"]["in_scope"] is True
    assert {"src": f"a:{sub_id}", "dst": f"a:{root_id}"} in graph["edges"]


def test_coverage_disabled_returns_zero_summary(client):
    task = client.post("/api/tasks", json={"goal": "no coverage", "coverage_enabled": False}).json()
    response = client.get(f"/api/tasks/{task['id']}/coverage")
    assert response.status_code == 200, response.text
    assert response.json() == {
        "enabled": False, "scope_rows": 0, "denominator": 0, "tested": 0,
        "pct": None, "by_type": [],
    }


def test_company_reattribute_endpoint(client, database_dsn):
    company = client.post("/api/companies", json={"name": "Reattribute Co"}).json()
    added = client.post(f"/api/companies/{company['id']}/scope", json={
        "scope": [{"kind": "domain", "value": "reattribute.example.org"}],
    })
    assert added.status_code == 200, added.text
    with Database(database_dsn).connect() as conn:
        asset_id = conn.execute(
            """
            INSERT INTO assets(type, domain, root_domain, company_source)
            VALUES ('root_domain', 'reattribute.example.org', 'reattribute.example.org', 'scope')
            RETURNING id
            """,
        ).fetchone()["id"]

    response = client.post("/api/companies/reattribute")
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}
    with Database(database_dsn).connect() as conn:
        row = conn.execute(
            "SELECT company_id, company_source FROM assets WHERE id = %s", (asset_id,),
        ).fetchone()
    assert row == {"company_id": company["id"], "company_source": "scope"}
