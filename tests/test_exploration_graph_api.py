import json

from pentora.database import Database


def test_manual_goal_api_and_active_graph(client, artex_task):
    task_id = artex_task["id"]
    url = f"/api/tasks/{task_id}"
    other = client.post("/api/tasks", json={"goal": "Unrelated inventory"}).json()
    assert client.post("/api/active", json={"id": str(task_id)}).json() == {"active": str(task_id)}

    root = client.get(f"{url}/exploration/nodes").json()[0]
    assert root["state"] == "origin"
    assert client.get(f"/api/exploration/graph?task=active").json()["nodes"][0]["id"] == str(root["id"])
    assert client.get("/api/exploration/graph").json() == client.get("/api/exploration/graph?task=active").json()
    response = client.post(f"{url}/goals", json={"text": "Review inventory", "vulnclass": "documentation"})
    assert response.status_code == 200, response.text
    goal = response.json()
    assert goal["state"] == "open" and goal["origin"] == "human"
    assert client.get(f"{url}/goals").json() == {"goals": [goal]}
    assert client.get("/api/exploration/graph").json()["edges"] == [
        {"src": str(root["id"]), "dst": goal["id"], "rel": "spawns"},
    ]
    edited = client.patch(f"{url}/goals/{goal['id']}", json={"text": "Review labels"})
    assert edited.json()["text"] == "Review labels"
    assert "vulnclass" not in edited.json()
    assert client.patch(f"/api/tasks/{other['id']}/goals/{goal['id']}", json={"text": "Wrong task"}).status_code == 404
    other_root = client.get(f"/api/tasks/{other['id']}/exploration/nodes").json()[0]["id"]
    cross = {"src_id": root["id"], "dst_id": other_root, "rel": "spawns"}
    assert client.put(f"{url}/exploration/edges", json=cross).status_code == 404
    assert client.post(f"{url}/exploration/activity", json={"node_id": other_root, "summary": "wrong task"}).status_code == 404
    assert client.get(url).json()["status"] == "created"
    assert client.delete(f"{url}/goals/{goal['id']}").json() == {"ok": True}
    assert client.get("/api/exploration/graph").json()["edges"] == []


def test_native_node_states_payload_edges_and_anchors(client, artex_task, database_dsn):
    url = f"/api/tasks/{artex_task['id']}/exploration"
    with Database(database_dsn).connect() as conn:
        asset_id = conn.execute(
            "INSERT INTO assets(type,domain) VALUES ('root_domain','exploration.example.org') RETURNING id",
        ).fetchone()["id"]

    ids = {}
    for kind, state in (
        ("begin", "open"), ("goal", "open"), ("intent", "open"), ("fact", "confirmed"),
        ("hint", "active"), ("digest", "active"),
    ):
        payload = {"summary": f"manual {kind}", "metadata": {"revision": 1}}
        result = client.post(f"{url}/nodes", json={"kind": kind, "state": state, "payload": payload})
        assert result.status_code == 201, result.text
        assert result.json()["payload"] == payload
        ids[kind] = result.json()["id"]

    # 发现项通过专用接口写入，通用节点接口不能伪造确认结果。
    assert client.post(f"{url}/nodes", json={"kind": "finding", "state": "confirmed"}).status_code == 422

    patch = client.patch(f"{url}/nodes/{ids['fact']}", json={
        "state": "dismissed", "payload": {"summary": "Updated"}, "anchor_asset_ids": [asset_id, asset_id],
    })
    assert patch.status_code == 200, patch.text
    assert patch.json()["state"] == "dismissed" and patch.json()["content_version"] == 1
    assert patch.json()["payload"] == {"summary": "Updated"}
    assert patch.json()["completed_at"] is None
    assert client.patch(f"{url}/nodes/{ids['fact']}", json={"state": "running"}).status_code == 422

    for src, rel, dst in (
        ("begin", "spawns", "goal"), ("fact", "derived_from", "begin"), ("intent", "yields", "fact"),
        ("fact", "proves", "goal"), ("digest", "covers", "fact"),
    ):
        data = {"src_id": ids[src], "dst_id": ids[dst], "rel": rel}
        edge = client.put(f"{url}/edges", json=data)
        assert edge.status_code == 200, edge.text
        assert client.put(f"{url}/edges", json=data).json() == edge.json()
    assert client.put(f"{url}/edges", json={"src_id": ids["fact"], "dst_id": ids["fact"], "rel": "proves"}).status_code == 422

    page = client.get("/api/exploration/nodes", params={
        "task": artex_task["id"], "kind": "fact", "state": "dismissed", "q": f"#{ids['fact']}",
    }).json()
    assert page["total"] == 1
    assert json.loads(page["items"][0]["payload"]) == {"summary": "Updated"}
    assert str(ids["goal"]) in page["refs"]

    assert client.get(f"{url}/nodes/{ids['fact']}/anchors").json() == [
        {"node_id": ids["fact"], "asset_id": asset_id},
    ]
    assert client.delete(f"{url}/nodes/{ids['fact']}").status_code == 409
    assert client.delete(f"{url}/nodes/{ids['fact']}/anchors/{asset_id}").status_code == 204
    assert client.delete(f"{url}/nodes/{ids['fact']}").status_code == 204
    graph = client.get(f"{url}/graph").json()
    assert graph["anchors"] == []
    assert all(ids["fact"] not in (edge["src_id"], edge["dst_id"]) for edge in graph["edges"])
    assert client.get(f"{url}/results").status_code == 404
    assert client.post(f"{url}/intents/{ids['intent']}/claim", json={"owner": "manual"}).status_code == 404


