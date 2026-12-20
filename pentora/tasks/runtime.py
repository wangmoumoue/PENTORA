"""任务运行时、执行控制接口和本地模拟执行器。"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from threading import Condition, Thread
from time import monotonic
from typing import Protocol

from .lifecycle import now
from .models import TaskStatus as S


@dataclass(frozen=True)
class RuntimeConfig:
    budget: float | None
    llm_profile_id: int | None
    scope: tuple[tuple[str, str], ...]
    constraints: tuple[tuple[str, str], ...]


class RunControl(Protocol):
    summary: dict | None
    stop_pending: bool
    def freeze(self) -> None: ...
    def start(self) -> Thread: ...
    def pause(self) -> None: ...
    def resume(self) -> None: ...
    def sync_budget(self, budget: float | None, sampled_at: float | None = None) -> None: ...
    def stop(self) -> None: ...
    def status(self) -> S: ...
    def close(self) -> None: ...


class MockExecutor:
    """等待模拟结果、停止信号或运行时间耗尽，期间不访问目标。"""

    stop_pending = False
    summary = None

    def freeze(self):
        self.pause()

    def __init__(self, config: RuntimeConfig):
        self.condition = Condition()
        self.budget = config.budget
        self.since = None
        self.state = S.CREATED
        self.thread = Thread(target=self._guard, daemon=True, name="pentora-mock")

    def start(self):
        with self.condition:
            self.thread.start()
            if not self.condition.wait_for(lambda: self.state != S.CREATED, timeout=0.4):
                self.state = S.FAILED
                raise TimeoutError
        return self.thread

    # 避免工作线程的异常原文进入标准错误输出。
    def _guard(self):
        try:
            self._run()
        except BaseException:
            with self.condition:
                self.state = S.FAILED
                self.condition.notify_all()

    # 以已提交的截止时间为准，修正补偿或事务耗时造成的偏差。
    def sync_budget(self, budget, sampled_at=None):
        with self.condition:
            self.budget = budget
            self.since = monotonic() if sampled_at is None else sampled_at
            self.condition.notify_all()

    def _run(self):
        with self.condition:
            if self.state != S.CREATED:
                return
            self.state = S.RUNNING
            self.since = monotonic()
            self.condition.notify_all()
            while self.state in (S.RUNNING, S.PAUSED):
                if self.state == S.PAUSED or self.budget is None:
                    self.condition.wait()
                else:
                    left = self.budget - (monotonic() - self.since)
                    if left <= 0:
                        self.state = S.TIMEOUT
                        return
                    self.condition.wait(left)

    def pause(self):
        with self.condition:
            if self.state == S.RUNNING:
                if self.budget is not None:
                    self.budget -= monotonic() - self.since
                self.state = S.TIMEOUT if self.budget is not None and self.budget <= 0 else S.PAUSED
                self.condition.notify_all()

    def resume(self):
        with self.condition:
            if self.state == S.PAUSED:
                self.since = monotonic()
                self.state = S.RUNNING
                self.condition.notify_all()

    def finish(self, result=S.COMPLETED):
        if result not in (S.COMPLETED, S.FAILED, S.STOPPED):
            raise ValueError("invalid mock result")
        with self.condition:
            if self.state in (S.RUNNING, S.PAUSED):
                self.state = result
                self.condition.notify_all()

    def stop(self):
        self.finish(S.STOPPED)
        if self.thread.ident is not None:
            self.thread.join(timeout=0.4)
            if self.thread.is_alive():
                raise TimeoutError

    def status(self):
        with self.condition:
            return self.state

    def close(self):
        self.stop()


@dataclass
class TaskRuntime:
    task_id: int
    exploration_id: int
    run_id: int
    config: RuntimeConfig
    control: RunControl
    handle: Thread | None = None
    closed: bool = False
    observer: Thread | None = None
    operation: Thread | None = None
    intent: tuple[str, str] | None = None
    last_error: str = ""
    retries: int = 0
    max_workers: int = 1
    # 同一运行固定 UTC 锚点，后续持续时间只使用单调时钟。
    utc_origin: datetime = field(default_factory=now)
    tick_origin: float = field(default_factory=lambda: monotonic())

    def current_time(self):
        return self.utc_origin + timedelta(seconds=monotonic() - self.tick_origin)

    @classmethod
    def simulated(cls, task_id, exploration_id, run_id, config):
        return cls(task_id, exploration_id, run_id, config, MockExecutor(config))
