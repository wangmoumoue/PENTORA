from conftest import create_task


def test_internal_graph_tools_share_assets_and_facts(client):
    task = create_task(client)
    inserted = client.post(
        f"/api/tasks/{task['id']}/tools/insert_assets/run",
        json={"arguments": {"assets": [
            {"type": "ip", "identifier": "192.0.2.50", "description": "agent observation"},
            {"type": "url", "identifier": "http://127.0.0.1:18080/", "description": "agent URL"},
        ]}},
    )
    assert inserted.status_code == 200, inserted.text
    asset_ids = inserted.json()["result"]["asset_ids"]
    assert len(asset_ids) == 2

    listed = client.post(
        f"/api/tasks/{task['id']}/tools/list_assets/run",
        json={"arguments": {"limit": 20}},
    )
    assert listed.status_code == 200, listed.text
    assert {row["id"] for row in listed.json()["result"]["assets"]} >= set(asset_ids)

    fact = client.post(
        f"/api/tasks/{task['id']}/tools/record_fact/run",
        json={"arguments": {
            "summary": "Agent shared observation",
            "detail": "internal tool test",
            "asset_ids": [asset_ids[0]],
            "payload": {"source": "worker"},
        }},
    )
    assert fact.status_code == 200, fact.text
    fact_id = fact.json()["result"]["fact_node_id"]
    assert fact_id > 0

    facts = client.post(
        f"/api/tasks/{task['id']}/tools/list_facts/run",
        json={"arguments": {"limit": 20}},
    )
    assert facts.status_code == 200, facts.text
    assert any(item["id"] == fact_id for item in facts.json()["result"]["facts"])
    graph = client.get(f"/api/tasks/{task['id']}/exploration/graph").json()
    node = next(node for node in graph["nodes"] if node["id"] == fact_id)
    assert node["kind"] == "fact"
    assert node["payload"]["source"] == "worker"
