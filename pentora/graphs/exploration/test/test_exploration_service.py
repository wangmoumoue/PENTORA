"""使用临时 PostgreSQL 和人工合成记录验证探索图业务边界。"""

from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from uuid import uuid4

import psycopg
import pytest
from psycopg.conninfo import make_conninfo
from pydantic import ValidationError

from pentora.database import Database, SCHEMA_SQL, V32_CHECKSUM
from pentora.graphs.exploration.service import ExplorationService
from pentora.graphs.exploration.store import ExplorationStore
from pentora.tasks.lifecycle import Conflict, InvalidConfiguration, TaskNotFound


@pytest.fixture
def graph(client):
    return client.app.state.exploration


def asset(client):
    result = client.post("/api/assets", json={"assets": [{"type": "app", "app_name": uuid4().hex}]})
    return result.json()["results"][0]["id"]


def test_shared_service_and_rollback(client, graph, artex_task):
    assert client.app.state.tasks.repo.exploration is graph
    assert client.app.state.findings.exploration is graph
    service = ExplorationService(graph.db, ExplorationStore())
    with graph.db.connect() as conn:
        exp = service.initialize_in(conn, "rollback", constraints=[{"kind": "deny", "text": "fixture"}])
        assert service.store.read_page(conn, "exploration_nodes", exp, 0, 10)[0]["state"] == "origin"
        conn.rollback()
    with graph.db.connect() as conn:
        assert not conn.execute("SELECT 1 FROM explorations WHERE id=%s", (exp,)).fetchone()
        assert not conn.execute("SELECT 1 FROM task_constraints WHERE exploration_id=%s", (exp,)).fetchone()
    tid = artex_task["id"]
    origin = graph.list_nodes(tid)[0]
    assert "unclaim_token" not in origin
    assert "unclaim_token" not in graph.exploration_graph(tid)["nodes"][0]
    assert origin["payload"]["goal"] == artex_task["goal"]
    with pytest.raises(Conflict):
        graph.update_node(tid, origin["id"], {"payload": {"summary": "replace"}})
    with pytest.raises(Conflict):
        graph.delete_node(tid, origin["id"])
    with pytest.raises(ValidationError):
        graph.create_node(True, {"kind": "intent", "state": "open"})


def test_intent_states(client, graph, artex_task):
    tid = artex_task["id"]
    node = graph.create_node(tid, {"kind": "intent", "state": "open"})
    nid = node["id"]
    with pytest.raises(Conflict):
        graph.update_node(tid, nid, {"state": "done"})
    with pytest.raises(InvalidConfiguration):
        graph.update_node(tid, nid, {"state": "blocked"})
    patch = {"state": "blocked", "blocked_reason": "awaiting review"}
    assert graph.update_node(tid, nid, patch)["content_version"] == 1
    assert graph.update_node(tid, nid, patch)["content_version"] == 1
    assert graph.update_node(tid, nid, {"state": "running"})["blocked_reason"] is None
    assert graph.update_node(tid, nid, {"anchor_asset_ids": [asset(client)]})["content_version"] == 2
    finished = graph.update_node(tid, nid, {"state": "done"})
    assert finished["completed_at"] and finished["content_version"] == 3
    with pytest.raises(Conflict):
        graph.update_node(tid, nid, {"state": "running"})
    assert graph.get_exploration(tid)["status"] == "open"
    assert client.get(f"/api/tasks/{tid}").json()["status"] == "created"


@pytest.mark.parametrize("kind,start,end", [
    ("goal", "open", "met"), ("hint", "active", "consumed"), ("digest", "active", "superseded"),
])
def test_finishing(graph, artex_task, kind, start, end):
    tid = artex_task["id"]
    nid = graph.create_node(tid, {"kind": kind, "state": start, "payload": {"text": "test"}})["id"]
    completed = graph.update_node(tid, nid, {"state": end})["completed_at"]
    assert completed is not None
    assert graph.update_node(tid, nid, {"payload": {"text": "revision"}})["completed_at"] == completed
    with pytest.raises(Conflict):
        graph.update_node(tid, nid, {"state": start})


