import pytest

from pentora.database import Database


@pytest.mark.parametrize("body", [{"ids": []}, {}])
def test_empty_asset_delete_returns_bad_request(client, body):
    response = client.request("DELETE", "/api/assets", json=body)
    assert response.status_code == 400
    assert response.json() == {"error": "ids required"}


def test_registration_with_missing_or_deleted_task_never_inserts_assets(client, database_dsn, artex_task):
    with Database(database_dsn).connect() as conn:
        conn.execute("UPDATE tasks SET deleted_at = now() WHERE id = %s", (int(artex_task["id"]),))

    for task_id in (int(artex_task["id"]), 2**63 - 1):
        response = client.post("/api/assets", json={
            "task_id": task_id,
            "assets": [{"type": "root_domain", "domain": "rejected.example.org"}],
        })
        assert response.status_code == 404
        assert response.json()["detail"] == "task not found"
    page = client.get("/api/assets", params={"dsl": "domain==rejected.example.org"}).json()
    assert page["total"] == 0


def test_registration_still_isolates_item_errors_in_a_valid_task(client, artex_task):
    response = client.post("/api/assets", json={
        "task_id": int(artex_task["id"]),
        "assets": [
            {"type": "root_domain", "domain": "first.example.org"},
            {"type": "root_domain", "domain": "bad.example.org", "company_id": 2**63 - 1},
            {"type": "root_domain", "domain": "third.example.org"},
        ],
    })
    assert response.status_code == 200, response.text
    assert [item["index"] for item in response.json()["results"]] == [0, 2]
    assert [item["index"] for item in response.json()["errors"]] == [1]
    page = client.get("/api/assets", params={"task_id": artex_task["id"]}).json()
    assert {asset["domain"] for asset in page["assets"]} == {"first.example.org", "third.example.org"}
