"""引擎只接收本地文档编号与结构化核对结果。"""

from dataclasses import dataclass, field
from math import isfinite
from time import monotonic
from typing import Literal, Protocol


@dataclass(frozen=True)
class EngineConfig:
    workers: int = 2
    control_timeout: float = 0.35

    def __post_init__(self):
        if type(self.workers) is not int or not 1 <= self.workers <= 8:
            raise ValueError("invalid worker count")
        if (type(self.control_timeout) not in (int, float)
                or not isfinite(self.control_timeout) or not 0 < self.control_timeout < 0.5):
            raise ValueError("invalid control timeout")


@dataclass(frozen=True)
class EngineEvent:
    run_id: int
    kind: Literal["start", "wake"]
    work_id: int | None = None
    at: float = field(default_factory=monotonic)


@dataclass(frozen=True)
class CheckResult:
    work_id: int
    records: int
    source: Literal["mock"] = "mock"


class GoalsAgent(Protocol):
    async def goals(self) -> tuple[str, ...]: ...


class PlannerAgent(Protocol):
    async def plan(self, event: EngineEvent, goals: tuple[str, ...]) -> tuple[int, ...] | None:
        """返回预设批次，空元组表示已完成，None 表示等待下一次通知。"""
        ...


class WorkerAgent(Protocol):
    async def check(self, work_id: int) -> CheckResult: ...


@dataclass(frozen=True)
class Components:
    goals: GoalsAgent
    planner: PlannerAgent
    worker: WorkerAgent


@dataclass(frozen=True)
class EngineResult:
    run_id: int
    state: str
    completed: int
    records: int
    error: str = ""
    simulated: bool = False
