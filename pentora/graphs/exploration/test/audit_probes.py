"""探索图 E1 至 E5 原始复现用例，纳入默认回归。"""

from uuid import uuid4

from fastapi.testclient import TestClient

from pentora.graphs.asset.store import AssetStore
from pentora.tasks.lifecycle import Conflict, InvalidConfiguration, TaskNotFound


def test_json_type_change(client, artex_task):
    path = f"/api/tasks/{artex_task['id']}/exploration/nodes"
    node = client.post(path, json={"kind": "fact", "state": "confirmed",
                                  "payload": {"items": [{"value": 1}]}}).json()
    url = f"{path}/{node['id']}"
    patch = client.patch(url, json={"payload": {"items": [{"value": True}]}})
    assert patch.status_code == 200
    saved = client.get(url).json()
    actual = saved["payload"]["items"][0]["value"]
    assert actual is True and saved["content_version"] == 1, (actual, saved["content_version"])


def test_unrelated_source_reference(client, artex_task):
    graph = client.app.state.exploration
    tid = artex_task["id"]
    other = client.post("/api/tasks", json={"goal": "other"}).json()["id"]
    nid = graph.create_node(other, {"kind": "fact", "state": "confirmed"})["id"]
    aid = client.post("/api/assets", json={"assets": [
        {"type": "app", "app_name": uuid4().hex},
    ]}).json()["results"][0]["id"]
    try:
        with graph.db.connect() as conn:
            AssetStore.link_task(conn, tid, aid, source="system", source_node_id=nid)
    except (Conflict, TaskNotFound, InvalidConfiguration):
        return
    listing = client.get("/api/assets", params={"task_id": tid}).json()["assets"]
    exposed = next(a for a in listing if a["id"] == aid).get("task_source_node_id")
    deletion = client.delete(f"/api/tasks/{other}/exploration/nodes/{nid}")
    assert exposed is None and deletion.status_code == 204, (nid, exposed, deletion.status_code)


def test_unbound_evidence_activity(client, artex_task):
    graph = client.app.state.exploration
    tid = artex_task["id"]
    path = f"/api/tasks/{tid}/findings"
    fid = client.post(path, json={"name": "sample", "vulnclass": "test"}).json()["id"]
    snapshot = uuid4().hex
    try:
        with graph.db.connect() as conn:
            graph.finding_activity_in(conn, tid, fid, "finding_evidence", snapshot)
    except (TaskNotFound, Conflict, InvalidConfiguration):
        return
    bindings = client.get(f"{path}/{fid}/evidence").json()
    assert bindings == []
    events = [e["kind"] for e in graph.list_activity(tid) if e["metadata"].get("snapshot_id") == snapshot]
    assert not events, (events, bindings)


def test_invalid_filter_response(client, artex_task):
    # 保留原应用生命周期，在外层观察未处理异常的实际 HTTP 状态。
    with_client = TestClient(client.app, base_url="http://localhost", raise_server_exceptions=False)
    try:
        response = with_client.get("/api/exploration/nodes", params={"task": artex_task["id"], "kind": "fact\x00"})
        assert response.status_code in (400, 422), (response.status_code, response.text)
    finally:
        with_client.close()


def test_goal_normalization(client, artex_task):
    path = f"/api/tasks/{artex_task['id']}/exploration/nodes"
    created = client.post(path, json={"kind": "goal", "state": "open",
                                      "payload": {"text": "  sample  ", "vulnclass": "  demo  "}})
    assert created.status_code == 201
    payload = created.json()["payload"]
    dedicated = client.post(f"/api/tasks/{artex_task['id']}/goals",
                            json={"text": "  sample  ", "vulnclass": "  demo  "}).json()
    assert payload == {key: dedicated[key] for key in ("text", "vulnclass")}
