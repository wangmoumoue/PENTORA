"""引擎冻结回归用例，覆盖授权、时钟、跨线程调用和退出责任。"""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Timer

import pytest

from pentora.engine import Engine, EngineConfig
from pentora.engine.engine import ControlUnknown
from pentora.tasks.lifecycle import Conflict, ExecutionError
from .mocks import MockPlannerAgent, MockWorkerAgent, scenario
from .test_integration import application, create, settled


def revoke(client, svc, task_id):
    scope_id = svc.detail(task_id)["scope"][0]["id"]
    response = client.delete(f"/api/tasks/{task_id}/scope/{scope_id}")
    assert response.status_code == 204
    assert not svc.detail(task_id)["scope"]


def test_revocation_during_drain(database_dsn):
    """三项占满 Worker，第四项在撤销时尚未开始。"""
    worker = MockWorkerAgent(block=True, threshold=3)
    agents = scenario(planner=MockPlannerAgent((1, 2, 3, 4)), worker=worker)
    with application(database_dsn, agents) as (client, svc, engine):
        tid = create(client)
        svc.control(tid, "start")
        rt = svc.manager.active_runtime
        run = engine.active_runtime
        try:
            assert worker.entered.wait(2) and worker.seen == [1, 2, 3]
            revoke(client, svc, tid)
            rt.observer.join(6)
            assert not rt.observer.is_alive()
            print("after revoke", rt.retries, run.state, run.gate.is_set(), rt.intent)
        finally:
            if worker.active:
                worker.unblock()
        rt.handle.join(2)
        assert not rt.handle.is_alive()
        print("before manual reconcile", svc.detail(tid)["status"], run.state, worker.seen)
        svc.reconcile()
        print("after manual reconcile", svc.detail(tid)["status"])
        assert 4 not in worker.seen
        assert svc.detail(tid)["end_reason"] == "authorization revoked"
        assert run.state == "stopped" and engine.active_runtime is None


@pytest.mark.parametrize("action", ["start", "resume"])
def test_revocation_before_commit(database_dsn, monkeypatch, action):
    """在真实数据库最终提交前插入另一个客户端的范围删除。"""
    worker = MockWorkerAgent()
    planner = MockPlannerAgent(wait=action == "resume")
    with application(database_dsn, scenario(planner=planner, worker=worker)) as (client, svc, engine):
        tid = create(client)
        if action == "resume":
            svc.control(tid, "start")
            assert planner.entered.wait(2)
            svc.control(tid, "pause")
        commit = svc._commit
        reached = Event()
        proceed = Event()

        def gated(before, op, *args, **kwargs):
            if op == action:
                reached.set()
                assert proceed.wait(5)
            return commit(before, op, *args, **kwargs)

        monkeypatch.setattr(svc, "_commit", gated)
        with ThreadPoolExecutor(1) as pool:
            request = pool.submit(client.post, f"/api/tasks/{tid}/{action}")
            try:
                assert reached.wait(2)
                assert not engine.active_runtime.gate.is_set()
                revoke(client, svc, tid)
            finally:
                proceed.set()
            response = request.result(3)
        if response.is_success:
            if action == "resume":
                engine.notify(response.json()["run_id"])
            svc.manager._observer.join(3)
        print(action, response.status_code, worker.seen, svc.detail(tid)["status"])
        assert worker.seen == []
        assert response.status_code == 403
        assert svc.detail(tid)["status"] == ("paused" if action == "resume" else "created")


@pytest.mark.parametrize("batch", [None, (), (1,)])
def test_cancel_ack_planner_exit(batch):
    """模拟组件在收到取消后已经完成清理并返回决策。"""
    entered, returned = Event(), Event()

    class Planner:
        async def plan(self, event, goals):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                returned.set()
                return batch

    engine = Engine(None, config=EngineConfig(control_timeout=.25))
    thread = engine.start(1, 1, scenario(planner=Planner()))
    rt = engine.active_runtime
    try:
        assert entered.wait(2)
        try:
            engine.stop(1)
        except TimeoutError:
            pass
        assert returned.is_set()
        if thread.is_alive():
            planner = rt.loop_handles[0]
            print("after cancellation", rt.state, rt.gate.is_set(),
                  planner.get_coro().cr_await.cr_code.co_name)
        assert not thread.is_alive()
    finally:
        # 清理探针造成的等待，避免干扰其他用例。
        if thread.is_alive():
            rt.loop.call_soon_threadsafe(rt.loop_handles[0].cancel)
        engine.close()
        assert not thread.is_alive()


