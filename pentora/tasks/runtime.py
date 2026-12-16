"""In-memory execution contract and a local, side-effect-free simulator."""

from dataclasses import dataclass
from threading import Condition, Thread
from time import monotonic
from typing import Protocol

from .models import TaskStatus as S


@dataclass(frozen=True)
class RuntimeConfig:
    budget: float | None
    llm_profile_id: int | None
    scope: tuple[tuple[str, str], ...]
    constraints: tuple[tuple[str, str], ...]


class RunControl(Protocol):
    def start(self) -> Thread: ...
    def pause(self) -> None: ...
    def resume(self) -> None: ...
    def stop(self) -> None: ...
    def status(self) -> S: ...
    def close(self) -> None: ...


class MockExecutor:
    """Only wait for a result or budget expiry. No target I/O."""

    def __init__(self, config: RuntimeConfig):
        self.condition = Condition()
        self.budget = config.budget
        self.since = None
        self.state = S.CREATED
        self.thread = Thread(target=self._run, daemon=True, name="pentora-mock")

    def start(self):
        with self.condition:
            self.thread.start()
            self.condition.wait_for(lambda: self.state != S.CREATED)
        return self.thread

    def _run(self):
        with self.condition:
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
            self.thread.join()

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

    @classmethod
    def simulated(cls, task_id, exploration_id, run_id, config):
        return cls(task_id, exploration_id, run_id, config, MockExecutor(config))
