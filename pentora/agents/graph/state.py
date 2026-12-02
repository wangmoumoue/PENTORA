"""LangGraph state shared by the goal/plan/execute loop."""

from typing import TypedDict

from ..contracts import PlanResult, RoundResult


class AgentGraphState(TypedDict, total=False):
    task_id: int
    max_rounds: int
    max_workers: int
    retries: int
    run_id: int | None
    round_index: int
    plan: PlanResult | None
    rounds: list[RoundResult]
    state: str
    error: str
