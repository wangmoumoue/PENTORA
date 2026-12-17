"""资产图的服务边界、引用保护与事务回归。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from psycopg.types.json import Jsonb
from pydantic import ValidationError

from conftest import create_company
from pentora.governance.access import load_scope_rules
from pentora.graphs.asset.models import AssetWrite
from pentora.graphs.asset.service import AssetInUse, AssetService, InvalidAssetRequest
from pentora.graphs.asset.store import AssetNotFound, AssetStore


@pytest.fixture
def service(client):
    return AssetService(client.app.state.database)


def root(name, **fields):
    return {"type": "root_domain", "domain": name, **fields}


def membership(service, asset_id):
    with service.db.connect() as conn:
        row = conn.execute(
            """SELECT task_ids, ARRAY(SELECT task_id FROM task_asset_links
               WHERE asset_id = a.id ORDER BY task_id) AS links FROM assets a WHERE id = %s""",
            (asset_id,),
        ).fetchone()
    assert sorted(row["task_ids"]) == row["links"]
    return row["links"]


def test_validation_before_connect():
    service = AssetService(None)
    with pytest.raises(InvalidAssetRequest):
        service.delete({"ids": []})
    with pytest.raises(InvalidAssetRequest):
        service.list(dsl="port=invalid")
    with pytest.raises(ValidationError):
        service.detach(True, 1)
    with pytest.raises(ValidationError):
        service.ingest({"type": "endpoint"})
    with pytest.raises(ValidationError):
        service.attach(1, {"asset_ids": [2], "scope": ["example.org"]})


@pytest.mark.parametrize("item,expected", [
    ({"type": "subdomain", "domain": "host.asset-parity.org", "record_type": "A",
      "record_value": ["192.0.2.111,192.0.2.112", "192.0.2.111"]},
     {"root_domain": 1, "subdomain": 1, "ip": 2}),
    ({"type": "endpoint", "url": "https://host.asset-parity.net/orders", "method": "get"},
     {"root_domain": 1, "subdomain": 1, "endpoint": 1}),
])
def test_ingest_and_http_share_registration(client, service, artex_task, item, expected):
    first = artex_task["id"]
    second = client.post("/api/tasks", json={"goal": "second inventory"}).json()["id"]
    body = AssetWrite.model_validate(item)
    before = body.model_dump()
    row = service.ingest(body, task_id=first)
    assert body.model_dump() == before
    assert first in row["task_ids"]
    result = client.post("/api/assets", json={"assets": [item], "task_id": second}).json()
    assert result["errors"] is None and result["results"][0]["id"] == row["id"]
    assert service.counts(first) == service.counts(second) == expected
    assets = service.list(task_id=first)["assets"]
    assert {a["id"] for a in assets} == {a["id"] for a in service.list(task_id=second)["assets"]}
    for asset in assets:
        assert membership(service, asset["id"]) == [first, second]
    assert service.detach(first, row["id"]) == {"detached": row["id"]}
    assert membership(service, row["id"]) == [second]


def test_link_and_unlink_rollback(service, artex_task, monkeypatch):
    task = artex_task["id"]
    asset = service.ingest(root("link-rollback.org"))["id"]
    body = {"asset_ids": [asset], "source_summary": "manual"}

    def fail_after(func):
        def injected(*args, **kwargs):
            func(*args, **kwargs)
            raise RuntimeError("injected")
        return injected

    with monkeypatch.context() as patch:
        patch.setattr(AssetStore, "link_task", fail_after(AssetStore.link_task))
        with pytest.raises(RuntimeError, match="injected"):
            service.attach(task, body)
        with pytest.raises(RuntimeError, match="injected"):
            service.ingest({"type": "service", "url": "https://host.rollback-entry.org"}, task_id=task)
    assert membership(service, asset) == []
    assert service.list(dsl="root_domain==rollback-entry.org")["total"] == 0
    service.attach(task, body)
    monkeypatch.setattr(AssetStore, "unlink_task", fail_after(AssetStore.unlink_task))
    with pytest.raises(RuntimeError, match="injected"):
        service.detach(task, asset)
    assert membership(service, asset) == [task]


def test_concurrent_repeated_links(service, artex_task):
    task = artex_task["id"]
    asset = service.ingest(root("repeat-link.org"))["id"]
    barrier = Barrier(4, timeout=5)

    def attach(_):
        barrier.wait()
        return service.attach(task, {"asset_ids": [asset, asset], "source_summary": "repeat"})

    with ThreadPoolExecutor(4) as pool:
        results = list(pool.map(attach, range(4)))
    assert sum(row["attached"] for row in results) == 1
    assert membership(service, asset) == [task]
    service.detach(task, asset)
    with pytest.raises(AssetNotFound):
        service.detach(task, asset)
    assert membership(service, asset) == []
    assert service.delete({"ids": [asset]}) == {"deleted": 1}


def test_protect_soft_deleted_task_and_company_batch(client, service, artex_task):
    task = artex_task["id"]
    company = create_company(client)["id"]
    protected = service.ingest(root("linked-history.net", company_id=company), task_id=task)["id"]
    free = service.ingest(root("unlinked-history.net", company_id=company))["id"]
    assert service.list(task_id=task, company_id=company)["total"] == 1
    page = client.get("/api/assets", params={"task_id": task, "company_id": company}).json()
    assert [row["id"] for row in page["assets"]] == [protected]
    assert client.request("DELETE", "/api/assets", json={"ids": [protected]}).status_code == 409
    assert client.delete(f"/api/tasks/{task}").status_code == 204
    assert client.get("/api/assets/counts", params={"task_id": task}).status_code == 404
    with pytest.raises(AssetNotFound):
        service.detach(task, protected)
    with pytest.raises(AssetNotFound):
        service.ingest(root("rejected-history.net"), task_id=task)
    assert service.list(dsl="domain==rejected-history.net")["total"] == 0
    assert client.request("DELETE", "/api/assets", json={"ids": [free, protected]}).status_code == 409
    assert client.delete(f"/api/companies/{company}?delete_assets=true").status_code == 409
    assert client.get(f"/api/companies/{company}").status_code == 200
    assert service.list(company_id=company)["total"] == 2
    assert membership(service, protected) == [task]
    assert client.request("DELETE", "/api/assets", json={"ids": [free]}).json() == {"deleted": 1}


@pytest.mark.parametrize("as_text", [False, True])
def test_protect_finding_without_anchor(service, artex_task, as_text):
    asset = service.ingest(root(f"evidence-{int(as_text)}.org"))["id"]
    ids = [str(asset) if as_text else asset]
    with service.db.connect() as conn:
        finding = conn.execute(
            "INSERT INTO findings(task_id,asset_ids,evidence) VALUES (%s,%s,'fixture') RETURNING id",
            (artex_task["id"], Jsonb(ids)),
        ).fetchone()["id"]
    with pytest.raises(AssetInUse):
        service.delete({"ids": [asset]})
    with service.db.connect() as conn:
        assert conn.execute("SELECT asset_ids, evidence FROM findings WHERE id=%s", (finding,)).fetchone() == {
            "asset_ids": ids, "evidence": "fixture",
        }
    assert membership(service, asset) == []


def test_inventory_and_approval_never_grant_scope(client, service, artex_task):
    task = artex_task["id"]
    url = f"/api/tasks/{task}"
    domain = "inventory-permission.org"
    company = create_company(client)["id"]
    asset = service.ingest(root(domain), task_id=task)["id"]
    service.attach(task, {"scope": [domain]})
    response = client.post(f"/api/companies/{company}/scope", json={"scope": [domain]})
    assert response.status_code == 200, response.text
    client.post("/api/companies/reattribute").raise_for_status()
    assert service.list(task_id=task)["assets"][0]["company_id"] == company
    path = f"{url}/assets/{asset}"
    assert client.post(path + "/approvals", json={"decision": "approved", "reason": "manual"}).status_code == 201
    with service.db.connect() as conn:
        assert load_scope_rules(conn, task) == []
    assert not client.get(path + "/scope-review").json()["matches_declared_scope"]
    assert not client.post(url + "/scope/check", json={"targets": [domain]}).json()["allowed"]
    assert client.post(url + "/start").status_code == 403
    client.post(url + "/scope", json={"kind": "root_domain", "value": domain}).raise_for_status()
    assert client.get(path + "/scope-review").json()["matches_declared_scope"]
    assert client.delete(path).status_code == 200
    assert membership(service, asset) == []
    assert client.request("DELETE", "/api/assets", json={"ids": [asset]}).status_code == 409
    assert client.get(path + "/approvals").json()[0]["decision"] == "approved"
    assert client.post(url + "/scope/check", json={"targets": [domain]}).json()["allowed"]


def test_batch_failure_rolls_back_derived_ips(service, artex_task):
    task = artex_task["id"]
    batch = service.register({"task_id": task, "assets": [
        {"type": "subdomain", "domain": "bad.fail-derived.org", "record_type": "A",
         "record_value": ["192.0.2.177"], "company_id": 2**63 - 1},
        root("good-batch.org"),
    ]})
    assert [item["index"] for item in batch["errors"]] == [0]
    assert [item["index"] for item in batch["results"]] == [1]
    assert service.counts(task) == {"root_domain": 1}
    assert service.list(dsl="ip==192.0.2.177")["total"] == 0


def test_store_uses_caller_transaction(service, artex_task):
    task = artex_task["id"]
    body = AssetWrite(type="service", url="https://host.store-transaction.net")
    with service.db.connect() as conn:
        first = AssetStore.register(conn, body, company_id=None, company_source="explicit", task_id=task)
        second = AssetStore.ingest(conn, body, task_id=task)
        assert first["id"] == second["id"]
        assert first["task_ids"] == second["task_ids"] == [task]
        assert AssetStore.counts(conn, task) == {"root_domain": 1, "subdomain": 1, "service": 1}
        conn.rollback()
    assert service.list(dsl="root_domain==store-transaction.net")["total"] == 0
    assert service.counts(task) == {}


def test_delete_racing_attach(service, artex_task):
    task = artex_task["id"]
    asset = service.ingest(root("race-attach.org"))["id"]
    barrier = Barrier(2, timeout=5)

    def attach():
        barrier.wait()
        try:
            service.attach(task, {"asset_ids": [asset], "source_summary": "race"})
            return True
        except AssetNotFound:
            return False

    def delete():
        barrier.wait()
        try:
            return service.delete({"ids": [asset]})["deleted"] == 1
        except AssetInUse:
            return False

    with ThreadPoolExecutor(2) as pool:
        linked, deleted = pool.submit(attach), pool.submit(delete)
        assert linked.result(timeout=10) != deleted.result(timeout=10)
    if linked.result():
        assert membership(service, asset) == [task]
    else:
        assert service.list(dsl="domain==race-attach.org")["total"] == 0
        assert service.counts(task) == {}
