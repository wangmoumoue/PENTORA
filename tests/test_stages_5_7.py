from conftest import create_task


def _started_task(client, targets=("localhost",)):
    task = create_task(client)
    assert client.post(f"/api/tasks/{task['id']}/control", json={"action": "start"}).status_code == 200
    assert client.post(
        f"/api/tasks/{task['id']}/targets/import", json={"targets": list(targets)},
    ).status_code == 200
    return task


def test_tool_rate_limit_returns_429(client, monkeypatch):
    task = _started_task(client)
    monkeypatch.setenv("PENTORA_TOOL_RATE_LIMIT", "1")
    first = client.post(
        f"/api/tasks/{task['id']}/tools/dns_lookup/run",
        json={"arguments": {"host": "localhost"}},
    )
    assert first.status_code == 200, first.text
    second = client.post(
        f"/api/tasks/{task['id']}/tools/dns_lookup/run",
        json={"arguments": {"host": "localhost"}},
    )
    assert second.status_code == 429, second.text
    assert second.json()["usage_id"] > 0
    usage = client.get(f"/api/tasks/{task['id']}/tool-usage").json()
    assert any(item["status"] == "rate_limited" for item in usage)
