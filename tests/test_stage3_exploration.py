from conftest import create_task


def test_intent_lineage_and_evidence_references(client):
    task = create_task(client)
    asset = client.post(
        "/api/assets", json={"type": "root_domain", "identifier": "explore.example.test"},
    ).json()
    client.put(
        f"/api/tasks/{task['id']}/assets/{asset['id']}",
        json={"source_summary": "initial target"},
    )
    goal = client.post(
        f"/api/tasks/{task['id']}/exploration/nodes",
        json={"kind": "goal", "state": "open", "summary": "map the lab target"},
    ).json()
    intent = client.post(
        f"/api/tasks/{task['id']}/exploration/intents",
        json={
            "summary": "resolve the target",
            "goal_node_id": goal["id"],
            "tool_key": "dns_lookup",
            "arguments": {"host": "explore.example.test"},
            "anchor_asset_ids": [asset["id"]],
        },
    )
    assert intent.status_code == 201, intent.text
    intent = intent.json()

    edges = client.get(f"/api/tasks/{task['id']}/exploration/edges").json()
    assert len(edges) == 1
    assert edges[0]["src_id"] == goal["id"]
    assert edges[0]["dst_id"] == intent["id"]
    assert edges[0]["rel"] == "spawns"

    evidence = client.post(
        f"/api/tasks/{task['id']}/evidence",
        json={
            "source_traffic_id": "traffic-1",
            "captured_at": 0,
            "url": "https://explore.example.test/",
            "method": "GET",
            "status": 200,
            "content_type": "text/html",
            "req_head": "GET / HTTP/1.1",
            "resp_head": "HTTP/1.1 200 OK",
            "req_hash": "0" * 64,
            "resp_hash": "1" * 64,
            "req_len": 18,
            "resp_len": 0,
        },
    )
    assert evidence.status_code == 201, evidence.text
    snapshot_id = evidence.json()["id"]
    attached = client.put(
        f"/api/tasks/{task['id']}/exploration/nodes/{intent['id']}/evidence/{snapshot_id}",
        json={},
    )
    assert attached.status_code == 200, attached.text
    refs = client.get(f"/api/tasks/{task['id']}/exploration/nodes/{intent['id']}/evidence").json()
    assert refs[0]["snapshot_id"] == snapshot_id

    graph = client.get(f"/api/tasks/{task['id']}/exploration/graph")
    assert graph.status_code == 200, graph.text
    bundle = graph.json()
    assert {goal["id"], intent["id"]} <= {node["id"] for node in bundle["nodes"]}
    assert any(node["state"] == "origin" for node in bundle["nodes"])
    assert bundle["edges"][0]["rel"] == "spawns"
    assert bundle["anchors"][0]["asset_id"] == asset["id"]
    assert bundle["evidence"][0]["snapshot_id"] == snapshot_id


def test_tool_execution_is_linked_to_intent_and_result(client):
    task = create_task(client)
    intent = client.post(
        f"/api/tasks/{task['id']}/exploration/intents",
        json={"summary": "hash a lab string", "tool_key": "sha256_text"},
    ).json()
    response = client.post(
        f"/api/tasks/{task['id']}/tools/sha256_text/run",
        json={
            "arguments": {"text": "hello"},
            "intent_id": intent["id"],
            "node_id": intent["id"],
            "complete_intent": True,
        },
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["result"]["sha256"] == "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"
    assert body["usage_id"] > 0

    updated = client.get(f"/api/tasks/{task['id']}/exploration/intents/{intent['id']}").json()
    assert updated["state"] == "done"

    results = client.get(f"/api/tasks/{task['id']}/exploration/results?intent_id={intent['id']}").json()
    assert results[0]["status"] == "success"
    assert results[0]["intent_id"] == intent["id"]
    assert results[0]["result"]["bytes"] == 5

    graph = client.get(f"/api/tasks/{task['id']}/exploration/graph").json()
    assert graph["results"][0]["id"] == body["usage_id"]
    assert any(item["kind"] == "tool_run" for item in client.get(
        f"/api/tasks/{task['id']}/exploration/activity",
    ).json())

def test_intent_claim_heartbeat_and_settle(client):
    task = create_task(client)
    intent = client.post(
        f"/api/tasks/{task['id']}/exploration/intents",
        json={"summary": "claimable intent"},
    ).json()
    claimed = client.post(
        f"/api/tasks/{task['id']}/exploration/intents/{intent['id']}/claim",
        json={"owner": "worker-1"},
    )
    assert claimed.status_code == 200, claimed.text
    claim = claimed.json()
    assert claim["state"] == "running"
    assert claim["unclaim_token"]
    token = claim["claim_token"]

    heartbeat = client.post(
        f"/api/tasks/{task['id']}/exploration/intents/{intent['id']}/heartbeat",
        json={"token": token},
    )
    assert heartbeat.status_code == 200, heartbeat.text

    settled = client.post(
        f"/api/tasks/{task['id']}/exploration/intents/{intent['id']}/settle",
        json={"token": token, "state": "done"},
    )
    assert settled.status_code == 200, settled.text
    assert settled.json()["state"] == "done"
    assert settled.json()["unclaim_token"] is None

    stale = client.post(
        f"/api/tasks/{task['id']}/exploration/intents/{intent['id']}/heartbeat",
        json={"token": token},
    )
    assert stale.status_code == 409