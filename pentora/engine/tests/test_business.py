"""通过真实运行、业务服务和 HTTP 读回合成文档结果。"""

from contextlib import contextmanager
from threading import Event

import pytest
from fastapi.testclient import TestClient

from pentora.engine import EngineConfig
from pentora.findings.models import FindingEvidenceWrite
from pentora.graphs.exploration.models import NodePatch
from pentora.server.app import create_app
from pentora.tasks.lifecycle import Conflict
from .mocks.documents import document_scenario
from .test_integration import create, settings, settled


@contextmanager
def documents(dsn, *, workers=1, **options):
    def factory(task_id, run_id, graph, assets):
        return document_scenario(task_id, run_id, graph, assets, app.state.tasks,
                                 app.state.findings, **options)

    app = create_app(settings(dsn), engine_config=EngineConfig(workers=workers), agent_factory=factory)
    with TestClient(app, base_url="http://localhost") as client:
        yield client, app.state


def snapshots(client, task_id):
    response = client.get(f"/api/tasks/{task_id}/evidence")
    response.raise_for_status()
    return response.json()


def test_document_chain(database_dsn):
    with documents(database_dsn, workers=2, wait=True) as (client, app):
        graph, tasks = app.exploration, app.tasks
        previous = None
        for _ in range(2):
            tid = create(client)
            run = tasks.control(tid, "start").run_id
            rt = app.engine.active_runtime
            assert rt.agents.planner.entered.wait(3)
            tasks.control(tid, "pause")
            assert not app.engine.notify(run)
            assert [n["kind"] for n in graph.list_nodes(tid)] == ["fact", "goal"]
            if previous:
                with pytest.raises(Conflict):
                    with tasks.run_transaction(tid, previous["run_id"]):
                        pytest.fail("stale run")
            assert tasks.control(tid, "resume").run_id == run
            assert app.engine.notify(run)
            settled(tasks, tid, "completed")
            assert not rt.thread.is_alive() and app.engine.active_runtime is None
            nodes = {n["id"]: n for n in graph.list_nodes(tid)}
            assert len(nodes) == 7
            goal, = [n for n in nodes.values() if n["kind"] == "goal"]
            assert goal["state"] == graph.get_exploration(tid)["status"] == "open"
            intents = [n for n in nodes.values() if n["kind"] == "intent"]
            assert len(intents) == 2 and set(rt.agents.worker.seen) == {n["id"] for n in intents}
            asset, = app.assets.list(task_id=tid, asset_type="subdomain")["assets"]
            finding, = app.findings.list(tid)
            assert finding["asset_ids"] == [asset["id"]]
            assert {a["kind"] for a in graph.list_activity(tid)} >= {"finding_candidate", "finding_evidence"}
            assert (finding["worker"], finding["status"], finding["verification_status"]) == (
                "mock", "unconfirmed", "unverified")
            assert nodes[finding["node_id"]]["state"] == "candidate"
            binding, = app.findings.list_evidence(tid, finding["id"])
            snapshot, = snapshots(client, tid)
            edges = {(e["src_id"], e["dst_id"], e["rel"]) for e in graph.list_edges(tid)}
            assert len(edges) == 5
            for intent in intents:
                data = intent["payload"]
                assert intent["state"] == "done" and data["source"] == "mock"
                assert (data["task_id"], data["run_id"], data["goal_id"]) == (tid, run, goal["id"])
                fact = nodes[data["fact_id"]]
                assert fact["payload"]["intent_id"] == intent["id"]
                assert (goal["id"], intent["id"], "spawns") in edges
                assert (intent["id"], fact["id"], "yields") in edges
                assert graph.list_anchors(tid, fact["id"])[0]["asset_id"] == data["asset_id"]
                if data["document"] == "sample-a":
                    assert fact["payload"]["title_present"] and "finding_id" not in data
                    continue
                assert not fact["payload"]["title_present"]
                assert (finding["node_id"], fact["id"], "derived_from") in edges
                assert finding["id"] == data["finding_id"] and binding["id"] == data["binding_id"]
                assert graph.list_anchors(tid, finding["node_id"])[0]["asset_id"] == data["asset_id"]
                assert snapshot["id"] == binding["snapshot_id"] == data["snapshot_id"]
                assert snapshot["source_traffic_id"] == f"mock:{run}:{intent['id']}:sample-b"
                if previous:
                    assert previous["asset_id"] == data["asset_id"]
                    assert previous["snapshot_id"] != data["snapshot_id"]
                    assert client.get(f"/api/tasks/{tid}/evidence/{previous['snapshot_id']}").status_code == 404
                previous = data
            with pytest.raises(Conflict):
                graph.update_node(tid, goal["id"], NodePatch(state="met"))
            with pytest.raises(Conflict):
                app.findings.bind_evidence(tid, finding["id"], FindingEvidenceWrite(snapshot_id=snapshot["id"]))
            fields = ("source_traffic_id", "captured_at", "url", "method", "status",
                      "req_hash", "resp_hash", "req_len", "resp_len")
            body = {k: snapshot[k] for k in fields}
            assert client.post(f"/api/tasks/{tid}/evidence", json=body).status_code == 409
            summary = tasks.history(tid, 0, 20)[-1]["metadata"]["execution"]
            assert summary["completed"] == summary["records"] == 2


