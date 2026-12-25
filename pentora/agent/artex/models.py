"""ARTEX 风格多 Agent 契约：Goal/Intent/Fact 以数据库节点为身份。"""

from dataclasses import dataclass, field
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, PositiveInt, StringConstraints, model_validator


class _Draft(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class IntentDraft(_Draft):
    summary: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    priority: Annotated[int, Field(ge=0, le=10)]
    parent_ids: Annotated[list[PositiveInt], Field(max_length=16)]
    asset_ids: Annotated[list[PositiveInt], Field(max_length=16)]


class GoalProofDraft(_Draft):
    goal_id: PositiveInt
    evidence_id: PositiveInt
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class WaitDraft(_Draft):
    prerequisite_ids: Annotated[list[PositiveInt], Field(max_length=32)]
    reason: Annotated[str, StringConstraints(max_length=500)]


class TodoDraft(_Draft):
    id: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)]
    text: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
    done: bool
    status: Literal["pending", "in_progress", "completed"]

    @model_validator(mode="after")
    def consistent_status(self):
        if self.done != (self.status == "completed"):
            raise ValueError("todo status mismatch")
        return self


class PlannerDraft(_Draft):
    decision: Literal["progress", "wait", "review"]
    done: bool
    intents: Annotated[list[IntentDraft], Field(max_length=4)]
    proofs: Annotated[list[GoalProofDraft], Field(max_length=4)]
    wait: WaitDraft
    reason: Annotated[str, StringConstraints(max_length=500)]
    todos: Annotated[list[TodoDraft], Field(max_length=32)]
    history_query: Annotated[str, StringConstraints(max_length=200)]
    history_offset: Annotated[int, Field(ge=0, le=1000000)]
    detail_node_ids: Annotated[list[int], Field(max_length=10)]


class WorkerAnswerDraft(_Draft):
    action: Literal["observe", "record_fact", "record_finding", "record_asset", "answer", "review"]
    summary: Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
    payload_json: str
    observation_request: str
    reason: Annotated[str, StringConstraints(max_length=500)]


@dataclass(frozen=True)
class GoalView:
    node_id: int
    text: str
    state: str


@dataclass(frozen=True)
class IntentView:
    node_id: int
    summary: str
    state: str
    priority: int
    blocked_reason: str = ""
    not_before: str = ""


@dataclass(frozen=True)
class FactView:
    node_id: int
    summary: str
    source: str
    state: str
    provenance: str
    confidence: str
    intent_id: int | None = None
    outcome: str = ""
    revisit_condition: str = ""
    evidence: str = ""


@dataclass(frozen=True)
class TriggerEvent:
    kind: str
    intent_id: int | None = None
    goal_id: int | None = None
    detail: str = ""
    evidence_id: int | None = None
    write_counts: dict = field(default_factory=dict)
    observations: int = 0
    fact_ids: tuple = ()


@dataclass(frozen=True)
class PlannerRoundResult:
    kind: Literal["progress", "no_progress", "wait", "review"]
    reason_code: str = ""
    delay_seconds: float = 0.0
    prerequisite_ids: tuple[int, ...] = ()


@dataclass(frozen=True)
class WorkerInput:
    intent_id: int
    token: str
    summary: str
    payload: dict
    owner: str = ""


@dataclass(frozen=True)
class WorkerResult:
    state: Literal["done", "blocked", "stopped", "exhausted"]
    reason_code: str = ""
    evidence_id: int | None = None
    observations: int = 0
    observed: int = 0
    write_counts: dict = field(default_factory=dict)
    fact_ids: tuple[int, ...] = ()


def thaw(value):
    """把模型解析后的只读容器转成普通 JSON 值。"""
    if isinstance(value, dict) or hasattr(value, "items"):
        return {k: thaw(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [thaw(v) for v in value]
    return value
