from conftest import create_company
from pentora.database import Database


def test_open_ports_validation_and_existing_bad_data_recovery(client, database_dsn):
    ip = "192.0.2.72"
    invalid = client.post("/api/assets", json={"assets": [
        {"type": "ip", "ip": ip, "open_ports": [{"port": "invalid"}]},
    ]})
    assert invalid.status_code == 200
    assert invalid.json()["results"] is None
    assert invalid.json()["errors"][0]["index"] == 0
    assert client.get("/api/assets", params={"dsl": f"ip=={ip}"}).json()["total"] == 0

    with Database(database_dsn).connect() as conn:
        asset_id = conn.execute(
            """INSERT INTO assets(type, ip, open_ports)
               VALUES ('ip', %s, ARRAY['{"port":"invalid"}'::jsonb, '{"port":"22"}'::jsonb])
               RETURNING id""",
            (ip,),
        ).fetchone()["id"]
    updated = client.post("/api/assets", json={"assets": [
        {"type": "ip", "ip": ip, "open_ports": [{"port": 22, "service": "ssh"}, {"port": 443}]},
    ]})
    assert updated.json()["errors"] is None, updated.text
    assert updated.json()["results"][0]["id"] == asset_id
    row = client.get("/api/assets", params={"dsl": f"ip=={ip}"}).json()["assets"][0]
    assert row["open_ports"] == [{"port": 22, "service": "ssh"}, {"port": 443, "service": ""}]


def test_service_auth_merges_by_json_text(client, database_dsn):
    url = "https://auth-merge.example.org"
    for weight in (1, 1.0, 1):
        result = client.post("/api/assets", json={"assets": [
            {"type": "service", "url": url, "auth": [{"weight": weight}]},
        ]})
        assert result.json()["errors"] is None, result.text
    row = client.get("/api/assets", params={"dsl": f"url=={url}"}).json()["assets"][0]
    assert "auth" not in row
    with Database(database_dsn).connect() as conn:
        row = conn.execute("SELECT auth FROM assets WHERE id=%s", (row["id"],)).fetchone()
    assert len(row["auth"]) == 2
    assert {type(entry["weight"]) for entry in row["auth"]} == {int, float}


def test_related_domains_resolve_company_independently(client, database_dsn):
    company_id = create_company(client)["id"]
    with Database(database_dsn).connect() as conn:
        conn.execute(
            """
            INSERT INTO company_scope(company_id, kind, net, raw)
            VALUES (%s, 'ip', '192.0.2.95/32', '192.0.2.95')
            """, (company_id,),
        )
    registered = client.post("/api/assets", json={"assets": [
        {"type": "service", "url": "https://inventory-owner.example.net", "service_ip": "192.0.2.95"},
    ]})
    assert registered.json()["errors"] is None, registered.text
    assets = client.get("/api/assets", params={"dsl": "root_domain==example.net"}).json()["assets"]
    assert {asset["type"]: asset.get("company_id") for asset in assets} == {
        "service": company_id, "root_domain": None, "subdomain": None,
    }


