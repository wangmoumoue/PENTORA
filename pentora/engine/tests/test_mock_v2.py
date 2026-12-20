"""Mock 2.0 的调用与资源边界。使用真实应用服务和本地合成文档。"""

import asyncio
from concurrent.futures import Future
from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from threading import Event

import psycopg
import pytest
from pydantic import ValidationError

from pentora.engine import CheckResult, Engine, EngineEvent
from pentora.graphs.exploration.models import GoalWrite
from pentora.tasks.lifecycle import Conflict
from .mocks import MockPlannerAgent, MockWorkerAgent, scenario
from .mocks.main import MockMainAgent, MockQuery
from .test_business import documents, snapshots
from .test_integration import create, settled


def session(app, *ids):
    return MockMainAgent(app.tasks, app.exploration, app.assets, app.findings, allowed_tasks=ids)


def check_exit(app, rt):
    assert app.engine.active_runtime is None and app.tasks.manager.active_runtime is None
    assert not rt.thread.is_alive() and rt.loop.is_closed()
    assert not rt.active_work and all(h.done() for h in rt.loop_handles)
    assert rt.agents.worker.active == 0


def test_parallel_documents_and_sessions(database_dsn, monkeypatch):
    entered = {n: Event() for n in ("sample-a", "sample-b", "sample-c")}
    release = {n: Future() for n in entered}
    connections = []
    connect = psycopg.connect

    def tracked(*args, **kwargs):
        conn = connect(*args, **kwargs)
        connections.append(conn)
        return conn

    monkeypatch.setattr(psycopg, "connect", tracked)

    async def checkpoint(stage, work_id, sample):
        if stage == "entered":
            entered[sample.name].set()
            await asyncio.wrap_future(release[sample.name])

    async def exercise(client, app):
        tid = create(client)
        main = session(app, tid)
        run = app.tasks.control(tid, "start").run_id
        rt = app.engine.active_runtime
        worker, planner = rt.agents.worker, rt.agents.planner
        try:
            assert entered["sample-a"].wait(3) and entered["sample-b"].wait(3)
            assert not entered["sample-c"].is_set()
            assert worker.active == worker.peak == len(rt.active_work) == 2
            batch = planner.published
            a, b, c = batch
            with pytest.raises(TypeError):
                batch[a] = batch[b]
            with pytest.raises(FrozenInstanceError):
                batch[b].content = "changed"
            assert rt.agents.goals.reference.node_id == batch[a].goal_id
            assert rt.agents.goals.reference.run_id == run
            assert rt.agents.goals.goal_id == batch[b].goal_id
            assert await rt.agents.goals.goals() == ("模拟文档核对",)
            with pytest.raises(Conflict):
                await planner.plan(EngineEvent(run, "wake"), ("模拟文档核对",))
            with pytest.raises(Conflict):
                await planner.plan(EngineEvent(run + 1, "start"), ("模拟文档核对",))
            with pytest.raises(Conflict):
                await worker.process(0)
            ticket = main.submit(MockQuery(task_id=tid, request_id="read", kind="work", record_id=b))
            reply = await main.wait(ticket, 3)
            assert reply["data"] == dict(work_id=b, state="open", task_status="running", run_id=run)
            ticket = main.submit(MockQuery(task_id=tid, request_id="cancel"))
            assert main.cancel(tid, ticket.turn_id)
            assert (await main.wait(ticket, 3))["status"] == "cancelled"
            assert rt.state == "running" and worker.active == 2
            assert not app.engine.notify(run)
            release["sample-b"].set_result(None)
            assert entered["sample-c"].wait(3)
            assert set(rt.active_work) == {a, c}
            assert worker.peak == 2 and rt.completed == 1
        finally:
            for future in release.values():
                if not future.done():
                    future.set_result(None)
            await main.close(3)
        settled(app.tasks, tid, "completed")
        check_exit(app, rt)
        assert worker.peak == 2 and sorted(worker.seen) == sorted(batch)
        assert rt.result.completed == rt.result.records == 3
        nodes = {n["id"]: n for n in app.exploration.list_nodes(tid)}
        assert len(nodes) == 9
        for work_id, sample in batch.items():
            intent = nodes[work_id]["payload"]
            fact = nodes[intent["fact_id"]]["payload"]
            assert intent["document"] == fact["document"] == sample.name
            assert fact["intent_id"] == work_id
            assert fact["title_present"] is (work_id != b)
            assert ("finding_id" in intent) is (work_id == b)
        assert len(snapshots(client, tid)) == 1

    with documents(database_dsn, workers=2, third=True, checkpoint=checkpoint) as args:
        asyncio.run(exercise(*args))
    assert connections and all(c.closed for c in connections)