def test_stale_relative_budget(database_dsn, monkeypatch):
    """只延迟一次预算交付，使用真实截止时间作为同步点。"""
    worker = MockWorkerAgent()
    with application(database_dsn, scenario(worker=worker)) as (client, svc, engine):
        tid = create(client, 1)
        invoke = svc.manager.invoke
        delayed = Event()

        def dispatch(rt, method, *args):
            if method == "sync_budget" and not delayed.is_set():
                deadline = svc.detail(tid)["deadline_at"]
                timer = Timer(max(0, (deadline - rt.current_time()).total_seconds()), delayed.set)
                timer.start()
                timer.join(3)
                assert delayed.is_set() and rt.current_time() >= deadline
                assert not engine.active_runtime.gate.is_set()
                print("already due, seconds passed to control", args[0])
            return invoke(rt, method, *args)

        monkeypatch.setattr(svc.manager, "invoke", dispatch)
        svc.control(tid, "start")
        svc.manager._observer.join(4)
        print("after deadline", worker.seen, svc.detail(tid)["status"])
        assert not worker.seen and svc.detail(tid)["status"] == "timeout"


def test_notification_consumption():
    """单批次已确定，后续通知必须拒绝且不积压。"""
    worker = MockWorkerAgent(block=True)
    agents = scenario(worker=worker)
    engine = Engine(None)
    try:
        engine.start(1, 1, agents)
        assert worker.entered.wait(2)
        assert not engine.notify(1) and not engine.notify(1)
        worker.unblock()
        assert engine.wait(1, 2).state == "completed"
        rt = engine.active_runtime
        print("wake backlog", rt.event_queue.qsize(), agents.planner.events)
        assert rt.event_queue.qsize() == 0 and agents.planner.events == ["start"]
    finally:
        engine.close()


def test_unstarted_future_timeout():
    """让控制回调在 Future 超时前没有调度机会，随后插入队尾屏障。"""
    engine = Engine(None, config=EngineConfig(control_timeout=.15))
    planner = MockPlannerAgent(wait=True)
    entered, proceed, drained = Event(), Event(), Event()

    def occupy():
        entered.set()
        assert proceed.wait(3)

    try:
        engine.start(1, 1, scenario(planner=planner))
        assert planner.entered.wait(2)
        rt = engine.active_runtime
        rt.loop.call_soon_threadsafe(occupy)
        assert entered.wait(2)
        with pytest.raises(TimeoutError):
            engine.pause(1)
        rt.loop.call_soon_threadsafe(drained.set)
        proceed.set()
        assert drained.wait(2)
        assert rt.state == "running" and rt.gate.is_set()
    finally:
        proceed.set()
        engine.close()


def test_late_result_and_stale_control(database_dsn):
    planner = MockPlannerAgent(wait=True)
    with application(database_dsn, scenario(planner=planner)) as (client, svc, engine):
        first, second = create(client), create(client)
        a = svc.control(first, "start")
        old = svc.manager.active_runtime
        svc.control(first, "stop", "operator")
        b = svc.control(second, "start")
        active = engine.active_runtime
        assert b.run_id != a.run_id
        assert not old.handle.is_alive() and old.closed
        assert not engine.notify(a.run_id)
        for op in (old.control.pause, old.control.stop, old.control.resume):
            with pytest.raises(RuntimeError):
                op()
        svc.feedback(first, a.run_id, "failed")
        svc.feedback(second, a.run_id, "failed")
        assert engine.active_runtime is active and active.run_id == b.run_id
        assert svc.detail(second)["status"] == "running"
        svc.control(second, "stop", "operator")


def test_idle_slot(client):
    a, b = create(client), create(client)
    svc = client.app.state.tasks
    run = svc.control(a, "start")
    rt = client.app.state.engine.active_runtime
    assert rt.agents is None and rt.timeout_handle is None
    assert client.app.state.engine.get_status(run.run_id)["waiting_for_components"]
    assert run.deadline_at is None and not client.app.state.engine.notify(run.run_id)
    with pytest.raises(Conflict):
        svc.control(b, "start")
    svc.control(a, "stop", "operator")



