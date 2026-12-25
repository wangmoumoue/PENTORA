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
    kind: Literal["start", "wake", "batch_finished", "recheck",
                  "planning_recovery", "worker_result"]
    work_id: int | None = None
    detail: str = ""
    evidence_id: int | None = None
    write_counts: dict = field(default_factory=dict)
    observations: int = 0
    fact_ids: tuple = ()
    at: float = field(default_factory=monotonic)


@dataclass(frozen=True)
class CheckResult:
    work_id: int
    records: int
    source: Literal["mock"] = "mock"


class GoalsAgent(Protocol):
    async def goals(self) -> tuple[str, ...]: ...


@dataclass(frozen=True)
class PlanDecision:
    """正式模式只传业务回执与已核准的编号。"""
    kind: Literal["dispatch", "wait", "retry", "review", "finish"]
    run_id: int
    round_no: int
    receipt_id: int
    work_ids: tuple[int, ...] = ()
    delay_seconds: float = 0
    reason_code: str = ""

    def __post_init__(self):
        if (self.kind not in ("dispatch", "wait", "retry", "review", "finish")
                or not isinstance(self.work_ids, tuple)
                or any(type(i) is not int or i <= 0 for i in
                       (self.run_id, self.round_no, self.receipt_id, *self.work_ids))
                or len(set(self.work_ids)) != len(self.work_ids)
                or bool(self.work_ids) != (self.kind == "dispatch")
                or type(self.delay_seconds) not in (int, float) or not isfinite(self.delay_seconds)
                or self.delay_seconds < 0 or (self.delay_seconds > 0) != (self.kind in ("wait", "retry"))
                or (self.kind == "review" and not self.reason_code)):
            raise ValueError("invalid planning decision")


class AuthorizationRevoked(Exception):
    """业务事务在准入后确认原批准范围已失效。"""


class PlannerAgent(Protocol):
    async def plan(self, event: EngineEvent, goals: tuple[str, ...]) -> tuple[int, ...] | PlanDecision | None:
        """多轮模式返回已确认决定。原协议的元组仍表示终批，None 表示等待。"""
        ...


class WorkerAgent(Protocol):
    async def check(self, work_id: int) -> CheckResult: ...


@dataclass(frozen=True)
class Components:
    goals: GoalsAgent
    planner: PlannerAgent
    worker: WorkerAgent
    multi_round: bool = False
    checkpointed_worker: bool = False
    # ARTEX 风格调度：Engine 持有 Planner 轮次、claim 与 Worker 槽位。
    artex: bool = False
    runtime_config: object | None = None


@dataclass(frozen=True)
class EngineResult:
    run_id: int
    state: str
    completed: int
    records: int
    error: str = ""
    simulated: bool = False