def test_stop_between_commit_and_receipt(database_dsn):
    committed, cancelled, cleanup = Event(), Event(), Future()

    async def checkpoint(stage, work_id, sample):
        if stage == "committed" and sample.name == "sample-b":
            committed.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cancelled.set()
                await asyncio.wrap_future(cleanup)
                raise

    async def exercise(client, app):
        tid, other = create(client), create(client)
        run = app.tasks.control(tid, "start").run_id
        rt = app.engine.active_runtime
        assert committed.wait(3)
        assert rt.completed == 1 and len(snapshots(client, tid)) == 1
        assert [n["state"] for n in app.exploration.list_nodes(tid)
                if n["kind"] == "intent"] == ["done", "done"]
        stop = asyncio.create_task(asyncio.to_thread(app.tasks.control, tid, "stop", "停止核对"))
        try:
            assert await asyncio.to_thread(cancelled.wait, 3)
            assert rt.thread.is_alive() and app.engine.active_runtime is rt
            assert app.tasks.manager.active_runtime.run_id == run
            # 不等待命令锁超时，直接验证引擎仍拒绝第二次启动。
            with pytest.raises(RuntimeError, match="engine unavailable"):
                app.engine.start(other, run + 1, None)
        finally:
            cleanup.set_result(None)
        await stop
        settled(app.tasks, tid, "stopped")
        check_exit(app, rt)
        assert rt.result.completed == rt.result.records == 1
        assert len(app.findings.list(tid)) == len(snapshots(client, tid)) == 1
        assert app.tasks.history(tid, 0, 20)[-1]["metadata"]["execution"]["completed"] == 1

    with documents(database_dsn, checkpoint=checkpoint) as args:
        asyncio.run(exercise(*args))


def test_plan_rollback(database_dsn, monkeypatch):
    with documents(database_dsn, wait=True) as (client, app):
        tid = create(client)
        run = app.tasks.control(tid, "start").run_id
        rt = app.engine.active_runtime
        assert rt.agents.planner.entered.wait(3)
        original = app.exploration.add_edge
        edges = []

        def fail_after_second(*args, **kwargs):
            edges.append(original(*args, **kwargs))
            if len(edges) == 2:
                raise RuntimeError("after second edge")
            return edges[-1]

        monkeypatch.setattr(app.exploration, "add_edge", fail_after_second)
        app.tasks.control(tid, "pause")
        assert app.tasks.control(tid, "resume").run_id == run
        assert app.engine.notify(run)
        settled(app.tasks, tid, "failed")
        assert len(edges) == 2 and not app.exploration.list_edges(tid)
        assert [n["kind"] for n in app.exploration.list_nodes(tid)] == ["fact", "goal"]
        assert not rt.agents.planner.published and not rt.agents.worker.seen
        check_exit(app, rt)