def test_exit_after_retry_exhaustion(database_dsn, monkeypatch):
    """跨过三次观察周期仍保持原观察者，实际退出后无需手工复核。"""
    worker = MockWorkerAgent(block=True, slow_cancel=True)
    with application(database_dsn, scenario(worker=worker)) as (client, svc, engine):
        a, b = create(client), create(client)
        svc.control(a, "start")
        rt = svc.manager.active_runtime
        assert worker.entered.wait(2)
        try:
            with pytest.raises(ExecutionError):
                svc.control(a, "stop", "operator")
            assert worker.cancelled.wait(2)
            from threading import current_thread
            observed = Event()
            original = rt.handle.join
            checks = []

            def observe_join(timeout=None):
                original(timeout)
                if current_thread() is rt.observer:
                    checks.append(rt.retries)
                    if len(checks) >= 4:
                        observed.set()

            monkeypatch.setattr(rt.handle, "join", observe_join)
            assert observed.wait(5) and rt.observer.is_alive()
            assert not any(checks)
            assert rt.handle.is_alive()
            assert svc.manager.active_runtime is rt
        finally:
            worker.unblock()
        rt.handle.join(3)
        assert not rt.handle.is_alive()
        rt.observer.join(2)
        status = svc.detail(a)["status"]
        retry = client.post(f"/api/tasks/{a}/stop", json={"reason": "retry"})
        other = client.post(f"/api/tasks/{b}/start")
        print("delayed exit", rt.retries, rt.observer.is_alive(), rt.control.status(),
              status, retry.status_code, other.status_code)
        assert svc.detail(a)["end_reason"] == "operator"
        assert status == "stopped" and retry.status_code == 409 and other.status_code == 200



def test_started_future_timeout(monkeypatch):
    """对照未调度的 Future，在控制操作进入回调后冻结它。"""
    engine = Engine(None, config=EngineConfig(control_timeout=.15))
    engine.start(1, 1, scenario(planner=MockPlannerAgent(wait=True)))
    rt = engine.active_runtime
    entered, proceed = Event(), Event()
    pause = rt.pause

    def slow():
        entered.set()
        assert proceed.wait(3)
        pause()

    monkeypatch.setattr(rt, "pause", slow)
    try:
        with ThreadPoolExecutor(1) as pool:
            call = pool.submit(engine.pause, 1)
            assert entered.wait(2)
            with pytest.raises(ControlUnknown) as unknown:
                call.result(2)
            assert call.done()
            proceed.set()
        assert unknown.value.future.result(2) is None
        assert rt.paused.wait(2)
        print("started callback after timeout", rt.state)
    finally:
        proceed.set()
        engine.close()


def test_delayed_outer_pause_reconciles(database_dsn, monkeypatch):
    """同一类迟到事件经任务层处理时，验证补偿可恢复持久化状态。"""
    with application(database_dsn, scenario(planner=MockPlannerAgent(wait=True))) as (client, svc, engine):
        tid = create(client)
        svc.control(tid, "start")
        rt = svc.manager.active_runtime
        entered, proceed = Event(), Event()
        original = rt.control.pause

        def late():
            entered.set()
            assert proceed.wait(4)
            original()

        monkeypatch.setattr(rt.control, "pause", late)
        try:
            with pytest.raises(ExecutionError):
                svc.control(tid, "pause")
            assert entered.is_set() and rt.operation.is_alive()
            pending = rt.operation
        finally:
            proceed.set()
        pending.join(2)
        svc.reconcile()
        assert svc.detail(tid)["status"] == engine.active_runtime.state == "running"
        assert not rt.last_error and engine.active_runtime.gate.is_set()
        svc.control(tid, "stop", "test")


def test_deletion_rollback_real_agent(database_dsn, monkeypatch):
    import psycopg
    worker = MockWorkerAgent(block=True)
    with application(database_dsn, scenario(worker=worker)) as (client, svc, engine):
        tid = create(client)
        svc.control(tid, "start")
        rt = svc.manager.active_runtime
        assert worker.entered.wait(2)
        original = svc.repo.delete

        def fault(conn, task):
            original(conn, task)
            raise psycopg.OperationalError("synthetic rollback")

        with monkeypatch.context() as patch:
            patch.setattr(svc.repo, "delete", fault)
            with pytest.raises(psycopg.OperationalError):
                svc.delete(tid)
        settled(svc, tid, "stopped")
        assert rt.closed and not rt.handle.is_alive() and engine.active_runtime is None
        history = svc.history(tid, 0, 30)
        assert [row["metadata"]["action"] for row in history] == ["create", "start", "stop"]
        assert history[-1]["metadata"]["execution"]["source"] == "mock"
        svc.delete(tid)
        assert client.get(f"/api/tasks/{tid}").status_code == 404


