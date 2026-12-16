def test_system_metadata(client):
    system = client.get("/api/system")
    assert system.status_code == 200
    body = system.json()
    assert body["name"] == "PENTORA"
    assert body["migration"] >= 10
    assert set(body["counts"]) == {"tasks", "assets", "findings"}
    assert body["docs"] == "/docs"