def test_read_only_turns(database_dsn, monkeypatch):
    async def exercise(client, app):
        tid, other = create(client), create(client)
        app.exploration.create_session(tid)
        main = session(app, tid)
        query = MockQuery(task_id=tid, request_id="init", segment=1)
        with pytest.raises(ValidationError):
            MockQuery(task_id=tid, request_id="stop", kind="stop")
        with pytest.raises(ValidationError):
            MockQuery(task_id=tid, request_id="read", action="pause")
        with pytest.raises(PermissionError):
            main.submit(MockQuery(task_id=other, request_id="wrong"))
        assert (await main.wait(main.submit(query)))["data"]["task_status"] == "created"
        assert app.engine.active_runtime is app.tasks.manager.active_runtime is None
        bad = MockQuery(task_id=tid, request_id="missing", segment=2)
        assert (await main.wait(main.submit(bad)))["status"] == "unavailable"
        entered, release, exited = Event(), Event(), Event()
        original = app.tasks.detail

        def held(task_id):
            entered.set()
            try:
                assert release.wait(5)
                return original(task_id)
            finally:
                exited.set()

        with monkeypatch.context() as patch:
            patch.setattr(app.tasks, "detail", held)
            first = main.submit(query)
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                assert main.status(tid) == "reading"
                with pytest.raises(TimeoutError):
                    await main.wait(first, 0)
                with pytest.raises(Conflict):
                    main.submit(MockQuery(task_id=tid, request_id="busy"))
                assert main.cancel(tid, first.turn_id) and main.cancel(tid, first.turn_id)
                assert main.status(tid) == "cancelling" and not exited.is_set()
            finally:
                release.set()
            assert (await main.wait(first, 3))["status"] == "cancelled"
            assert exited.is_set() and main.status(tid) == "idle"
        second = main.submit(query)
        assert not main.cancel(tid, first.turn_id)
        assert (await main.wait(second, 3))["status"] == "ok"
        assert second.turn_id != first.turn_id
        with monkeypatch.context() as patch:
            def fail(_):
                raise RuntimeError("PRIVATE_SESSION")

            patch.setattr(app.tasks, "detail", fail)
            reply = await main.wait(main.submit(query), 3)
            assert reply["status"] == "failed" and "PRIVATE_SESSION" not in str(reply)
        assert main.status(tid) == "idle"
        app.tasks.delete(tid)
        assert (await main.wait(main.submit(query)))["status"] == "unavailable"
        await main.close()

    with documents(database_dsn) as args:
        asyncio.run(exercise(*args))


def test_stop_task_during_read_and_close(database_dsn, monkeypatch):
    async def exercise(client, app):
        tid = create(client)
        main = session(app, tid)
        app.tasks.control(tid, "start")
        rt = app.engine.active_runtime
        assert rt.agents.worker.entered.wait(3)
        entered, release = Event(), Event()
        counts = app.assets.counts

        def held(task_id):
            entered.set()
            assert release.wait(5)
            return counts(task_id)

        monkeypatch.setattr(app.assets, "counts", held)
        query = MockQuery(task_id=tid, request_id="counts", kind="assets")
        ticket = main.submit(query)
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            app.tasks.control(tid, "stop", "结束批次")
            settled(app.tasks, tid, "stopped")
            check_exit(app, rt)
            assert main.status(tid) == "reading"
        finally:
            release.set()
        reply = await main.wait(ticket, 3)
        assert reply["status"] == "stale" and reply["data"] == {}
        entered.clear()
        release.clear()
        ticket = main.submit(query)
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            with pytest.raises(TimeoutError):
                await main.close(0)
            assert main.status(tid) == "cancelling"
            with pytest.raises(Conflict):
                main.submit(query)
        finally:
            release.set()
        await main.close(3)
        assert (await main.wait(ticket))["status"] == "cancelled"
        assert main.status(tid) == "idle"
        with pytest.raises(Conflict):
            main.submit(query)
        await main.close()

    with documents(database_dsn, block=True) as args:
        asyncio.run(exercise(*args))