def test_operator_scope_writes_are_approved_and_batch_scope_is_not(client, database_dsn, artex_task):
    task_id = artex_task["id"]
    assert client.post(f"/api/tasks/{task_id}/scope", json={
        "kind": "root_domain", "value": "operator.example.org",
    }).status_code == 422
    response = client.post(
        f"/api/tasks/{task_id}/scope",
        json={"kind": "root_domain", "value": "example.org", "reason": "operator decision"},
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["task_id"] == int(task_id)
    assert body["kind"] == "root_domain"
    assert body["domain"] == "example.org"
    assert body["source"] == "manual"
    assert body["reason"] == "operator decision"
    assert body["approved_by_operator"] is True

    listed = client.get(f"/api/tasks/{task_id}/scope")
    assert listed.status_code == 200, listed.text
    assert [rule["domain"] for rule in listed.json()["scope"]] == ["example.org"]

    checked = client.post(
        f"/api/tasks/{task_id}/scope/check", json={"targets": ["app.operator.example.org"]},
    )
    assert checked.status_code == 200, checked.text
    assert checked.json()["targets"][0]["allowed"] is True

    batch = client.post(
        f"/api/tasks/{task_id}/assets", json={"scope": ["batch.example.net"]},
    )
    assert batch.status_code == 200, batch.text
    assert batch.json()["scopes_added"] == 1

    with Database(database_dsn).connect() as conn:
        rules = {
            row["domain"]: row for row in conn.execute(
                "SELECT domain, source, approved_by_operator FROM task_scope WHERE task_id = %s",
                (task_id,),
            )
        }
    assert rules["example.org"]["approved_by_operator"] is True
    assert rules["batch.example.net"]["approved_by_operator"] is False

    batch_check = client.post(
        f"/api/tasks/{task_id}/scope/check", json={"targets": ["batch.example.net"]},
    )
    assert batch_check.json()["targets"][0]["allowed"] is False


def test_company_scope_add_reset_and_approval(client, database_dsn):
    company_id = create_company(client)["id"]
    scope_url = f"/api/companies/{company_id}/scope"

    added = client.post(scope_url, json={
        "scope": [
            {"kind": "domain", "value": "company.example.org"},
            "192.0.2.0/24",
            "Acme Security",
        ],
        "reason": "operator decision",
    })
    assert added.status_code == 200, added.text
    assert added.json() == {"added": 3, "skipped": 0, "invalid": 0}

    with Database(database_dsn).connect() as conn:
        rows = conn.execute(
            "SELECT kind, domain, net::text AS net, value, raw, reason, approved_by_operator "
            "FROM company_scope WHERE company_id = %s ORDER BY id",
            (company_id,),
        ).fetchall()
    assert {row["kind"] for row in rows} == {"domain", "cidr", "keyword"}
    assert all(row["approved_by_operator"] for row in rows)
    assert all(row["reason"] == "operator decision" for row in rows)
    by_kind = {row["kind"]: row for row in rows}
    assert by_kind["domain"]["domain"] == "company.example.org"
    assert by_kind["cidr"]["net"] == "192.0.2.0/24"
    assert by_kind["keyword"]["value"] == "acme security"

    duplicate = client.post(scope_url, json={
        "scope": [{"kind": "domain", "value": "company.example.org"}],
    })
    assert duplicate.json() == {"added": 0, "skipped": 1, "invalid": 0}

    replaced = client.post(scope_url, json={
        "scope": [{"kind": "ip", "value": "198.51.100.7"}],
        "reason": "replace inventory",
        "reset": True,
    })
    assert replaced.status_code == 200, replaced.text
    assert replaced.json() == {"added": 1, "skipped": 0, "invalid": 0}
    with Database(database_dsn).connect() as conn:
        rows = conn.execute(
            "SELECT kind, net::text AS net, approved_by_operator FROM company_scope WHERE company_id = %s",
            (company_id,),
        ).fetchall()
    assert rows == [{"kind": "ip", "net": "198.51.100.7/32", "approved_by_operator": True}]


def test_task_scope_supports_artex_kinds_and_company_egress(client, database_dsn, artex_task):
    task_id = artex_task["id"]
    company = create_company(client, name="Egress Review Co")
    company_id = company["id"]
    added = client.post(f"/api/companies/{company_id}/scope", json={
        "scope": [{"kind": "domain", "value": "egress.example.org"}],
        "reason": "operator",
    })
    assert added.status_code == 200, added.text

    for kind, value, expected in (
        ("ip", "198.51.100.7", {"kind": "ip", "net": "198.51.100.7/32"}),
        ("cidr", "10.10.0.0/16", {"kind": "cidr", "net": "10.10.0.0/16"}),
        ("icp", " ICP 12345678-1 ", {"kind": "icp", "value": "icp12345678-1"}),
        ("keyword", " Acme   Security ", {"kind": "keyword", "value": "acme security"}),
        ("company", str(company_id), {"kind": "company", "company_id": company_id}),
    ):
        response = client.post(
            f"/api/tasks/{task_id}/scope", json={"kind": kind, "value": value},
        )
        assert response.status_code == 200, response.text
        body = response.json()
        for key, want in expected.items():
            assert body[key] == want, (kind, body)
        assert body["approved_by_operator"] is True

    with Database(database_dsn).connect() as conn:
        egress = conn.execute(
            "SELECT kind, value, company_id FROM task_scope_egress WHERE task_id = %s ORDER BY kind, value",
            (task_id,),
        ).fetchall()
    assert egress == [{"kind": "domain", "value": "egress.example.org", "company_id": company_id}]


def test_target_import_marks_manual_rules_approved(client, database_dsn, artex_task):
    task_id = artex_task["id"]
    assert client.post(f"/api/tasks/{task_id}/targets/import", json={
        "targets": ["rollback.example.net", "https://url.example.net/app"],
    }).status_code == 422
    imported = client.post(
        f"/api/tasks/{task_id}/targets/import",
        json={"targets": ["imported.example.net", "10.20.0.0/24", "url.example.net"]},
    )
    assert imported.status_code == 200, imported.text
    assert imported.json()["count"] == 3

    with Database(database_dsn).connect() as conn:
        rows = conn.execute(
            "SELECT kind, domain, net::text AS net, approved_by_operator "
            "FROM task_scope WHERE task_id = %s ORDER BY id",
            (task_id,),
        ).fetchall()
    assert {row["kind"] for row in rows} == {"cidr", "subdomain"}
    assert len(rows) == 3
    assert all(row["approved_by_operator"] for row in rows)

    checked = client.post(
        f"/api/tasks/{task_id}/scope/check",
        json={"targets": ["imported.example.net", "10.20.0.9", "https://url.example.net/app"]},
    )
    assert checked.json()["allowed"] is True


def test_operator_task_scope_promotes_an_existing_batch_rule(client, database_dsn, artex_task):
    task_id = artex_task["id"]
    batch = client.post(f"/api/tasks/{task_id}/assets", json={"scope": ["promotion.test"]})
    assert batch.status_code == 200, batch.text

    with Database(database_dsn).connect() as conn:
        before = conn.execute(
            "SELECT id, approved_by_operator FROM task_scope WHERE task_id = %s",
            (task_id,),
        ).fetchone()
    assert before["approved_by_operator"] is False

    approved = client.post(
        f"/api/tasks/{task_id}/scope",
        json={"kind": "root_domain", "value": "promotion.test", "reason": "operator"},
    )
    assert approved.status_code == 200, approved.text
    assert approved.json()["id"] == before["id"]
    assert approved.json()["approved_by_operator"] is True

    with Database(database_dsn).connect() as conn:
        after = conn.execute(
            "SELECT id, source, approved_by_operator FROM task_scope WHERE task_id = %s",
            (task_id,),
        ).fetchone()
    assert after == {"id": before["id"], "source": "manual", "approved_by_operator": True}


def test_operator_company_scope_authorizes_a_linked_task(client):
    company_id = create_company(client)["id"]
    added = client.post(f"/api/companies/{company_id}/scope", json={
        "scope": [{"kind": "domain", "value": "linked.example.org"}],
        "reason": "operator",
    })
    assert added.status_code == 200, added.text

    task = client.post("/api/tasks", json={
        "goal": "company-linked scope review",
        "company_id": company_id,
    })
    assert task.status_code == 201, task.text
    checked = client.post(
        f"/api/tasks/{task.json()['id']}/scope/check",
        json={"targets": ["api.linked.example.org"]},
    )
    assert checked.status_code == 200, checked.text
    assert checked.json()["allowed"] is True
