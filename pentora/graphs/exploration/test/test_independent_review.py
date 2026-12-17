"""独立验收。只在测试库创建合成记录。"""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from threading import Barrier
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo

from pentora.database import Database, SCHEMA_SQL, V32_CHECKSUM
from pentora.graphs.asset.store import AssetStore
from pentora.tasks.access import require_task
from pentora.tasks.lifecycle import Conflict, TaskNotFound


@pytest.fixture
def context(client, artex_task):
    return client.app.state.exploration, artex_task["id"]


def test_source_node_alone_blocks_delete(context, client):
    graph, tid = context
    nid = graph.create_node(tid, {"kind": "fact", "state": "confirmed"})["id"]
    aid = client.post("/api/assets", json={"assets": [
        {"type": "app", "app_name": uuid4().hex},
    ]}).json()["results"][0]["id"]
    with graph.db.connect() as conn:
        AssetStore.link_task(conn, tid, aid, source="system", source_node_id=nid)
    assert graph.list_anchors(tid, nid) == []
    with pytest.raises(Conflict):
        graph.delete_node(tid, nid)
    with graph.db.connect() as conn:
        assert conn.execute("SELECT source_node_id FROM task_asset_links WHERE task_id=%s AND asset_id=%s",
                            (tid, aid)).fetchone()["source_node_id"] == nid


def test_partial_commit_and_single_call_rollback(context):
    graph, tid = context
    node = graph.create_node(tid, {"kind": "fact", "state": "confirmed"})
    with pytest.raises(TaskNotFound):
        graph.add_edge(tid, {"src_id": node["id"], "dst_id": 2**63 - 1, "rel": "covers"})
    assert graph.get_node(tid, node["id"]) == node
    assert not graph.list_edges(tid)
    with pytest.raises(TaskNotFound):
        graph.update_node(tid, node["id"], {"payload": {"n": 1}, "anchor_asset_ids": [2**63 - 1]})
    assert graph.get_node(tid, node["id"]) == node


def test_version_is_not_compare_and_swap(context):
    graph, tid = context
    nid = graph.create_node(tid, {"kind": "fact", "state": "confirmed"})["id"]
    gate = Barrier(2, timeout=5)

    def write(field):
        current = graph.get_node(tid, nid)
        assert current["content_version"] == 0
        gate.wait()
        return graph.update_node(tid, nid, {"payload": {**current["payload"], field: 1}})

    with ThreadPoolExecutor(2) as pool:
        results = sorted(pool.map(write, ["a", "b"]), key=lambda row: row["content_version"])
    assert [r["content_version"] for r in results] == [1, 2]
    assert graph.get_node(tid, nid) == results[1]
    assert len(results[1]["payload"]) == 1


def test_task_lock_is_held_until_end(context):
    graph, tid = context
    with graph.db.connect() as first, graph.db.connect() as second:
        require_task(first, tid, writable=True)
        statement = "SELECT id FROM tasks WHERE id=%s FOR UPDATE NOWAIT"
        with pytest.raises(psycopg.errors.LockNotAvailable):
            with second.transaction():
                second.execute(statement, (tid,))
        first.rollback()
        assert second.execute(statement, (tid,)).fetchone()["id"] == tid