def test_monotonic_projection(database_dsn, monkeypatch):
    from datetime import timedelta
    from pentora.tasks import runtime, lifecycle, service
    with application(database_dsn, scenario(planner=MockPlannerAgent(wait=True))) as (client, svc, engine):
        tid = create(client, 90)
        start = svc.control(tid, "start")
        rt = svc.manager.active_runtime
        tick = rt.tick_origin
        clock = [tick + 12]
        with monkeypatch.context() as patch:
            patch.setattr(runtime, "monotonic", lambda: clock[0])
            patch.setattr(lifecycle, "now", lambda: rt.utc_origin - timedelta(hours=2))
            patch.setattr(service, "now", lifecycle.now)
            pause = svc.control(tid, "pause")
            assert pause.paused_at == rt.utc_origin + timedelta(seconds=12)
            assert engine.active_runtime.timeout_handle is None
            clock[0] += 30
            resumed = svc.control(tid, "resume")
            assert resumed.deadline_at == start.deadline_at + timedelta(seconds=30)
            assert resumed.first_run_at == start.first_run_at
            assert (resumed.deadline_at - rt.current_time()) == (pause.deadline_at - pause.paused_at)
            clock[0] += 1
            task = svc.control(tid, "stop", "test")
            assert task.completed_at == rt.utc_origin + timedelta(seconds=43)
        with svc.repo.read_connection() as conn:
            run = conn.execute("SELECT finished_at FROM agent_runs WHERE id=%s",
                               (rt.run_id,)).fetchone()
            assert run["finished_at"] == task.completed_at


def test_missing_source_on_worker_payload():
    """记录默认标识的真实语义，不伪造业务证据。"""
    from pentora.engine import CheckResult
    assert CheckResult(1, 0).source == "mock"


def test_worker_mismatched_source(database_dsn):
    from pentora.engine import CheckResult

    class BadWorker:
        async def check(self, work_id):
            return CheckResult(work_id, 1, "unexpected")

    with application(database_dsn, scenario(worker=BadWorker())) as (client, svc, engine):
        tid = create(client)
        svc.control(tid, "start")
        settled(svc, tid, "failed")
        summary = svc.history(tid, 0, 30)[-1]["metadata"]["execution"]
        assert summary == dict(source="mock", completed=0, records=0, error="loop_failed")



def test_graph_guards_after_real_engine(database_dsn):
    worker = MockWorkerAgent(block=True)
    with application(database_dsn, scenario(worker=worker)) as (client, svc, engine):
        tid = create(client)
        url = f"/api/tasks/{tid}"
        svc.control(tid, "start")
        assert worker.entered.wait(2)
        original = svc.detail(tid)["scope"]
        response = client.post("/api/assets", json={"task_id": tid, "assets": [
            {"type": "root_domain", "domain": f"synthetic-{tid}.org"}]})
        response.raise_for_status()
        aid = response.json()["results"][0]["id"]
        assert svc.detail(tid)["scope"] == original
        body = {"kind": "fact", "state": "confirmed", "anchor_asset_ids": [aid]}
        node_id = client.post(url + "/exploration/nodes", json=body).json()["id"]
        node = url + f"/exploration/nodes/{node_id}"
        worker.unblock()
        settled(svc, tid, "completed")
        assert client.delete(url + f"/assets/{aid}").status_code == 409
        assert client.delete(node + f"/anchors/{aid}").status_code == 409
        assert client.request("DELETE", "/api/assets", json={"ids": [aid]}).status_code == 409
        assert len(client.get(node + "/anchors").json()) == 1
        assert engine.asset_service.counts(tid)["root_domain"] == 1


def test_scope_probe_offline(database_dsn, monkeypatch):
    """只让授权查询不可用，正常观察其他事务和工作入口。"""
    import psycopg
    worker = MockWorkerAgent(block=True, threshold=3)
    agents = scenario(planner=MockPlannerAgent((1, 2, 3, 4)), worker=worker)
    with application(database_dsn, agents) as (client, svc, engine):
        tid = create(client)
        svc.control(tid, "start")
        rt = svc.manager.active_runtime
        assert worker.entered.wait(2)

        def offline(*args):
            raise psycopg.OperationalError("synthetic outage")

        with monkeypatch.context() as patch:
            patch.setattr(svc.repo, "approved", offline)
            rt.observer.join(6)
            assert not rt.observer.is_alive() and not rt.handle.is_alive()
            assert engine.active_runtime is None
            assert svc.detail(tid)["end_reason"] == "authorization unavailable"
            if worker.active:
                worker.unblock()
            rt.handle.join(2)
            seen_offline = worker.seen.copy()
        svc.reconcile()
        assert 4 not in seen_offline
        assert svc.detail(tid)["status"] == "failed"



