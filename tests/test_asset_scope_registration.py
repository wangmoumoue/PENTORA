import psycopg
from psycopg.rows import dict_row

from conftest import create_task
from pentora.graphs.asset.scope import MANUAL_TASK_SCOPE_REASON


def _task_scope_rows(dsn, task_id):
    with psycopg.connect(dsn, row_factory=dict_row) as conn:
        return conn.execute(
            """
            SELECT kind, domain, net::text AS net, value, source, reason
            FROM task_scope WHERE task_id = %s ORDER BY id
            """, (task_id,),
        ).fetchall()


def test_scope_request_creates_asset_and_task_scope_rule(client, database_dsn):
    task = create_task(client)
    response = client.post(
        f"/api/tasks/{task['id']}/assets", json={"scope": ["example.org"]},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "requested": 1,
        "assets_linked": 1,
        "assets_existing": 0,
        "scopes_added": 1,
        "scopes_existing": 0,
    }

    assets = client.get(f"/api/assets?task_id={task['id']}").json()["assets"]
    assert [(asset["type"], asset["domain"]) for asset in assets] == [("root_domain", "example.org")]
    assert assets[0]["task_source"] == "manual"
    assert assets[0]["task_source_summary"] == MANUAL_TASK_SCOPE_REASON

    rules = _task_scope_rows(database_dsn, task["id"])
    assert rules == [{
        "kind": "root_domain",
        "domain": "example.org",
        "net": None,
        "value": None,
        "source": "manual",
        "reason": MANUAL_TASK_SCOPE_REASON,
    }]

    checked = client.post(
        f"/api/tasks/{task['id']}/scope/check",
        json={"targets": ["example.org", "app.example.org"]},
    )
    assert checked.status_code == 200, checked.text
    assert checked.json()["allowed"] is True

    again = client.post(
        f"/api/tasks/{task['id']}/assets", json={"scope": ["example.org"]},
    )
    assert again.status_code == 200, again.text
    assert again.json() == {
        "requested": 1,
        "assets_linked": 0,
        "assets_existing": 1,
        "scopes_added": 0,
        "scopes_existing": 1,
    }


def test_scope_request_accepts_artex_scope_kinds(client, database_dsn):
    task = create_task(client)
    response = client.post(
        f"/api/tasks/{task['id']}/assets",
        json={"scope": [
            {"kind": "domain", "value": "Rules.Example"},
            {"kind": "ip", "value": "192.0.2.10"},
            {"kind": "cidr", "value": "198.51.100.0/24"},
            {"kind": "icp", "value": " ICP 12345678-1 "},
            {"kind": "keyword", "value": " Acme   Security "},
        ]},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {
        "requested": 5,
        "assets_linked": 2,
        "assets_existing": 0,
        "scopes_added": 5,
        "scopes_existing": 0,
    }

    rules = {row["kind"]: row for row in _task_scope_rows(database_dsn, task["id"])}
    assert set(rules) == {"root_domain", "ip", "cidr", "icp", "keyword"}
    assert rules["root_domain"]["domain"] == "rules.example"
    assert rules["ip"]["net"] == "192.0.2.10/32"
    assert rules["cidr"]["net"] == "198.51.100.0/24"
    assert rules["icp"]["value"] == "icp12345678-1"
    assert rules["keyword"]["value"] == "acme security"
    assert all(row["source"] == "manual" and row["reason"] == MANUAL_TASK_SCOPE_REASON for row in rules.values())