def test_consecutive_runs(database_dsn):
    async def exercise(client, app):
        ids = [create(client) for _ in range(4)]
        main = session(app, *ids)
        old = None
        for tid in ids:
            run = app.tasks.control(tid, "start").run_id
            rt = app.engine.active_runtime
            assert rt.agents.planner.entered.wait(3)
            if old:
                assert not app.engine.notify(old.run_id)
                assert old.agents.worker is not rt.agents.worker
                assert old.agents.goals.reference.task_id != tid
                old_work = next(iter(old.agents.planner.published))
                with pytest.raises(Conflict):
                    with app.tasks.run_transaction(tid, old.run_id):
                        pytest.fail("accepted stale run")
                ticket = main.submit(MockQuery(task_id=tid, kind="work", request_id="old", record_id=old_work))
                assert (await main.wait(ticket, 3))["status"] == "unavailable"
            app.tasks.control(tid, "pause")
            query = MockQuery(task_id=tid, request_id="status")
            assert (await main.wait(main.submit(query), 3))["data"]["task_status"] == "paused"
            assert app.tasks.control(tid, "resume").run_id == run
            assert app.engine.notify(run)
            settled(app.tasks, tid, "completed")
            check_exit(app, rt)
            finding, = app.findings.list(tid)
            for kind in ("summary", "history", "assets", "goals", "finding"):
                query = MockQuery(task_id=tid, kind=kind, request_id=kind,
                                  record_id=finding["id"] if kind == "finding" else None)
                reply = await main.wait(main.submit(query), 3)
                assert reply["status"] == "ok" and reply["source"] == "mock"
                assert reply["data"]["run_id"] == run and reply["data"]["task_status"] == "completed"
                if kind == "finding":
                    assert reply["data"]["verification_status"] == "unverified"
                if kind == "goals":
                    assert len(reply["data"]["goals"]) == 1
            ticket = main.submit(query)
            with pytest.raises(PermissionError):
                await session(app, tid).wait(ticket)
            assert (await main.wait(ticket, 3))["status"] == "ok"
            old = rt
        await main.close(3)

    with documents(database_dsn, workers=2, wait=True) as args:
        asyncio.run(exercise(*args))


@pytest.mark.parametrize("batch", [(1, 1), (True,), (-1,)])
def test_invalid_batch(batch):
    engine = Engine(None)
    agents = scenario(planner=MockPlannerAgent(batch))
    try:
        engine.start(1, 1, agents, deferred=True)
        engine.activate(1)
        assert engine.wait(1, 3).state == "failed"
        assert not agents.worker.seen
    finally:
        engine.close()


@pytest.mark.parametrize("result", [CheckResult(2, 1), CheckResult(1, -1), CheckResult(1, True)])
def test_invalid_receipt(result):
    class InvalidWorker(MockWorkerAgent):
        async def process(self, work_id):
            return result

    engine = Engine(None)
    try:
        engine.start(1, 1, scenario(planner=MockPlannerAgent((1,)), worker=InvalidWorker()), deferred=True)
        engine.activate(1)
        outcome = engine.wait(1, 3)
        assert outcome.state == "failed" and outcome.completed == outcome.records == 0
    finally:
        engine.close()


def test_gate_rollback_and_wake_merge(database_dsn, monkeypatch):
    with documents(database_dsn, wait=True) as (client, app):
        tid = create(client)
        repo = app.tasks.repo
        audit = repo.audit
        aborted = []

        def reject(conn, task, action, *args, **kwargs):
            audit(conn, task, action, *args, **kwargs)
            if action == "start":
                rt = app.engine.active_runtime
                aborted.append(rt)
                assert not rt.gate.is_set() and not rt.committed
                with pytest.raises(Conflict):
                    _ = rt.agents.goals.reference
                raise psycopg.OperationalError("start rollback")

        with monkeypatch.context() as patch:
            patch.setattr(repo, "audit", reject)
            with pytest.raises(psycopg.OperationalError):
                app.tasks.control(tid, "start")
        stale, = aborted
        assert not stale.agents.planner.events and not stale.agents.worker.seen
        assert [n["state"] for n in app.exploration.list_nodes(tid)] == ["origin"]
        assert app.tasks.detail(tid)["status"] == "created"
        run = app.tasks.control(tid, "start").run_id
        rt = app.engine.active_runtime
        assert rt.agents.planner.entered.wait(3)
        assert run != stale.run_id and not app.engine.notify(stale.run_id)

        def burst():
            # 在同一事件循环回调中连续到达，避免消费者在两次投递间运行。
            return rt.wake(), rt.wake(), rt.event_queue.qsize()

        assert app.engine._call(rt, burst) == (True, True, 1)
        settled(app.tasks, tid, "completed")
        assert rt.agents.planner.events == ["start", "wake"]
        assert rt.event_queue.empty() and len(app.exploration.list_nodes(tid)) == 7
        check_exit(app, rt)


