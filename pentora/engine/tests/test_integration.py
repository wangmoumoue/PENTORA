"""真实应用、双图和临时 PostgreSQL 联调，仅注入本地合成文档。"""

from contextlib import contextmanager
from datetime import timedelta
from time import monotonic

import psycopg
import pytest
from fastapi.testclient import TestClient

from pentora.config import Settings
from pentora.engine import EngineConfig
from pentora.server.app import create_app
from pentora.tasks import lifecycle, service
from pentora.tasks.lifecycle import Conflict
from .mocks import MockPlannerAgent, MockWorkerAgent, scenario


def settings(dsn):
    return Settings(database_dsn=dsn, port=8787, log_level="INFO", log_format="text")


def create(client, timeout=0):
    response = client.post("/api/tasks", json={
        "goal": "模拟核对合成文档", "timeout_seconds": timeout,
        "scope": [{"kind": "subdomain", "value": "docs.example.org"}],
    })
    response.raise_for_status()
    return response.json()["id"]


@contextmanager
def application(dsn, agents):
    def factory(task_id, run_id, graph, assets):
        assert graph is app.state.exploration and assets is app.state.assets
        assert graph.get_exploration(task_id)["id"] > 0
        assert assets.counts(task_id) == {}
        return agents

    app = create_app(settings(dsn), engine_config=EngineConfig(workers=3), agent_factory=factory)
    with TestClient(app, base_url="http://localhost") as client:
        yield client, app.state.tasks, app.state.engine


def settled(svc, task_id, expected):
    svc.manager._observer.join(4)
    assert not svc.manager._observer.is_alive()
    assert svc.manager.active_runtime is None
    task = svc.detail(task_id)
    assert task["status"] == expected
    return task


@pytest.mark.parametrize("failure", [False, True])
def test_commit_audit_and_release(database_dsn, failure, caplog):
    worker = MockWorkerAgent(block=True, fail=failure)
    with application(database_dsn, scenario(worker=worker)) as (client, svc, engine):
        task_id = create(client)
        assert engine.active_runtime is None
        started = svc.control(task_id, "start")
        assert worker.entered.wait(1)
        rt = engine.active_runtime
        assert rt.run_id == started.run_id and rt.task_id == task_id
        worker.unblock()
        task = settled(svc, task_id, "failed" if failure else "completed")
        assert task["completed_at"] and not rt.thread.is_alive()
        assert engine.active_runtime is None
        with svc.repo.transaction() as conn:
            run = conn.execute("SELECT * FROM agent_runs WHERE id=%s", (rt.run_id,)).fetchone()
            assert run["max_workers"] == 3 and run["finished_at"]
            assert run["state"] == ("failed" if failure else "done")
        rows = svc.history(task_id, 0, 20)
        assert [r["metadata"]["action"] for r in rows] == ["create", "start", "result"]
        report = rows[-1]["metadata"]["execution"]
        assert report["source"] == "mock"
        assert report["records"] == report["completed"] == (0 if failure else 2)
        assert "PRIVATE" not in str(rows) + caplog.text
        assert client.post(f"/api/tasks/{task_id}/goals", json={"text": "late"}).status_code == 409


def test_shutdown_and_new_run(database_dsn):
    worker = MockWorkerAgent(block=True)
    with application(database_dsn, scenario(worker=worker)) as (client, svc, engine):
        task_id = create(client)
        old = svc.control(task_id, "start")
        assert worker.entered.wait(1)
        thread = engine.active_runtime.thread
    assert worker.cancelled.is_set() and not thread.is_alive()
    assert engine.closed and engine.active_runtime is None
    with application(database_dsn, scenario()) as (client, svc, engine):
        assert svc.detail(task_id)["status"] == "interrupted"
        assert engine.active_runtime is None
        assert svc.control(task_id, "resume").run_id != old.run_id
        settled(svc, task_id, "completed")


def test_commit_rollback_and_confirmation(database_dsn, monkeypatch):
    planner = MockPlannerAgent(wait=True)
    with application(database_dsn, scenario(planner=planner)) as (client, svc, engine):
        task_id = create(client)
        tx = svc.repo.transaction

        @contextmanager
        def rollback():
            with tx() as conn:
                yield conn
                raise psycopg.OperationalError("rollback")

        with monkeypatch.context() as patch:
            patch.setattr(svc.repo, "transaction", rollback)
            with pytest.raises(psycopg.OperationalError):
                svc.control(task_id, "start")
        assert not planner.entered.is_set() and engine.active_runtime is None
        assert svc.detail(task_id)["status"] == "created"

        @contextmanager
        def lost():
            with tx() as conn:
                yield conn
            raise psycopg.OperationalError("lost ack")

        with monkeypatch.context() as patch:
            patch.setattr(svc.repo, "transaction", lost)
            with pytest.raises(psycopg.OperationalError):
                svc.control(task_id, "start")
        assert planner.entered.wait(1)
        run = engine.active_runtime
        assert run.run_id == svc.detail(task_id)["run_id"]
        assert engine.notify(run.run_id)
        settled(svc, task_id, "completed")
        assert planner.events == ["start", "wake"]


