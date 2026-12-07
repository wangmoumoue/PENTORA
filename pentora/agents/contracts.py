"""Shared agent data contracts."""

from dataclasses import dataclass, field
from typing import Protocol


@dataclass(frozen=True)
class ToolCall:
    tool_key: str
    arguments: dict


@dataclass(frozen=True)
class IntentDraft:
    summary: str
    tool_key: str | None = None
    arguments: dict = field(default_factory=dict)
    detail: str = ""
    priority: int = 0
    anchor_asset_ids: tuple[int, ...] = ()
    goal_node_id: int | None = None
    depends_on: tuple[int, ...] = ()


@dataclass(frozen=True)
class PlanResult:
    task_id: int
    round_no: int
    created_intent_ids: list[int]
    considered: int
    completed: bool
    reason: str


@dataclass(frozen=True)
class WorkerResult:
    task_id: int
    intent_id: int | None
    state: str
    tool_key: str | None = None
    usage_id: int | None = None
    fact_node_id: int | None = None
    usage_ids: tuple[int, ...] = ()
    fact_node_ids: tuple[int, ...] = ()
    finding_ids: tuple[int, ...] = ()
    asset_ids: tuple[int, ...] = ()
    tool_calls: int = 0
    summary: str = ""
    error: str = ""


@dataclass(frozen=True)
class RoundResult:
    task_id: int
    plan: PlanResult
    workers: list[WorkerResult]


class PlannerStrategy(Protocol):
    def plan(self, context) -> list[IntentDraft]:
        ...


class WorkerStrategy(Protocol):
    def choose(self, context, intent) -> ToolCall | None:
        ...
