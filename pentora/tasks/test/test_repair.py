"""仅使用模拟执行器和隔离数据库的故障回归测试。"""

from contextlib import contextmanager
from threading import Event
from time import monotonic, sleep

import psycopg
import pytest

from pentora.tasks.lifecycle import Conflict, ExecutionError, InvalidConfiguration, now, remaining
from pentora.tasks.models import TaskStatus as S
from pentora.tasks.runtime import MockExecutor


def create(client):
    response = client.post("/api/tasks", json={
        "goal": "review", "timeout_seconds": 30,
        "scope": [{"kind": "subdomain", "value": "lab.example.org"}],
    })
    response.raise_for_status()
    return response.json()["id"]


@pytest.fixture
def running(client):
    svc = client.app.state.tasks
    task_id = create(client)
    svc.control(task_id, "start")
    return svc, svc.manager.active_runtime


def settled(svc, rt, expected):
    rt.observer.join(4)
    assert not rt.observer.is_alive()
    assert not rt.handle.is_alive() and rt.closed
    assert svc.manager.active_runtime is None
    task = svc.detail(rt.task_id)
    assert task["status"] == expected
    return task


def fail_audit(monkeypatch, svc, action, count=1, delay=0):
    audit = svc.repo.audit

    def inject(conn, task, op, *args, **kwargs):
        nonlocal count
        if op == action and count:
            count -= 1
            sleep(delay)
            raise psycopg.OperationalError("injected")
        return audit(conn, task, op, *args, **kwargs)

    monkeypatch.setattr(svc.repo, "audit", inject)


def test_f1_lost_ack(client, monkeypatch):
    svc = client.app.state.tasks
    task_id, other = create(client), create(client)
    tx = svc.repo.transaction

    @contextmanager
    def lost():
        with tx() as conn:
            yield conn
        raise psycopg.OperationalError("lost acknowledgement")

    for action, expected in [("start", S.RUNNING), ("pause", S.PAUSED), ("resume", S.RUNNING)]:
        with monkeypatch.context() as patch:
            patch.setattr(svc.repo, "transaction", lost)
            with pytest.raises(psycopg.OperationalError):
                svc.control(task_id, action)
        rt = svc.manager.active_runtime
        assert rt.handle.is_alive() and rt.control.status() == expected
        assert svc.detail(task_id)["status"] == expected
        with tx() as conn:
            assert conn.execute("SELECT state FROM agent_runs WHERE id=%s",
                                (rt.run_id,)).fetchone()["state"] == expected
        with pytest.raises(Conflict):
            svc.control(other, "start")
    svc.control(task_id, "stop", "done")


@pytest.mark.usefixtures("simulated_executor")
def test_f2_retry_result_and_cleanup(running, monkeypatch):
    svc, rt = running
    fail_audit(monkeypatch, svc, "result")
    close = rt.control.close
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("injected")
        close()

    monkeypatch.setattr(rt.control, "close", flaky)
    rt.control.finish()
    settled(svc, rt, S.COMPLETED)
    assert len(calls) == 2
    assert len(svc.history(rt.task_id, 0, 20)) == 3


def test_f3_blocked_stop(running, monkeypatch, client):
    svc, rt = running
    other = create(client)
    gate = Event()
    stop = rt.control.stop

    def blocked():
        gate.wait(3)
        stop()

    monkeypatch.setattr(rt.control, "stop", blocked)
    try:
        start = monotonic()
        with pytest.raises(ExecutionError, match="timeout"):
            svc.control(rt.task_id, "stop", "manual")
        assert monotonic() - start < 1.5
        assert svc.manager.get(rt.task_id) is rt and rt.handle.is_alive()
        with svc.repo.read_connection() as conn:
            conn.execute("SELECT id FROM tasks WHERE id=%s FOR UPDATE NOWAIT", (rt.task_id,))
        with pytest.raises(Conflict):
            svc.control(other, "start")
    finally:
        gate.set()
    assert settled(svc, rt, S.STOPPED)["end_reason"] == "manual"


