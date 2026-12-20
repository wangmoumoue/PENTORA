"""通过明确同步点验证独立循环和运行边界。"""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from pentora.engine import Engine, EngineConfig
from pentora.engine.runtime import EngineRuntime
from .mocks import MockGoalsAgent, MockPlannerAgent, MockWorkerAgent, scenario


@pytest.fixture
def engine():
    instance = Engine(None, config=EngineConfig(workers=2, control_timeout=.2))
    yield instance
    instance.close()


@pytest.mark.parametrize("workers", [0, 9, True, 1.5])
def test_config(workers):
    with pytest.raises(ValueError):
        EngineConfig(workers=workers)


def test_concurrent_start_and_stale_run(engine):
    barrier = Barrier(2)

    def start(run):
        barrier.wait()
        try:
            engine.start(1, run, None)
            return run
        except RuntimeError:
            return None

    with ThreadPoolExecutor(2) as pool:
        winners = [n for n in pool.map(start, (1, 2)) if n]
    assert len(winners) == 1
    old, = winners
    assert engine.stop(old).state == "stopped"
    engine.release(old)
    engine.start(2, 3, None)
    assert not engine.notify(old)
    for control in (engine.stop, engine.resume, engine.pause, engine.release):
        with pytest.raises(RuntimeError):
            control(old)
    assert engine.get_status(3)["state"] == "running"
    engine.close()
    with pytest.raises(RuntimeError):
        engine.start(1, 4, None)


def test_bounded_parallelism(engine):
    worker = MockWorkerAgent(block=True, threshold=2)
    agents = scenario(planner=MockPlannerAgent(tuple(range(1, 10))), worker=worker)
    thread = engine.start(1, 1, agents)
    rt = engine.active_runtime
    assert worker.entered.wait(1)
    assert len(rt.loop_handles) == 3 and engine.get_status(1)["active"] == 2
    assert len(worker.seen) == 2
    worker.unblock()
    result = engine.wait(1, 2)
    assert result.state == "completed" and result.completed == result.records == 9
    assert sorted(worker.seen) == list(range(1, 10)) and worker.peak == 2
    assert all(h.done() for h in rt.loop_handles) and not thread.is_alive()


def test_pause_drain_and_old_notifications(engine):
    planner = MockPlannerAgent((1, 2, 3), wait=True)
    worker = MockWorkerAgent(block=True, threshold=2)
    engine.start(1, 1, scenario(planner=planner, worker=worker))
    assert planner.entered.wait(1)
    assert not engine.notify(2) and engine.notify(1)
    assert worker.entered.wait(1)
    rt = engine.active_runtime
    assert not engine.notify(1) and not engine.notify(1)
    assert rt.event_queue.empty()
    with pytest.raises(TimeoutError):
        engine.pause(1)
    assert rt.state == "running"
    with ThreadPoolExecutor() as pool:
        future = pool.submit(engine.pause, 1)
        # 等待循环明确关闭准入后，才允许当前核对完成。
        assert rt.pause_requested.wait(1)
        worker.unblock()
        future.result(1)
    assert rt.state == "paused" and len(worker.seen) == 2 and not rt.active_work
    assert not engine.notify(1)
    engine.resume(1)
    assert engine.active_runtime is rt
    assert engine.wait(1, 2).completed == 3
    assert planner.events == ["start", "wake"]


@pytest.mark.parametrize("agents", [
    scenario(goals=MockGoalsAgent(True)), scenario(planner=MockPlannerAgent(fail=True)),
    scenario(worker=MockWorkerAgent(fail=True)), scenario(planner=MockPlannerAgent((1, 1))),
])
def test_exception_is_redacted(engine, agents, caplog):
    engine.start(1, 1, agents)
    result = engine.wait(1, 2)
    assert result.state == "failed" and result.error
    assert "PRIVATE" not in str(result) + caplog.text
    assert not engine.active_runtime.active_work


def test_empty_batch(engine):
    engine.start(1, 1, scenario(planner=MockPlannerAgent(())))
    result = engine.wait(1, 2)
    assert result.state == "completed" and result.completed == 0


def test_start_rollback(engine, monkeypatch):
    spawn = EngineRuntime._spawn
    handles = []

    def broken(self, method, name):
        if name == "worker-1":
            raise RuntimeError("assembly failed")
        spawn(self, method, name)
        handles.append(self.loop_handles[-1])

    monkeypatch.setattr(EngineRuntime, "_spawn", broken)
    with pytest.raises(RuntimeError):
        engine.start(1, 1, scenario())
    assert handles and all(handle.done() for handle in handles)
    assert engine.active_runtime is None


def test_slow_cleanup_blocks_next_run(engine):
    worker = MockWorkerAgent(block=True, slow_cancel=True)
    engine.start(1, 1, scenario(worker=worker))
    assert worker.entered.wait(1)
    try:
        with pytest.raises(TimeoutError):
            engine.stop(1)
        assert worker.cancelled.is_set() and engine.get_status(1)["state"] == "stopping"
        with pytest.raises(RuntimeError):
            engine.start(2, 2, None)
        with pytest.raises(RuntimeError):
            engine.release(1)
    finally:
        worker.unblock()
    assert engine.wait(1, 1).state == "stopped"
    assert worker.active == 0


def test_cleanup_exception_retains_slot(engine):
    class BrokenCleanup(MockWorkerAgent):
        async def check(self, work_id):
            try:
                return await super().check(work_id)
            finally:
                raise RuntimeError("PRIVATE_CLEANUP")

    worker = BrokenCleanup(block=True)
    engine.start(1, 1, scenario(worker=worker))
    assert worker.entered.wait(1)
    result = engine.stop(1)
    assert result.state == "failed" and result.error == "cleanup_failed"
    with pytest.raises(RuntimeError):
        engine.release(1)
    with pytest.raises(RuntimeError):
        engine.start(2, 2, None)