def test_final_commit_lost_ack(database_dsn, monkeypatch):
    with documents(database_dsn, block=True) as (client, app):
        tid = create(client)
        run = app.tasks.control(tid, "start").run_id
        rt = app.engine.active_runtime
        assert rt.agents.worker.entered.wait(3)
        repo = app.tasks.repo
        transaction, audit = repo.transaction, repo.audit
        attempts = []

        def mark_result(conn, task, action, *args, **kwargs):
            audit(conn, task, action, *args, **kwargs)
            if action == "result":
                attempts.append(conn)

        @contextmanager
        def lose_ack():
            with transaction() as conn:
                yield conn
            if attempts and attempts[0] is conn:
                raise psycopg.OperationalError("lost result confirmation")

        monkeypatch.setattr(repo, "audit", mark_result)
        monkeypatch.setattr(repo, "transaction", lose_ack)
        rt.agents.worker.unblock()
        settled(app.tasks, tid, "completed")
        assert len(attempts) == 1 and attempts[0].closed
        history = [r["metadata"] for r in app.tasks.history(tid, 0, 20)]
        assert [r["action"] for r in history] == ["create", "start", "result"]
        assert history[-1]["run_id"] == run and history[-1]["execution"]["completed"] == 2
        assert len(app.exploration.list_nodes(tid)) == 7
        assert len(snapshots(client, tid)) == 1
        check_exit(app, rt)


def test_same_title_does_not_reassign_work(database_dsn):
    with documents(database_dsn, wait=True) as (client, app):
        tid = create(client)
        run = app.tasks.control(tid, "start").run_id
        rt = app.engine.active_runtime
        assert rt.agents.planner.entered.wait(3)
        ref = rt.agents.goals.reference
        human = app.exploration.add_goal(tid, GoalWrite(text=ref.text))
        assert int(human["id"]) != ref.node_id
        assert app.engine.notify(run)
        settled(app.tasks, tid, "completed")
        intents = [n for n in app.exploration.list_nodes(tid) if n["kind"] == "intent"]
        assert len(intents) == 2 and all(n["payload"]["goal_id"] == ref.node_id for n in intents)
        parents = {e["src_id"] for e in app.exploration.list_edges(tid)
                   if e["dst_id"] in rt.agents.planner.published and e["rel"] == "spawns"}
        assert parents == {ref.node_id}
        check_exit(app, rt)


def test_stop_after_wake_before_dispatch(database_dsn):
    with documents(database_dsn, wait=True) as (client, app):
        tid = create(client)
        app.tasks.control(tid, "start")
        rt = app.engine.active_runtime
        assert rt.agents.planner.entered.wait(3)

        def wake_and_end():
            accepted = rt.wake()
            rt.finish("stopped")
            return accepted

        assert app.engine._call(rt, wake_and_end)
        settled(app.tasks, tid, "stopped")
        assert rt.agents.planner.events == ["start"]
        assert not rt.agents.worker.seen and not rt.agents.planner.published
        assert [n["kind"] for n in app.exploration.list_nodes(tid)] == ["fact", "goal"]
        check_exit(app, rt)