def test_reverse_anchor_query_preserves_history_on_asset_delete(client, artex_task, database_dsn):
    current = artex_task
    source = client.post("/api/tasks", json={"goal": "Direct history fixture"}).json()
    indirect = client.post("/api/tasks", json={"goal": "Indirect history fixture"}).json()
    path = f"/api/tasks/{current['id']}/asset-refs"
    empty = {"intents": [], "facts": [], "findings": []}
    with Database(database_dsn).connect() as conn:
        asset_id = conn.execute(
            "INSERT INTO assets(type,domain) VALUES ('root_domain','refs.example.org') RETURNING id",
        ).fetchone()["id"]
        conn.execute(
            "INSERT INTO task_relations(task_id, source_task_id) VALUES (%s,%s), (%s,%s)",
            (current["id"], source["id"], source["id"], indirect["id"]),
        )
        nodes = []
        for task, kind, state, text in (
            (current, "fact", "confirmed", "Local record"),
            (source, "intent", "done", "Direct history"),
            (source, "intent", "open", "Hidden live record"),
            (source, "finding", "confirmed", "Direct finding"),
            (indirect, "fact", "confirmed", "Hidden indirect record"),
        ):
            nodes.append(conn.execute(
                """
                INSERT INTO exploration_nodes(exploration_id,kind,state,payload)
                VALUES (%s,%s,%s,jsonb_build_object('text', %s::text)) RETURNING id
                """,
                (task["exploration_id"], kind, state, text),
            ).fetchone()["id"])
        conn.execute(
            "INSERT INTO exploration_anchors(node_id,asset_id) SELECT id, %s FROM unnest(%s::bigint[]) AS n(id)",
            (asset_id, nodes),
        )

    assert client.get(path).status_code == 400
    assert client.get(path, params={"asset_id": 2**63 - 1}).json() == empty
    response = client.get(path, params={"asset_id": asset_id})
    assert response.status_code == 200, response.text
    refs = response.json()
    assert refs["facts"] == [{"id": nodes[0], "kind": "fact", "state": "confirmed", "summary": "Local record"}]
    assert refs["intents"] == [{
        "id": nodes[1], "kind": "intent", "state": "done", "summary": "Direct history",
        "source_task_id": str(source["id"]), "inherited": True,
    }]
    assert [entry["id"] for entry in refs["findings"]] == [nodes[3]]
    forward = f"/api/tasks/{current['id']}/exploration/nodes/{nodes[0]}/anchors"
    assert client.get(forward).json() == [{"node_id": nodes[0], "asset_id": asset_id}]
    assert client.delete(forward.rsplit("/anchors", 1)[0]).status_code == 409
    assert client.delete(f"{forward}/{asset_id}").status_code == 204
    assert client.delete(forward.rsplit("/anchors", 1)[0]).status_code == 204
    assert client.get(path, params={"asset_id": asset_id}).json()["facts"] == []
    before = client.get(path, params={"asset_id": asset_id}).json()
    assert client.request("DELETE", "/api/assets", json={"ids": [asset_id]}).status_code == 409
    assert client.get(path, params={"asset_id": asset_id}).json() == before
    assert client.get(f"/api/tasks/{source['id']}/exploration/nodes/{nodes[1]}").status_code == 200
