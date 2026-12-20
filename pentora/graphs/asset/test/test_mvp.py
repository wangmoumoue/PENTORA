"""资产图冻结前的数据库边界回归。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Barrier

import pytest
from psycopg import errors

from conftest import create_company
from pentora.graphs.asset.service import AssetService
from pentora.graphs.asset.store import AssetStore
from pentora.tasks.models import TaskStatus


def root(domain):
    return {"type": "root_domain", "domain": domain}


@pytest.mark.parametrize("status", ["completed", "failed", "stopped", "timeout"])
@pytest.mark.usefixtures("simulated_executor")
def test_terminal(client, status):
    name = f"freeze-{status}.org"
    rule = {"kind": "root_domain", "value": name}
    task = client.post("/api/tasks", json={
        "goal": "fixture", "scope": [rule], "timeout_seconds": 1 if status == "timeout" else 60,
    }).json()["id"]
    url = f"/api/tasks/{task}"
    body = {"task_id": task, "assets": [root(name), root("other-" + name)]}
    aid, free = [r["id"] for r in client.post("/api/assets", json=body).json()["results"]]
    goal = client.post(url + "/goals", json={"text": "fixture"}).json()["id"]
    client.delete(url + f"/assets/{aid}").raise_for_status()
    nodes = url + "/exploration/nodes"
    fact = {"kind": "fact", "state": "confirmed", "anchor_asset_ids": [aid]}
    node = nodes + "/" + str(client.post(nodes, json=fact).json()["id"])
    client.post(url + "/start").raise_for_status()
    rt = client.app.state.tasks.manager.active_runtime
    if status == "stopped":
        client.post(url + "/stop", json={"reason": "budget"}).raise_for_status()
    elif status != "timeout":
        rt.control.finish(TaskStatus(status))
    rt.observer.join(5)
    assert client.get(url).json()["status"] == status
    for response in [
        client.delete(url + f"/assets/{free}"),
        client.post(url + "/assets", json={"asset_ids": [aid], "source_summary": "test"}),
        client.post("/api/assets", json=body),
        client.post(nodes, json=fact),
        client.patch(node, json={"payload": {"summary": "change"}}),
        client.delete(node + f"/anchors/{aid}"),
        client.delete(node),
        client.delete(url + f"/goals/{goal}"),
        client.post(url + f"/assets/{free}/approvals", json={"decision": "approved", "reason": "fixture"}),
        client.request("DELETE", "/api/assets", json={"ids": [aid]}),
        client.post(url + "/scope", json=rule),
        client.post(url + "/targets/import", json={"targets": [name]}),
        client.request("DELETE", "/api/assets", json={"ids": [free]}),
    ]:
        assert response.status_code == 409, (response.url, response.text)
    assert len(client.get(node + "/anchors").json()) == 1
    assert client.get("/api/assets", params={"task_id": task}).json()["total"] == 1
    summary = client.get(url + "/coverage").json()
    assert summary["tested"] == 1
    assert summary["metric"] == "fact_anchor_ratio"
    assert summary["completeness"]["complete"] is (status == "completed")
    assert summary["completeness"]["state"] == ("complete" if status == "completed" else status)


def test_redaction(client, artex_task):
    token = "fixtureNeverEcho"
    task = artex_task["id"]
    path = f"/api/tasks/{task}"
    asset = {"type": "service", "url": "https://safe.fixture.org/path?q=" + token,
             "auth": [{"key": token}], "extra": {"value": token}, "page_title": token}
    client.post(path + "/scope", json={"kind": "subdomain", "value": "safe.fixture.org"}).raise_for_status()
    endpoint = {"type": "endpoint", "url": asset["url"], "method": "GET",
                "params": [{"name": "q", "location": "query", "value": token}]}
    result = client.post("/api/assets", json={"task_id": task, "assets": [asset, endpoint]}).json()
    assert result["errors"] is None
    ids = [row["id"] for row in result["results"]]
    client.post(path + "/exploration/nodes", json={
        "kind": "intent", "state": "open", "anchor_asset_ids": ids,
    }).raise_for_status()
    for response in [client.get("/api/assets", params={"task_id": task})] + [
        client.get(path + suffix) for suffix in (
            "/coverage-graph", "/intent-assets", "/exploration/graph", "/exploration/coverage",
            f"/assets/{ids[0]}/scope-review",
        )
    ]:
        assert response.status_code == 200
        assert "safe.fixture.org/path" in response.text, response.url
        assert token not in response.text
    for response, status in [
        (client.get("/api/assets", params={"dsl": "port=" + token}), 400),
        (client.post("/api/assets", json={"assets": [token]}), 422),
        (client.post("/api/assets", json={"assets": [dict(asset, company_id=2**63-1)]}), 200),
    ]:
        assert response.status_code == status
        assert token not in response.text and "fkey" not in response.text


def test_company(client):
    company = create_company(client)["id"]
    url = f"/api/companies/{company}"
    domain = "freezecorp.org"
    client.post(url + "/scope", json={"scope": [domain]}).raise_for_status()
    service = AssetService(client.app.state.database)
    row = service.ingest(root(domain))
    assert row["company_id"] == company
    assert client.delete(url + "?delete_assets=true").status_code == 409
    scope = client.get(url + "/scope").json()
    client.delete(url + "/scope/" + str(scope[0]["id"])).raise_for_status()
    assert service.list(company_id=company)["total"] == 0
    client.delete(url + "?delete_assets=true").raise_for_status()
    assert service.list(dsl="domain==" + domain)["total"] == 1


def test_exact_scope(client, artex_task):
    path = f"/api/tasks/{artex_task['id']}"
    for kind, value in [("root_domain", "a.fixture.org"), ("ip", "192.0.2.0/24"),
                        ("cidr", "192.0.2.1/24"), ("subdomain", "*.fixture.org")]:
        rule = {"kind": kind, "value": value}
        assert client.post(path + "/scope", json=rule).status_code == 422
        assert client.post("/api/tasks", json={"goal": "scope", "scope": [rule]}).status_code == 422
    client.post(path + "/assets", json={"scope": ["a.fixture.org"]}).raise_for_status()
    with client.app.state.database.connect() as conn:
        candidate = conn.execute("SELECT kind, approved_by_operator FROM task_scope WHERE task_id=%s",
                                 (artex_task["id"],)).fetchone()
    assert candidate == {"kind": "subdomain", "approved_by_operator": False}
    client.post(path + "/targets/import", json={"targets": ["a.fixture.org"]}).raise_for_status()
    for name in ("b.fixture.org", "x.a.fixture.org"):
        assert not client.post(path + "/scope/check", json={"targets": [name]}).json()["allowed"]


def test_batch(client):
    service = AssetService(client.app.state.database)
    good = {"type": "service", "url": "https://[2001:db8::123]/"}
    items = [dict(good, url=u) for u in ("relative", "https://a.org:0", "https://user:x@a.org")]
    items += [{"type": "subdomain", "domain": "x.fixture.org", "record_type": "A",
               "record_value": ["2001:db8::456"]}, good,
              dict(good, extra={"nested": [{"key": "bad\x00"}]}), root("valid-sibling.org")]
    result = service.register({"assets": items})
    assert [r["index"] for r in result["errors"]] == [0, 1, 2, 3, 5]
    assert [r["index"] for r in result["results"]] == [4, 6]
    row = service.ingest(good)
    assert str(row["ip"]) == "2001:db8::123" and not row["root_domain"]


@pytest.mark.parametrize("derived", [False, True])
def test_reverse(client, monkeypatch, derived):
    service = AssetService(client.app.state.database)
    items = [root("order-a.org"), root("order-b.org")]
    if derived:
        items = [{"type": "subdomain", "domain": f"{label}.derived-freeze.org",
                  "record_type": "A", "record_value": ips} for label, ips in (
                      ("a", ["192.0.2.222", "192.0.2.223"]), ("b", ["192.0.2.223", "192.0.2.222"]),
                  )]
    gate = Barrier(2, timeout=5)

    def write(batch):
        gate.wait()
        return [r["id"] for r in service.register({"assets": batch})["results"]]

    with ThreadPoolExecutor(2) as pool:
        first, second = pool.map(write, [items, items[::-1]])
    assert first == second[::-1] and len(set(first)) == 2
    original = AssetStore.ingest
    calls = []

    def injected(conn, asset, **kwargs):
        calls.append(asset.domain)
        if len(calls) == 2:
            raise errors.DeadlockDetected()
        return original(conn, asset, **kwargs)

    monkeypatch.setattr(AssetStore, "ingest", staticmethod(injected))
    result = service.register({"assets": items[::-1]})
    assert calls == [item["domain"] for item in items] * 2
    assert [r["id"] for r in result["results"]] == second


def test_snapshot(client):
    db = client.app.state.database
    name = "snapshot-freeze.org"

    @contextmanager
    def connect():
        with db.connect() as conn:
            class Proxy:
                def execute(self, query, args=None):
                    result = conn.execute(query, args)
                    if query.startswith("SELECT count(*) AS total"):
                        AssetService(db).ingest(root(name))
                    return result
            yield Proxy()

    from types import SimpleNamespace
    service = AssetService(SimpleNamespace(connect=connect))
    page = service.list(dsl="domain==" + name)
    assert page["total"] == page["count"] == 0
    assert AssetService(db).list(dsl="domain==" + name)["total"] == 1


def test_filter(client, artex_task):
    task = artex_task["id"]
    client.delete(f"/api/tasks/{task}").raise_for_status()
    for params in [{"task_id": task}, {"dsl": f"task_id=={task}"}, {"dsl": f"task_id!={task}"},
                   {"dsl": f"(task_id=={task} OR domain==other.org)"}]:
        assert client.get("/api/assets", params=params).status_code == 404
    assert client.get("/api/assets", params={"dsl": " "}).json() == client.get("/api/assets").json()


def test_database_failure(client, monkeypatch, caplog):
    import logging
    from pentora.server.logging import omit_query

    marker = "fixtureSecret500"
    original = AssetStore.ingest

    def fail(conn, asset, **kwargs):
        original(conn, asset, **kwargs)
        raise errors.InternalError(marker)

    monkeypatch.setattr(AssetStore, "ingest", staticmethod(fail))
    name = "rollback-unknown.org"
    response = client.post("/api/assets", json={"assets": [root(name)]})
    assert response.status_code == 500
    assert marker not in response.text and marker not in caplog.text
    assert client.get("/api/assets", params={"dsl": "domain==" + name}).json()["total"] == 0
    record = logging.LogRecord("uvicorn.access", 20, "", 0, "%s %s %s %s %s",
                               ("client", "GET", "/api/assets?dsl=" + marker, "1.1", 400), None)
    assert omit_query(record) and marker not in record.getMessage()


def test_company_history(client):
    company = create_company(client)["id"]
    task = client.post("/api/tasks", json={"goal": "fixture", "company_id": company}).json()["id"]
    client.delete(f"/api/tasks/{task}").raise_for_status()
    assert client.delete(f"/api/companies/{company}").status_code == 409


def test_ambiguous_ownership(client):
    service = AssetService(client.app.state.database)
    domain = "ambiguous-freeze.org"
    service.ingest(root(domain))
    owners = [create_company(client)["id"] for _ in range(2)]
    for owner in owners:
        client.post(f"/api/companies/{owner}/scope", json={"scope": [domain]}).raise_for_status()
    current = service.list(dsl="domain==" + domain)["assets"][0]["company_id"]
    assert current in owners
    assert client.delete(f"/api/companies/{current}?delete_assets=true").status_code == 409
    assert service.list(dsl="domain==" + domain)["total"] == 1


def test_deadlock_limit(client, monkeypatch):
    service = AssetService(client.app.state.database)
    original = AssetStore.ingest
    attempts = []

    def fail(conn, asset, **kwargs):
        attempts.append(original(conn, asset, **kwargs)["id"])
        raise errors.DeadlockDetected()

    monkeypatch.setattr(AssetStore, "ingest", staticmethod(fail))
    with pytest.raises(errors.DeadlockDetected):
        service.register({"assets": [root("deadlock-freeze.org")]})
    assert len(attempts) == 2
    assert service.list(dsl="domain==deadlock-freeze.org")["total"] == 0