def test_goal_and_node_consistency(client, graph, artex_task):
    tid = artex_task["id"]
    url = f"/api/tasks/{tid}/exploration/nodes"
    assert client.post(url, json={"kind": "goal", "state": "open"}).status_code == 422
    bad = {"kind": "fact", "state": "confirmed", "payload": {"nested": ["bad\x00"]}}
    assert client.post(url, json=bad).status_code == 422
    nid = int(graph.add_goal(tid, {"text": "fixture"})["id"])
    graph.edit_goal(tid, nid, {"text": "changed"})
    assert graph.get_node(tid, nid)["content_version"] == 1
    graph.record_activity(tid, {"summary": "audit", "node_id": nid})
    with pytest.raises(Conflict):
        graph.delete_goal(tid, nid)
    with pytest.raises(Conflict):
        graph.delete_node(tid, nid)
    assert graph.list_goals(tid)["goals"][0]["text"] == "changed"


def test_terminal_rule_and_audit(client, graph):
    tid = client.post("/api/tasks", json={"goal": "test", "scope": [
        {"kind": "subdomain", "value": "x.fixture.org"},
    ]}).json()["id"]
    path = f"/api/tasks/{tid}"
    url = path + "/exploration"
    nid = int(graph.add_goal(tid, {"text": "one"})["id"])
    edge = graph.list_edges(tid)[0]
    rule = {"kind": "deny", "text": "synthetic"}
    cid = graph.create_constraint(tid, rule)["id"]
    graph.update_constraint(tid, cid, dict(rule, text="edited"))
    graph.update_status(tid, {"status": "achieved"})
    assert client.get(path).json()["status"] == "created"
    client.post(path + "/start").raise_for_status()
    client.post(path + "/stop", json={"reason": "fixture"}).raise_for_status()
    before = graph.exploration_graph(tid)
    for response in (
        client.put(url + "/status", json={"status": "open"}),
        client.post(url + "/sessions", json={}),
        client.put(url + "/edges", json={"src_id": nid, "dst_id": edge["src_id"], "rel": "covers"}),
        client.delete(url + f"/edges/{edge['src_id']}/spawns/{nid}"),
        client.post(url + "/constraints", json=rule),
        client.put(url + f"/constraints/{cid}", json=rule),
        client.delete(url + f"/constraints/{cid}"),
        client.post(path + "/findings", json={"name": "fixture", "vulnclass": "example"}),
    ):
        assert response.status_code == 409, response.text
    graph.record_activity(tid, {"node_id": nid, "summary": "audit"})
    assert graph.list_activity(tid)[-1]["kind"] == "note"
    assert graph.list_constraints(tid)[0]["text"] == "edited"
    assert graph.exploration_graph(tid) == before
    client.delete(path).raise_for_status()
    with pytest.raises(TaskNotFound):
        graph.record_activity(tid, {"summary": "deleted"})


def test_source_is_read_only_context(client, graph, artex_task):
    tid = artex_task["id"]
    source = client.post("/api/tasks", json={"goal": "source"}).json()["id"]
    nid = graph.create_node(source, {"kind": "fact", "state": "confirmed"})["id"]
    with graph.db.connect() as conn:
        conn.execute("INSERT INTO task_relations(task_id,source_task_id) VALUES (%s,%s)", (tid, source))
    assert any(n["id"] == str(nid) and n["inherited"] for n in graph.graph(tid)["nodes"])
    assert all(n["id"] != nid for n in graph.exploration_graph(tid)["nodes"])
    with pytest.raises(TaskNotFound):
        graph.update_node(tid, nid, {"state": "dismissed"})
    with pytest.raises(TaskNotFound):
        graph.add_anchor(tid, nid, asset(client))
    client.delete(f"/api/tasks/{source}").raise_for_status()
    assert not any(n.get("inherited") for n in graph.graph(tid)["nodes"])