def test_binding_failure(database_dsn, monkeypatch):
    with documents(database_dsn) as (client, app):
        original = app.findings.bind_evidence

        def fail(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("after binding")

        monkeypatch.setattr(app.findings, "bind_evidence", fail)
        tid = create(client)
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "failed")
        assert app.engine.active_runtime is None
        nodes = app.exploration.list_nodes(tid)
        assert [n["state"] for n in nodes if n["kind"] == "intent"] == ["done", "open"]
        assert len(nodes) == 5 and len(app.exploration.list_edges(tid)) == 3
        assert not app.findings.list(tid) and not snapshots(client, tid)
        assert not any(a["kind"].startswith("finding") for a in app.exploration.list_activity(tid))
        assert app.tasks.history(tid, 0, 20)[-1]["metadata"]["execution"]["completed"] == 1


def test_other_scope_cannot_run_fixture(database_dsn):
    with documents(database_dsn) as (client, app):
        response = client.post("/api/tasks", json={
            "goal": "模拟核对合成文档", "scope": [{"kind": "subdomain", "value": "other.example.org"}],
        })
        response.raise_for_status()
        tid = response.json()["id"]
        app.tasks.control(tid, "start")
        settled(app.tasks, tid, "failed")
        assert [n["state"] for n in app.exploration.list_nodes(tid)] == ["origin"]
        assert not app.assets.counts(tid) and not snapshots(client, tid)


def test_stop_before_write(database_dsn):
    with documents(database_dsn, block=True) as (client, app):
        tid = create(client)
        app.tasks.control(tid, "start")
        rt = app.engine.active_runtime
        assert rt.agents.worker.entered.wait(3)
        app.tasks.control(tid, "stop", "取消合成核对")
        settled(app.tasks, tid, "stopped")
        assert rt.agents.worker.cancelled.is_set() and not rt.thread.is_alive()
        assert app.engine.active_runtime is None
        assert not app.assets.counts(tid) and not snapshots(client, tid)
        assert [n["state"] for n in app.exploration.list_nodes(tid)] == ["origin", "open", "open", "open"]


def test_cancel_during_binding(database_dsn, monkeypatch):
    with documents(database_dsn) as (client, app):
        entered = Event()
        original = app.findings.bind_evidence

        def hold(*args, **kwargs):
            binding = original(*args, **kwargs)
            worker = app.engine.active_runtime.agents.worker
            entered.set()
            assert worker.cancelled.wait(3)
            return binding

        monkeypatch.setattr(app.findings, "bind_evidence", hold)
        tid = create(client)
        app.tasks.control(tid, "start")
        assert entered.wait(3)
        rt = app.engine.active_runtime
        app.tasks.control(tid, "stop", "在绑定后取消")
        settled(app.tasks, tid, "stopped")
        assert rt.agents.worker.cancelled.is_set() and not rt.thread.is_alive()
        assert not app.findings.list(tid) and not snapshots(client, tid)
        assert [n["state"] for n in app.exploration.list_nodes(tid)
                if n["kind"] == "intent"] == ["done", "open"]
