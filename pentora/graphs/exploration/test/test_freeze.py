"""探索图冻结前的类型、归属、事务和接口契约回归。"""

from uuid import uuid4

import pytest

from pentora.graphs.asset.store import AssetStore
from pentora.tasks.lifecycle import Conflict, TaskNotFound


def test_jsonb_versions(client, artex_task):
    graph = client.app.state.exploration
    tid = artex_task["id"]
    node = graph.create_node(tid, {"kind": "fact", "state": "confirmed",
                                   "payload": {"items": [{"a": [1], "b": 2}], "extra": None}})
    nid = node["id"]
    for version, value in enumerate([True, 1, 0, False, 0, "0", None, [], {}], 1):
        payload = {"items": [{"a": [value], "b": 2}], "extra": None}
        changed = graph.update_node(tid, nid, {"payload": payload})
        assert changed["content_version"] == version
        actual = graph.get_node(tid, nid)["payload"]["items"][0]["a"][0]
        assert type(actual) is type(value) and actual == value
        reordered = {"extra": None, "items": [{"b": 2.0, "a": [value]}]}
        assert graph.update_node(tid, nid, {"payload": reordered}) == changed


def test_source_task_is_read_only(client, artex_task):
    graph = client.app.state.exploration
    tid = artex_task["id"]
    source = client.post("/api/tasks", json={"goal": "source"}).json()["id"]
    nid = graph.create_node(source, {"kind": "fact", "state": "confirmed"})["id"]
    aid = client.post("/api/assets", json={"assets": [
        {"type": "app", "app_name": uuid4().hex},
    ]}).json()["results"][0]["id"]
    with graph.db.connect() as conn:
        conn.execute("INSERT INTO task_relations(task_id,source_task_id) VALUES (%s,%s)", (tid, source))
    assert any(row["id"] == str(nid) and row["inherited"] for row in graph.graph(tid)["nodes"])
    with graph.db.connect() as conn:
        for invalid in (nid, 2**63 - 1):
            with pytest.raises(TaskNotFound):
                AssetStore.link_task(conn, tid, aid, source="system", source_node_id=invalid)
        assert conn.execute("SELECT task_ids FROM assets WHERE id=%s", (aid,)).fetchone()["task_ids"] == []
        assert not conn.execute("SELECT 1 FROM task_asset_links WHERE asset_id=%s", (aid,)).fetchone()
    graph.delete_node(source, nid)


def test_evidence_activity_requires_binding_and_rolls_back(client, artex_task, monkeypatch):
    tid = artex_task["id"]
    graph = client.app.state.exploration
    path = f"/api/tasks/{tid}"
    fid, other = [client.post(path + "/findings", json={
        "name": name, "vulnclass": "example",
    }).json()["id"] for name in ("first", "second")]
    url = f"{path}/findings/{fid}/evidence"
    sid = client.post(path + "/evidence", json={
        "source_traffic_id": "fixture", "captured_at": 1, "url": "https://example.test/",
        "method": "GET", "status": 200, "req_hash": "0"*64, "resp_hash": "1"*64,
        "req_len": 0, "resp_len": 0,
    }).json()["id"]
    before = graph.list_activity(tid)

    def fail(*args, **kwargs):
        raise RuntimeError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(graph.store, "log_activity", fail)
        with pytest.raises(RuntimeError, match="audit unavailable"):
            client.post(url, json={"snapshot_id": sid})
    assert client.get(url).json() == []
    assert graph.list_activity(tid) == before
    binding = client.post(url, json={"snapshot_id": sid}).json()
    activity = graph.list_activity(tid)
    assert len(activity) == len(before) + 1
    assert activity[-1]["metadata"] == {"finding_id": fid, "snapshot_id": sid}
    with graph.db.connect() as conn:
        with pytest.raises(TaskNotFound):
            graph.finding_activity_in(conn, tid, other, "finding_evidence", sid, binding_id=binding["id"])
        with pytest.raises(Conflict):
            graph.finding_activity_in(conn, tid, fid, "finding_evidence", uuid4().hex, binding_id=binding["id"])
    assert graph.list_activity(tid) == activity


@pytest.mark.parametrize("field,value", [
    ("state", "open\x00"), ("kind", "goal,unknown"), ("state", "open,,done"),
    ("kind", "a"*4001), ("order", "random"), ("q", "x\x00"),
])
def test_page_rejects_invalid_filter(client, artex_task, field, value):
    result = client.get("/api/exploration/nodes", params={"task": artex_task["id"], field: value})
    assert result.status_code == 422 and result.json()["detail"]


def test_legacy_goal_fields_and_filters(client, artex_task):
    graph = client.app.state.exploration
    tid = artex_task["id"]
    meta = {"revision": [1, True]}
    payload = {"summary": "  sample ", "vulnclass": "  demo  ", "metadata": meta}
    node = graph.create_node(tid, {"kind": "goal", "state": "open", "payload": payload})
    assert node["payload"] == {"summary": "sample", "vulnclass": "demo", "metadata": meta}
    assert graph.update_node(tid, node["id"], {"payload": payload})["content_version"] == 0
    graph.edit_goal(tid, node["id"], {"text": " changed "})
    assert graph.get_node(tid, node["id"])["payload"] == {"summary": "changed", "metadata": meta}
    page = graph.nodes_page(tid, kind=" goal, fact ", state="open, origin", order="asc")
    assert page["total"] == graph.nodes_page(tid, kind="  ")["total"] == 2