def test_finding_lifecycle(client, graph, artex_task):
    tid = artex_task["id"]
    url = f"/api/tasks/{tid}"
    aid = asset(client)
    body = {"name": "fixture", "vulnclass": "example", "asset_ids": [aid, aid]}
    response = client.post(url + "/findings", json=body)
    assert response.status_code == 201, response.text
    finding = response.json()
    nid = finding["node_id"]
    path = url + f"/findings/{finding['id']}"
    assert graph.get_node(tid, nid)["state"] == "candidate"
    assert graph.list_anchors(tid, nid) == [{"node_id": nid, "asset_id": aid}]
    assert graph.coverage(tid)[0]["task_linked"] is False
    assert client.post(url + "/start").status_code == 403
    assert client.request("DELETE", "/api/assets", json={"ids": [aid]}).status_code == 409
    with pytest.raises(Conflict):
        graph.update_node(tid, nid, {"state": "confirmed"})
    with pytest.raises(Conflict):
        graph.delete_anchor(tid, nid, aid)
    with pytest.raises(Conflict):
        graph.delete_node(tid, nid)
    assert client.put(path, json={"status": "confirmed", "verification_status": "false_positive"}).status_code == 422
    assert client.put(path, json={"name": None}).status_code == 422
    assert client.put(path, json={"name": "revised"}).status_code == 200
    for decision, state in [("confirmed", "confirmed"), ("inconclusive", "candidate"),
                            ("false_positive", "dismissed")]:
        result = client.post(path + "/verify", json={"decision": decision, "reason": "fixture"}).json()
        node = graph.get_node(tid, nid)
        assert node["state"] == state and node["payload"]["summary"] == "revised"
        assert node["payload"]["status"] == result["status"]
    evidence = client.post(url + "/evidence", json={
        "source_traffic_id": "local", "captured_at": 1, "url": "https://fixture.test/",
        "method": "GET", "status": 200, "req_hash": "0"*64, "resp_hash": "1"*64,
        "req_len": 0, "resp_len": 0,
    }).json()
    link = {"snapshot_id": evidence["id"]}
    assert client.post(path + "/evidence", json=link).status_code == 201
    assert len(client.get(path + "/evidence").json()) == 1
    other = client.post("/api/tasks", json={"goal": "other"}).json()["id"]
    other_url = f"/api/tasks/{other}/findings"
    fid = client.post(other_url, json=body).json()["id"]
    assert client.post(f"{other_url}/{fid}/evidence", json=link).status_code == 404


def test_finding_rollback(client, graph, artex_task, monkeypatch):
    tid = artex_task["id"]
    path = f"/api/tasks/{tid}/findings"
    old = graph.exploration_graph(tid)
    body = {"name": "fixture", "vulnclass": "example", "asset_ids": [2**63-1]}
    assert client.post(path, json=body).status_code == 404
    body["asset_ids"] = [asset(client)]

    def fail(*args, **kwargs):
        raise RuntimeError("audit failure")

    monkeypatch.setattr(graph.store, "log_activity", fail)
    with pytest.raises(RuntimeError, match="audit failure"):
        client.post(path, json=body)
    assert client.get(path).json() == []
    assert graph.exploration_graph(tid) == old


def test_concurrent_session_and_version(graph, artex_task):
    tid = artex_task["id"]
    nid = graph.create_node(tid, {"kind": "fact", "state": "confirmed"})["id"]
    with ThreadPoolExecutor(4) as pool:
        sessions = list(pool.map(lambda _: graph.create_session(tid)["seq"], range(4)))
        list(pool.map(lambda n: graph.update_node(tid, nid, {"payload": {"n": n}}), range(4)))
    assert sorted(sessions) == [1, 2, 3, 4]
    assert graph.get_node(tid, nid)["content_version"] == 4


