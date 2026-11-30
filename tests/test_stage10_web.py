import re

from conftest import create_task


def test_vue_shell_and_system_are_served(client):
    root = client.get("/", follow_redirects=True)
    assert root.status_code == 200
    assert "PENTORA" in root.text
    assert 'id="app"' in root.text
    assets = re.findall(r"/ui/assets/[^\"']+", root.text)
    assert any(path.endswith(".js") for path in assets)
    assert any(path.endswith(".css") for path in assets)
    for path in assets:
        assert client.get(path).status_code == 200

    system = client.get("/api/system")
    assert system.status_code == 200
    body = system.json()
    assert body["name"] == "PENTORA"
    assert body["migration"] >= 10
    assert body["counts"]["tools"] >= 8
    assert "ui" in body


def test_task_dashboard_asset_graph_and_timeline(client):
    task = create_task(client)
    assert client.post(f"/api/tasks/{task['id']}/control", json={"action": "start"}).status_code == 200
    asset = client.post(
        "/api/assets", json={"type": "url", "identifier": "http://127.0.0.1:18080/"},
    ).json()
    client.put(f"/api/tasks/{task['id']}/assets/{asset['id']}", json={"source_summary": "web"})

    dashboard = client.get(f"/api/tasks/{task['id']}/dashboard").json()
    assert dashboard["task"]["id"] == task["id"]
    assert dashboard["asset_counts"]["url"] == 1
    assert "intent_counts" in dashboard
    assert "events" in dashboard

    graph = client.get(f"/api/tasks/{task['id']}/asset-graph").json()
    assert [item["id"] for item in graph["assets"]] == [asset["id"]]

    relations = client.get("/api/asset-relations").json()
    assert isinstance(relations, list)
    timeline = client.get(f"/api/tasks/{task['id']}/timeline").json()
    assert isinstance(timeline, list)