@pytest.mark.parametrize("jump", [-3600, 3600])
def test_clock_jump_pause_and_reuse(database_dsn, monkeypatch, jump):
    planner = MockPlannerAgent(wait=True)
    with application(database_dsn, scenario(planner=planner)) as (client, svc, engine):
        first, other = create(client, 1), create(client)
        started = svc.control(first, "start")
        assert planner.entered.wait(1)
        rt = engine.active_runtime
        real = lifecycle.now

        def shifted():
            return real() + timedelta(seconds=jump)

        monkeypatch.setattr(lifecycle, "now", shifted)
        monkeypatch.setattr(service, "now", shifted)
        paused = svc.control(first, "pause")
        assert started.first_run_at <= paused.paused_at < started.deadline_at
        with pytest.raises(Conflict):
            svc.control(other, "start")
        assert not engine.notify(rt.run_id)
        before = monotonic()
        resumed = svc.control(first, "resume")
        assert engine.active_runtime is rt
        assert resumed.deadline_at > started.deadline_at
        task = settled(svc, first, "timeout")
        assert task["completed_at"] >= resumed.deadline_at
        assert monotonic() - before >= (paused.deadline_at - paused.paused_at).total_seconds()
        svc.control(other, "start")
        assert engine.active_runtime is not rt and not engine.notify(rt.run_id)
        svc.control(other, "stop", "finished")


def test_no_mock_loaded_by_default(client):
    task_id = create(client)
    svc = client.app.state.tasks
    svc.control(task_id, "start")
    rt = client.app.state.engine.active_runtime
    assert rt.agents is None
    assert not client.app.state.engine.notify(rt.run_id)
    svc.control(task_id, "stop", "finished")
    assert "execution" not in svc.history(task_id, 0, 20)[-1]["metadata"]


def test_terminal_transaction_retry(database_dsn, monkeypatch):
    worker = MockWorkerAgent(block=True)
    with application(database_dsn, scenario(worker=worker)) as (client, svc, engine):
        task_id = create(client)
        svc.control(task_id, "start")
        assert worker.entered.wait(1)
        audit = svc.repo.audit
        attempts = []

        def fail_once(conn, task, action, *args, **kwargs):
            audit(conn, task, action, *args, **kwargs)
            if action == "result":
                attempts.append(task.run_id)
                if len(attempts) == 1:
                    raise psycopg.OperationalError("rollback")

        monkeypatch.setattr(svc.repo, "audit", fail_once)
        worker.unblock()
        task = settled(svc, task_id, "completed")
        assert attempts == [task["run_id"]] * 2
        rows = svc.history(task_id, 0, 20)
        assert len(rows) == 3 and rows[-1]["metadata"]["execution"]["completed"] == 2
        assert sorted(worker.seen) == [1, 2]


def test_delayed_cancel_keeps_reason(database_dsn):
    from pentora.tasks.lifecycle import ExecutionError
    worker = MockWorkerAgent(block=True, slow_cancel=True)
    with application(database_dsn, scenario(worker=worker)) as (client, svc, engine):
        task_id, other = create(client), create(client)
        svc.control(task_id, "start")
        assert worker.entered.wait(1)
        try:
            with pytest.raises(ExecutionError):
                svc.control(task_id, "stop", "operator")
            assert worker.cancelled.is_set()
            with pytest.raises(Conflict):
                svc.control(other, "start")
        finally:
            worker.unblock()
        assert settled(svc, task_id, "stopped")["end_reason"] == "operator"


def test_stop_races_completion_once(database_dsn):
    import asyncio
    from threading import Barrier

    barrier = Barrier(2, timeout=3)

    class RacingWorker(MockWorkerAgent):
        async def check(self, work_id):
            await asyncio.to_thread(barrier.wait)
            return await super().check(work_id)

    agents = scenario(planner=MockPlannerAgent((1,)), worker=RacingWorker())
    with application(database_dsn, agents) as (client, svc, engine):
        task_id = create(client)
        svc.control(task_id, "start")
        barrier.wait()
        try:
            status = svc.control(task_id, "stop", "operator").status
        except Conflict:
            status = None
        svc.manager._observer.join(3)
        task = svc.detail(task_id)
        assert task["status"] in ("completed", "stopped")
        assert status is None or task["status"] == status
        assert engine.active_runtime is svc.manager.active_runtime is None
        history = svc.history(task_id, 0, 20)
        terminal = [r for r in history if r["metadata"]["action"] in ("result", "stop")
                    and not r["is_error"]]
        assert len(terminal) == 1
        assert terminal[0]["metadata"]["status"] == task["status"]


def test_pause_resume_rollback_keeps_work_gated(database_dsn, monkeypatch):
    planner = MockPlannerAgent(wait=True)
    with application(database_dsn, scenario(planner=planner)) as (client, svc, engine):
        task_id = create(client, 10)
        run = svc.control(task_id, "start")
        assert planner.entered.wait(1)
        rt = engine.active_runtime
        original = svc.repo.audit

        def fail(conn, task, action, *args, **kwargs):
            original(conn, task, action, *args, **kwargs)
            raise psycopg.OperationalError("rollback")

        for action, expected in (("pause", "running"), ("resume", "paused")):
            with monkeypatch.context() as patch:
                patch.setattr(svc.repo, "audit", fail)
                with pytest.raises(psycopg.OperationalError):
                    svc.control(task_id, action)
            assert engine.active_runtime is rt and rt.state == expected
            assert svc.detail(task_id)["status"] == expected
            assert rt.gate.is_set() == (expected == "running")
            if action == "pause":
                svc.control(task_id, "pause")
        assert not engine.notify(run.run_id)
        svc.control(task_id, "resume")
        assert engine.notify(run.run_id)
        settled(svc, task_id, "completed")