def test_f4_stop_reason(running, monkeypatch):
    svc, rt = running
    fail_audit(monkeypatch, svc, "stop")
    with pytest.raises(psycopg.OperationalError):
        svc.control(rt.task_id, "stop", "operator request")
    assert settled(svc, rt, S.STOPPED)["end_reason"] == "operator request"
    history = svc.history(rt.task_id, 0, 20)
    assert [row["metadata"]["action"] for row in history] == ["create", "start", "stop"]
    assert history[-1]["metadata"]["reason"] == "operator request"


@pytest.mark.parametrize("action", ["pause", "resume"])
@pytest.mark.usefixtures("simulated_executor")
def test_f5_budget_rollback(running, monkeypatch, action):
    svc, rt = running
    if action == "resume":
        svc.control(rt.task_id, "pause")
    fail_audit(monkeypatch, svc, action, delay=0.25)
    with pytest.raises(psycopg.OperationalError):
        svc.control(rt.task_id, action)
    with svc.repo.transaction() as conn:
        task = svc.repo.get(conn, rt.task_id)
    assert rt.control.status() == task.status
    budget = rt.control.budget
    if task.status == S.RUNNING:
        budget -= monotonic() - rt.control.since
    assert abs(budget - remaining(task, now())) < 0.08


def test_f6_revoked(running, client):
    svc, rt = running
    scope_id = svc.detail(rt.task_id)["scope"][0]["id"]
    assert client.delete(f"/api/tasks/{rt.task_id}/scope/{scope_id}").status_code == 204
    assert settled(svc, rt, S.STOPPED)["end_reason"] == "authorization revoked"


def test_f7_secrets(client, caplog):
    svc = client.app.state.tasks
    task_id = create(client)

    def broken(*args):
        raise RuntimeError("SENSITIVE_SENTINEL")

    factory = svc.manager.runtime_factory
    svc.manager.runtime_factory = broken
    with pytest.raises(ExecutionError):
        svc.control(task_id, "start")
    svc.manager.runtime_factory = factory
    other = create(client)
    svc.control(other, "start")
    result = svc.control(other, "stop", "token=SENSITIVE_SENTINEL")
    assert result.end_reason == "[redacted]"
    assert "SENSITIVE_SENTINEL" not in caplog.text + str(svc.history(other, 0, 10))


def test_f8_internal_validation(running):
    svc, rt = running
    for action, reason in [("stop", ""), ("stop", "  "), ("stop", "a" * 201),
                           ("interrupt", ""), ("bad", ""), ("pause", "bad")]:
        with pytest.raises(InvalidConfiguration):
            svc.control(rt.task_id, action, reason)
    assert rt.control.status() == S.RUNNING


@pytest.mark.usefixtures("simulated_executor")
def test_f9_retry_exhausted(running, monkeypatch):
    svc, rt = running
    fail_audit(monkeypatch, svc, "result", count=3)
    rt.control.finish(S.FAILED)
    rt.observer.join(4)
    assert not rt.observer.is_alive() and rt.retries == 3
    assert rt.last_error and svc.manager.active_runtime is rt
    svc.reconcile()
    settled(svc, rt, S.FAILED)


@pytest.mark.usefixtures("simulated_executor")
def test_f9_worker_exception(client, monkeypatch, caplog):
    svc = client.app.state.tasks
    task_id = create(client)
    gate = Event()

    def crash(self):
        with self.condition:
            self.state = S.RUNNING
            self.condition.notify_all()
        gate.wait(3)
        raise RuntimeError("PRIVATE_EXCEPTION")

    monkeypatch.setattr(MockExecutor, "_run", crash)
    svc.control(task_id, "start")
    rt = svc.manager.active_runtime
    gate.set()
    settled(svc, rt, S.FAILED)
    assert "PRIVATE_EXCEPTION" not in caplog.text


def test_f1_unavailable_probe(client, monkeypatch):
    svc = client.app.state.tasks
    task_id, other = create(client), create(client)
    tx = svc.repo.transaction
    unavailable = Event()

    @contextmanager
    def lost():
        with tx() as conn:
            yield conn
        unavailable.set()
        raise psycopg.OperationalError("lost acknowledgement")

    def read():
        if unavailable.is_set():
            raise psycopg.OperationalError("offline")
        return tx()

    with monkeypatch.context() as patch:
        patch.setattr(svc.repo, "transaction", lost)
        patch.setattr(svc.repo, "read_connection", read)
        with pytest.raises(psycopg.OperationalError):
            svc.control(task_id, "start")
        rt = svc.manager.active_runtime
        assert rt.last_error and rt.control.status() == S.PAUSED
    with pytest.raises(Conflict):
        svc.control(other, "start")
    svc.reconcile()
    assert rt.control.status() == S.RUNNING and not rt.last_error