def test_status_and_activity_are_atomic(context, monkeypatch):
    graph, tid = context
    original = graph.list_activity(tid)

    def fail(*args):
        raise RuntimeError("audit unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(graph.store, "log_activity", fail)
        with pytest.raises(RuntimeError, match="audit unavailable"):
            graph.update_status(tid, {"status": "failed"})
    assert graph.get_exploration(tid)["status"] == "open"
    assert graph.list_activity(tid) == original
    for _ in range(2):
        graph.update_status(tid, {"status": "achieved"})
    assert len(graph.list_activity(tid)) == len(original) + 1


def test_goal_and_origin_edge_are_atomic(context, monkeypatch):
    graph, tid = context
    before = graph.exploration_graph(tid)

    def fail(*args):
        raise RuntimeError("edge failed")

    monkeypatch.setattr(graph.store, "spawn_goal", fail)
    with pytest.raises(RuntimeError, match="edge failed"):
        graph.add_goal(tid, {"text": "synthetic"})
    assert graph.exploration_graph(tid) == before


def test_invalid_legacy_edge_hidden(context, client):
    graph, tid = context
    other = client.post("/api/tasks", json={"goal": "other"}).json()["id"]
    source = graph.list_nodes(tid)[0]["id"]
    target = graph.list_nodes(other)[0]["id"]
    exp = graph.get_exploration(tid)["id"]
    with graph.db.connect() as conn:
        conn.execute("INSERT INTO exploration_edges(exploration_id,src_id,rel,dst_id) VALUES (%s,%s,'covers',%s)",
                     (exp, source, target))
    assert graph.list_edges(tid) == graph.graph(tid)["edges"] == []
    assert graph.exploration_graph(tid)["edges"] == graph.nodes_page(tid)["edges"] == []
    assert not graph.nodes_page(tid)["refs"]


def test_finding_status_matrix(context, client):
    graph, tid = context
    path = f"/api/tasks/{tid}/findings"
    row = client.post(path, json={"name": "sample", "vulnclass": "example"}).json()
    for state, statuses in [
        ("candidate", ["pending", "in_progress", "risk_accepted", "unconfirmed"]),
        ("confirmed", ["confirmed", "resolved", "fixed"]),
        ("dismissed", ["false_positive", "ignored", "duplicate"]),
    ]:
        for status in statuses:
            response = client.put(f"{path}/{row['id']}", json={"status": status})
            assert response.status_code == 200
            node = graph.get_node(tid, row["node_id"])
            assert node["state"] == state
            assert node["payload"]["status"] == status
            assert node["payload"]["verification_status"] == response.json()["verification_status"]


def test_v32_upgrade_guard_and_rollback(database_dsn):
    name = "review_" + uuid4().hex
    with psycopg.connect(database_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
        try:
            db = Database(make_conninfo(database_dsn, dbname=name))
            old = (SCHEMA_SQL / "schema.sql").read_text().replace(
                "ARRAY['candidate'::text, 'confirmed'", "ARRAY['confirmed'")
            assert sha256(old.encode()).hexdigest() == V32_CHECKSUM
            with db.connect() as conn:
                conn.execute("SET LOCAL check_function_bodies TO false")
                conn.execute(old)
                conn.execute("""CREATE TABLE schema_migrations(version int PRIMARY KEY,name text,
                             checksum text,applied_at timestamptz DEFAULT now(), CHECK(version<=32))""")
                conn.execute("INSERT INTO schema_migrations VALUES (32,'pentora_core','wrong')")
                conn.execute("INSERT INTO explorations(goal) VALUES ('legacy')")
                conn.execute("""INSERT INTO exploration_nodes(exploration_id,kind,state)
                              VALUES (1,'finding','confirmed'),(1,'finding','dismissed')""")
            with pytest.raises(RuntimeError, match="version 32"):
                db.upgrade_to_core()
            with db.connect() as conn:
                conn.execute("UPDATE schema_migrations SET checksum=%s", (V32_CHECKSUM,))
            # 只让迁移最后的账本写入失败，核对前面已执行的 DDL 是否回滚。
            with pytest.raises(psycopg.errors.CheckViolation) as error:
                db.upgrade_to_core()
            assert error.value.diag.table_name == "schema_migrations"
            with db.connect() as conn:
                constraint = conn.execute("""SELECT pg_get_constraintdef(oid) AS def
                    FROM pg_constraint WHERE conname='ck_node_state'""").fetchone()
                assert "candidate" not in constraint["def"]
                conn.execute("ALTER TABLE schema_migrations DROP CONSTRAINT schema_migrations_version_check")
            db.upgrade_to_core()
            db.upgrade_to_core()
            with db.connect() as conn:
                assert [r["version"] for r in conn.execute("SELECT version FROM schema_migrations ORDER BY version")] == [32, 33]
                assert [r["state"] for r in conn.execute("SELECT state FROM exploration_nodes ORDER BY id")] == ["confirmed", "dismissed"]
        finally:
            admin.execute(f"DROP DATABASE {name}")