def test_revoked_after_commit_before_gate(database_dsn, monkeypatch):
    """提交成功到实际放行之间发生撤销，不能调用模拟组件。"""
    planner = MockPlannerAgent()
    worker = MockWorkerAgent()
    with application(database_dsn, scenario(planner=planner, worker=worker)) as (client, svc, engine):
        tid = create(client)
        invoke = svc.manager.invoke

        def dispatch(rt, method, *args):
            if method == "sync_budget":
                assert svc.detail(tid)["status"] == "running"
                assert not engine.active_runtime.gate.is_set()
                revoke(client, svc, tid)
            return invoke(rt, method, *args)

        monkeypatch.setattr(svc.manager, "invoke", dispatch)
        svc.control(tid, "start")
        result = settled(svc, tid, "stopped")
        assert result["end_reason"] == "authorization revoked"
        assert not planner.entered.is_set() and not worker.seen


def test_notification_accepted_only_while_waiting():
    engine = Engine(None)
    planner = MockPlannerAgent(wait=True)
    try:
        engine.start(1, 1, scenario(planner=planner), deferred=True)
        assert not engine.notify(1)
        engine.activate(1)
        assert planner.entered.wait(2)
        assert engine.notify(1)
        assert engine.wait(1, 2).completed == 2
        assert planner.events == ["start", "wake"] and not engine.notify(1)
    finally:
        engine.close()



def test_revoked_between_jobs_without_observer(database_dsn):
    """观察线程不能取得命令锁时，工作入口仍须独立核对授权。"""
    worker = MockWorkerAgent(block=True, threshold=3)
    agents = scenario(planner=MockPlannerAgent((1, 2, 3, 4)), worker=worker)
    with application(database_dsn, agents) as (client, svc, engine):
        tid = create(client)
        svc.control(tid, "start")
        assert worker.entered.wait(2)
        rt = svc.manager.active_runtime
        with svc.manager.command():
            revoke(client, svc, tid)
            worker.unblock()
            rt.handle.join(3)
            assert not rt.handle.is_alive() and worker.seen == [1, 2, 3]
        assert settled(svc, tid, "stopped")["end_reason"] == "authorization revoked"


def test_control_unknown_retains_operation(database_dsn, monkeypatch):
    """内层回调已开始、外层又超时，禁止重叠控制并等待持久状态复核。"""
    with application(database_dsn, scenario(planner=MockPlannerAgent(wait=True))) as (client, svc, engine):
        tid = create(client)
        svc.control(tid, "start")
        rt, run = svc.manager.active_runtime, engine.active_runtime
        entered, proceed = Event(), Event()
        original = run.pause

        def slow():
            entered.set()
            assert proceed.wait(4)
            original()

        monkeypatch.setattr(run, "pause", slow)
        try:
            with pytest.raises(ExecutionError, match="timeout"):
                svc.control(tid, "pause")
            pending = rt.operation
            assert entered.is_set() and pending.is_alive()
            with pytest.raises(ExecutionError):
                svc.control(tid, "pause")
            assert pending is rt.operation
        finally:
            proceed.set()
        pending.join(2)
        svc.reconcile()
        assert svc.detail(tid)["status"] == run.state == "running"
        assert run.gate.is_set() and not rt.last_error
        svc.control(tid, "stop", "test")



def test_stop_accepted_while_observer_waits_for_gate(database_dsn, monkeypatch):
    """观察线程已完成锁外检查，此时人工停止先拿到控制锁。"""
    from contextlib import contextmanager
    from threading import current_thread

    worker = MockWorkerAgent(block=True, slow_cancel=True)
    with application(database_dsn, scenario(worker=worker)) as (client, svc, engine):
        tid = create(client)
        svc.control(tid, "start")
        rt = svc.manager.active_runtime
        command = svc.manager.command
        waiting, proceed, observed = Event(), Event(), Event()

        @contextmanager
        def intercepted(*, internal=False):
            observer = current_thread() is rt.observer
            if observer:
                waiting.set()
                assert proceed.wait(4)
            try:
                with command(internal=internal):
                    yield
            finally:
                if observer:
                    observed.set()

        monkeypatch.setattr(svc.manager, "command", intercepted)
        calls = []
        stop = rt.control.stop

        def count_stop():
            calls.append(rt.run_id)
            return stop()

        monkeypatch.setattr(rt.control, "stop", count_stop)
        try:
            assert worker.entered.wait(2) and waiting.wait(2)
            with pytest.raises(ExecutionError):
                svc.control(tid, "stop", "operator")
            assert rt.control.stop_pending and rt.handle.is_alive()
            proceed.set()
            assert observed.wait(3)
            assert calls == [rt.run_id]
        finally:
            proceed.set()
            worker.unblock()
        settled(svc, tid, "stopped")