@pytest.mark.parametrize("method", ["start", "close"])
@pytest.mark.usefixtures("simulated_executor")
def test_f3_delayed_confirmation(client, monkeypatch, method):
    svc = client.app.state.tasks
    task_id = create(client)
    gate = Event()
    original = getattr(MockExecutor, method)

    def delayed(self):
        gate.wait(3)
        return original(self)

    monkeypatch.setattr(MockExecutor, method, delayed)
    try:
        if method == "start":
            with pytest.raises(ExecutionError):
                svc.control(task_id, "start")
        else:
            svc.control(task_id, "start")
            with pytest.raises(ExecutionError):
                svc.control(task_id, "stop", "requested")
        rt = svc.manager.active_runtime
        assert rt.operation.is_alive() and rt.last_error
    finally:
        gate.set()
    settled(svc, rt, S.FAILED if method == "start" else S.STOPPED)


@pytest.mark.parametrize("fault", ["delete", "close"])
def test_f2_delete_failure(running, monkeypatch, fault):
    svc, rt = running
    if fault == "delete":
        fail_audit(monkeypatch, svc, "delete")
    else:
        close = rt.control.close

        def once():
            rt.control.close = close
            raise RuntimeError("cleanup failed")

        monkeypatch.setattr(rt.control, "close", once)
    with pytest.raises((ExecutionError, psycopg.OperationalError)):
        svc.delete(rt.task_id)
    assert settled(svc, rt, S.STOPPED)["end_reason"] == "deleted"
    svc.delete(rt.task_id)


@pytest.mark.usefixtures("simulated_executor")
def test_f4_completion_wins(running, monkeypatch):
    svc, rt = running

    def complete():
        rt.control.finish()
        rt.handle.join(1)

    monkeypatch.setattr(rt.control, "stop", complete)
    result = svc.control(rt.task_id, "stop", "operator")
    assert result.status == S.COMPLETED and result.end_reason == "completed"
    assert svc.history(rt.task_id, 0, 10)[-1]["metadata"]["requested_reason"] == "operator"


def test_f6_scope_read_failure(running, monkeypatch):
    svc, rt = running

    def offline(*args):
        raise psycopg.OperationalError("unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(svc.repo, "approved", offline)
        with pytest.raises(psycopg.OperationalError):
            svc.reconcile()
        assert rt.control.status() == S.PAUSED and rt.last_error
    svc.reconcile()
    assert rt.control.status() == S.RUNNING and not rt.last_error


def test_f5_compensation_retried(running, monkeypatch):
    svc, rt = running
    fail_audit(monkeypatch, svc, "pause")
    resume = rt.control.resume
    attempts = []

    def flaky():
        attempts.append(1)
        if len(attempts) == 1:
            raise RuntimeError("temporary failure")
        resume()

    monkeypatch.setattr(rt.control, "resume", flaky)
    with pytest.raises(psycopg.OperationalError):
        svc.control(rt.task_id, "pause")
    svc.reconcile()
    assert rt.control.status() == S.RUNNING and not rt.last_error
    assert len(attempts) == 2


def test_f9_shutdown_joins_observer(running):
    svc, rt = running
    svc.close()
    settled(svc, rt, S.INTERRUPTED)
    assert not rt.operation.is_alive()
    with pytest.raises(Conflict):
        svc.control(rt.task_id, "resume")


def test_f1_terminal_ack_lost(running, monkeypatch):
    svc, rt = running
    tx = svc.repo.transaction

    @contextmanager
    def lost():
        with tx() as conn:
            yield conn
        raise psycopg.OperationalError("lost acknowledgement")

    with monkeypatch.context() as patch:
        patch.setattr(svc.repo, "transaction", lost)
        with pytest.raises(psycopg.OperationalError):
            svc.control(rt.task_id, "stop", "finished")
    settled(svc, rt, S.STOPPED)
    assert len(svc.history(rt.task_id, 0, 10)) == 3