def test_upgrade_v32(database_dsn):
    # 用独立数据库还原旧基线，并用旧校验和核实还原内容。
    name = "upgrade_" + uuid4().hex
    with psycopg.connect(database_dsn, autocommit=True) as admin:
        admin.execute(f"CREATE DATABASE {name}")
        try:
            db = Database(make_conninfo(database_dsn, dbname=name))
            baseline = (SCHEMA_SQL / "schema.sql").read_text().replace("ARRAY['candidate'::text, 'confirmed'", "ARRAY['confirmed'")
            assert sha256(baseline.encode()).hexdigest() == V32_CHECKSUM
            with db.connect() as conn:
                conn.execute("SET LOCAL check_function_bodies TO false")
                conn.execute(baseline)
                conn.execute("CREATE TABLE schema_migrations(version int PRIMARY KEY,name text,checksum text,applied_at timestamptz DEFAULT now())")
                conn.execute("INSERT INTO schema_migrations VALUES (32,'pentora_core',%s)", (V32_CHECKSUM,))
                conn.execute("INSERT INTO explorations(goal) VALUES ('legacy')")
                conn.execute("INSERT INTO exploration_nodes(exploration_id,kind,state) VALUES (1,'fact','origin')")
            with pytest.raises(RuntimeError, match="explicit"):
                db.initialize()
            db.upgrade_to_core()
            db.initialize()
            with db.connect() as conn:
                assert conn.execute("SELECT state FROM exploration_nodes").fetchone()["state"] == "origin"
                conn.execute("INSERT INTO exploration_nodes(exploration_id,kind,state) VALUES (1,'finding','candidate')")
                with pytest.raises(psycopg.errors.CheckViolation):
                    with conn.transaction():
                        conn.execute("INSERT INTO exploration_nodes(exploration_id,kind,state) VALUES (1,'fact','candidate')")
        finally:
            admin.execute(f"DROP DATABASE {name}")


def test_finding_update_rollback(client, graph, artex_task, monkeypatch):
    tid = artex_task["id"]
    path = f"/api/tasks/{tid}/findings"
    original = client.post(path, json={"name": "fixture", "vulnclass": "example"}).json()
    url = path + "/" + str(original["id"])
    node = graph.get_node(tid, original["node_id"])

    def fail(*args, **kwargs):
        raise RuntimeError("failed audit")

    monkeypatch.setattr(graph.store, "log_activity", fail)
    with pytest.raises(RuntimeError, match="failed audit"):
        client.put(url, json={"status": "confirmed", "name": "changed"})
    assert client.get(url).json() == original
    assert graph.get_node(tid, original["node_id"]) == node


def test_initialization_failure(client, graph, monkeypatch):
    def fail(*args, **kwargs):
        raise RuntimeError("initial constraint failure")

    def counts():
        with graph.db.connect() as conn:
            return conn.execute("""SELECT (SELECT count(*) FROM tasks) tasks,
                (SELECT count(*) FROM explorations) explorations,
                (SELECT count(*) FROM exploration_nodes) nodes""").fetchone()

    before = counts()
    monkeypatch.setattr(graph.store, "initial_constraint", fail)
    with pytest.raises(RuntimeError, match="initial constraint failure"):
        client.post("/api/tasks", json={"goal": "sample", "constraints": [{"kind": "deny", "text": "test"}]})
    assert counts() == before


def test_retest_snapshot(client, artex_task):
    url = f"/api/tasks/{artex_task['id']}/findings"
    aid = asset(client)
    finding = client.post(url, json={"name": "original", "vulnclass": "sample", "asset_ids": [aid]}).json()
    path = f"{url}/{finding['id']}"
    result = client.post(path + "/retests", json={})
    assert result.status_code == 201, result.text
    assert result.json()["snapshot"]["node_id"] == finding["node_id"]
    client.put(path, json={"name": "changed"}).raise_for_status()
    snapshot = client.get(path + "/retests").json()[0]["snapshot"]
    assert snapshot["name"] == "original" and snapshot["asset_ids"] == [aid]
    pending = client.post(path + "/retests", json={"status": "pending", "verdict": ""}).json()
    assert pending["started_at"] is pending["finished_at"] is None
    assert client.post(path + "/retests", json={"status": "running"}).status_code == 409
