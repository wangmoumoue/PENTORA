from conftest import create_company, create_task


def test_cidr_and_url_are_first_class_assets(client):
    cidr = client.post(
        "/api/assets", json={"type": "cidr", "identifier": "10.20.0.0/24", "description": "lab subnet"},
    )
    assert cidr.status_code == 200, cidr.text
    assert cidr.json()["c_segment"] == "10.20.0.0/24"
    duplicate = client.post("/api/assets", json={"type": "cidr", "identifier": "10.20.0.0/24"})
    assert duplicate.status_code == 200
    assert duplicate.json()["id"] == cidr.json()["id"]

    url = client.post(
        "/api/assets",
        json={"type": "url", "identifier": "HTTPS://Example.Test:443/login?x=1#fragment"},
    )
    assert url.status_code == 200, url.text
    body = url.json()
    assert body["url"] == "https://example.test/login?x=1"
    assert body["identifier"] == "https://example.test/login?x=1"
    duplicate = client.post(
        "/api/assets", json={"type": "url", "identifier": "https://example.test/login?x=1"},
    )
    assert duplicate.status_code == 200
    assert duplicate.json()["id"] == body["id"]

    invalid = client.post("/api/assets", json={"type": "cidr", "identifier": "10.20.0.5/24"})
    assert invalid.status_code == 422


def test_company_scope_assigns_assets_automatically(client):
    company = create_company(client)
    client.post(
        f"/api/companies/{company['id']}/scope",
        json={"kind": "domain", "value": "example.test", "reason": "authorized"},
    )
    client.post(
        f"/api/companies/{company['id']}/scope",
        json={"kind": "cidr", "value": "10.77.0.0/16", "reason": "authorized"},
    )

    subdomain = client.post("/api/assets", json={"type": "subdomain", "identifier": "api.example.test"})
    assert subdomain.status_code == 200, subdomain.text
    assert subdomain.json()["company_id"] == company["id"]
    assert subdomain.json()["company_source"] == "scope"
    assert subdomain.json()["root_domain"] == "example.test"
    roots = client.get("/api/assets?type=root_domain").json()
    assert any(asset["identifier"] == "example.test" for asset in roots)

    url = client.post("/api/assets", json={"type": "url", "identifier": "https://api.example.test/"})
    assert url.status_code == 200
    assert url.json()["company_id"] == company["id"]

    address = client.post("/api/assets", json={"type": "ip", "identifier": "10.77.3.4"})
    assert address.status_code == 200
    assert address.json()["company_id"] == company["id"]
    assert address.json()["c_segment"] == "10.77.3.0/24"

    subnet = client.post("/api/assets", json={"type": "cidr", "identifier": "10.77.3.0/24"})
    assert subnet.status_code == 200
    assert subnet.json()["company_id"] == company["id"]

    updated = client.put(
        f"/api/assets/{subdomain.json()['id']}",
        json={"type": "subdomain", "identifier": "api.example.test", "description": "kept owner"},
    )
    assert updated.status_code == 200, updated.text
    assert updated.json()["company_id"] == company["id"]


def test_task_asset_link_records_discovery_node(client):
    task = create_task(client)
    asset = client.post("/api/assets", json={"type": "domain", "identifier": "linked.example.test"})
    assert asset.status_code == 422  # 'domain' is a scope kind, not an asset type
    asset = client.post("/api/assets", json={"type": "root_domain", "identifier": "linked.example.test"})
    assert asset.status_code == 200
    node = client.post(
        f"/api/tasks/{task['id']}/exploration/nodes",
        json={"kind": "fact", "state": "confirmed", "summary": "asset discovered"},
    )
    assert node.status_code == 201
    response = client.put(
        f"/api/tasks/{task['id']}/assets/{asset.json()['id']}",
        json={"source_summary": "found by lab inventory", "source_node_id": node.json()["id"]},
    )
    assert response.status_code == 200, response.text
    assert response.json()["source"] == "discovery"
    assert response.json()["source_node_id"] == node.json()["id"]

    listed = client.get(f"/api/tasks/{task['id']}/assets").json()
    assert listed[0]["source"] == "discovery"
    assert listed[0]["source_node_id"] == node.json()["id"]

    other = create_task(client)
    other_node = client.post(
        f"/api/tasks/{other['id']}/exploration/nodes",
        json={"kind": "fact", "state": "confirmed", "summary": "other task fact"},
    ).json()
    rejected = client.put(
        f"/api/tasks/{task['id']}/assets/{asset.json()['id']}",
        json={"source_summary": "cross task", "source_node_id": other_node["id"]},
    )
    assert rejected.status_code == 404


def test_asset_relations(client):
    root = client.post("/api/assets", json={"type": "root_domain", "identifier": "relation.test"}).json()
    sub = client.post("/api/assets", json={"type": "subdomain", "identifier": "www.relation.test"}).json()
    response = client.post(
        f"/api/assets/{root['id']}/relations",
        json={"target_asset_id": sub["id"], "relation": "contains"},
    )
    assert response.status_code == 200, response.text
    relations = client.get(f"/api/assets/{root['id']}/relations").json()
    assert relations[0]["relation"] == "contains"

def test_scope_review_supports_cidr_and_url_assets(client):
    task = create_task(client)
    cidr = client.post("/api/assets", json={"type": "cidr", "identifier": "10.90.0.0/24"}).json()
    url = client.post(
        "/api/assets", json={"type": "url", "identifier": "https://scope.example.test/app"},
    ).json()
    for asset in (cidr, url):
        assert client.put(
            f"/api/tasks/{task['id']}/assets/{asset['id']}",
            json={"source_summary": "scope review"},
        ).status_code == 200
    client.post(
        f"/api/tasks/{task['id']}/scope",
        json={"kind": "cidr", "value": "10.90.0.0/24"},
    )
    client.post(
        f"/api/tasks/{task['id']}/scope",
        json={"kind": "url", "value": "https://scope.example.test/app"},
    )
    cidr_review = client.get(
        f"/api/tasks/{task['id']}/assets/{cidr['id']}/scope-review",
    ).json()
    assert cidr_review["matches_declared_scope"] is True
    url_review = client.get(
        f"/api/tasks/{task['id']}/assets/{url['id']}/scope-review",
    ).json()
    assert url_review["matches_declared_scope"] is True